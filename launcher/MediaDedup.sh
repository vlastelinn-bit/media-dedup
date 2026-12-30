#!/usr/bin/env bash
set -euo pipefail

SELF_TEST=0
for arg in "$@"; do
  if [ "$arg" = "--self-test" ]; then
    SELF_TEST=1
  fi
done

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="$BASE_DIR/data"
LOCK_PATH="$DATA_DIR/runtime_lock.json"
mkdir -p "$DATA_DIR/projects"

# Resolve relocatable bundled Python first, then local .venv, then system python3
PY_EXE=""
for cand in \
  "$BASE_DIR/runtime/bin/python3" \
  "$BASE_DIR/runtime/bin/python" \
  "$BASE_DIR/.venv/bin/python3" \
  "$BASE_DIR/.venv/bin/python"; do
  if [ -x "$cand" ]; then
    PY_EXE="$cand"
    break
  fi
done
if [ -z "$PY_EXE" ] && command -v python3 >/dev/null 2>&1; then
  PY_EXE="$(command -v python3)"
fi
if [ -z "$PY_EXE" ]; then
  echo "ERROR: Python 3.12+ runtime not found in runtime/bin/python3 or PATH." >&2
  exit 2
fi

json_field() {
  "$PY_EXE" - "$LOCK_PATH" "$1" <<'PY' 2>/dev/null || true
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
if p.is_file():
    d = json.loads(p.read_text(encoding="utf-8"))
    print(d.get(sys.argv[2], ""))
PY
}

post_loopback() {
  "$PY_EXE" - "$1" "$2" "$3" <<'PY' >/dev/null 2>&1 || true
import sys, urllib.request
port, route, token = sys.argv[1], sys.argv[2], sys.argv[3]
req = urllib.request.Request(
    f"http://127.0.0.1:{port}{route}",
    data=b"{}",
    headers={"Content-Type": "application/json", "X-App-Token": token},
    method="POST",
)
urllib.request.urlopen(req, timeout=4.0).read()
PY
}

# Single-instance check: focus running instance if PID is alive
if [ -f "$LOCK_PATH" ]; then
  OLD_PID="$(json_field pid)"
  OLD_PORT="$(json_field port)"
  OLD_TOKEN="$(json_field token)"
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    if [ -n "$OLD_PORT" ] && [ -n "$OLD_TOKEN" ]; then
      post_loopback "$OLD_PORT" "/api/app/focus" "$OLD_TOKEN"
    fi
    exit 0
  fi
  rm -f "$LOCK_PATH"
fi

IDLE_ARG="45"
if [ "$SELF_TEST" -eq 1 ]; then
  IDLE_ARG="0"
fi

export PYTHONPATH="$BASE_DIR/app/src:$BASE_DIR/src:${PYTHONPATH:-}"
"$PY_EXE" -m media_dedup.desktop_main \
  --data-dir "$DATA_DIR" \
  --port 0 \
  --parent-pid "$$" \
  --idle-timeout "$IDLE_ARG" &
BACKEND_PID=$!

PORT=""
TOKEN=""
cleanup() {
  if [ -n "$PORT" ] && [ -n "$TOKEN" ]; then
    post_loopback "$PORT" "/api/app/shutdown" "$TOKEN"
  fi
  if kill -0 "$BACKEND_PID" 2>/dev/null; then
    for _ in $(seq 1 35); do
      kill -0 "$BACKEND_PID" 2>/dev/null || break
      sleep 0.1
    done
    kill -9 "$BACKEND_PID" 2>/dev/null || true
  fi
  rm -rf "$DATA_DIR/ui_window_profile/Default/Cache" \
         "$DATA_DIR/ui_window_profile/Default/Code Cache" \
         "$DATA_DIR/ui_window_profile/Default/GPUCache" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

for _ in $(seq 1 200); do
  if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
    echo "ERROR: Media-Dedup backend exited prematurely." >&2
    exit 3
  fi
  if [ -f "$LOCK_PATH" ]; then
    PORT="$(json_field port)"
    TOKEN="$(json_field token)"
    if [ -n "$PORT" ] && [ -n "$TOKEN" ]; then
      break
    fi
  fi
  sleep 0.1
done

if [ -z "$PORT" ] || [ -z "$TOKEN" ]; then
  echo "ERROR: Media-Dedup backend did not publish runtime_lock.json within 20s." >&2
  exit 4
fi

APP_URL="http://127.0.0.1:${PORT}/"

if [ "$SELF_TEST" -eq 1 ]; then
  "$PY_EXE" - "$PORT" "$TOKEN" <<'PY'
import json, sys, urllib.request
port, token = sys.argv[1], sys.argv[2]
req = urllib.request.Request(
    f"http://127.0.0.1:{port}/api/app/bootstrap",
    headers={"X-App-Token": token},
)
with urllib.request.urlopen(req, timeout=10.0) as resp:
    assert resp.status == 200
    body = json.loads(resp.read().decode("utf-8"))
    assert body.get("mode") in ("hub", "project")
print("LINUX_PORTABLE_SELF_TEST_OK")
PY
  post_loopback "$PORT" "/api/app/shutdown" "$TOKEN"
  wait "$BACKEND_PID" || true
  PORT=""
  TOKEN=""
  exit 0
fi

PROFILE_DIR="$DATA_DIR/ui_window_profile"
mkdir -p "$PROFILE_DIR"

CHROME_BIN=""
for b in google-chrome google-chrome-stable chromium chromium-browser brave-browser microsoft-edge; do
  if command -v "$b" >/dev/null 2>&1; then
    CHROME_BIN="$(command -v "$b")"
    break
  fi
done

if [ -n "$CHROME_BIN" ]; then
  START_TS="$(date +%s)"
  "$CHROME_BIN" \
    --app="$APP_URL" \
    --user-data-dir="$PROFILE_DIR" \
    --no-first-run \
    --no-default-browser-check \
    --disable-background-mode \
    --disable-extensions \
    --disable-sync \
    --disk-cache-size=1 \
    --media-cache-size=1 \
    --window-size=1440,900 >/dev/null 2>&1 || true
  END_TS="$(date +%s)"
  if [ $((END_TS - START_TS)) -lt 2 ]; then
    wait "$BACKEND_PID" || true
  fi
else
  echo "Media-Dedup Web UI listening on $APP_URL (Ctrl+C to stop)"
  if command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$APP_URL" >/dev/null 2>&1 || true
  fi
  wait "$BACKEND_PID" || true
fi
