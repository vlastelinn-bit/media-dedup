#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

PORT="${1:-8765}"

if [ ! -x ".venv/bin/python" ]; then
  echo "[Media-Dedup Web Edition] Creating local Python virtual environment..."
  if command -v uv >/dev/null 2>&1; then
    uv venv .venv --python 3.12
    uv pip install -e .
  else
    python3 -m venv .venv
    .venv/bin/python -m pip install -e .
  fi
fi

URL="http://127.0.0.1:${PORT}/"
echo "[Media-Dedup Web Edition] Starting local dashboard at ${URL} (Ctrl+C to stop)"
if command -v xdg-open >/dev/null 2>&1; then
  (sleep 1.2 && xdg-open "$URL" >/dev/null 2>&1 || true) &
elif command -v open >/dev/null 2>&1; then
  (sleep 1.2 && open "$URL" >/dev/null 2>&1 || true) &
fi

exec .venv/bin/python -m media_dedup.desktop_main --data-dir "./data" --port "$PORT"
