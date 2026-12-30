from __future__ import annotations

import argparse
import ctypes
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

from media_dedup.web.app_controller import DesktopHubController
from media_dedup.web.server import create_desktop_web_server

SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0x00000000


def _is_win32_pid_alive(pid: int) -> bool:
    """Return True while `pid` is still running on Windows (zero external packages)."""
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = k32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not handle:
        return False
    try:
        res = k32.WaitForSingleObject(handle, 0)
        return res != WAIT_OBJECT_0
    finally:
        k32.CloseHandle(handle)


def _default_data_dir() -> Path:
    # Portable layout: `<root>/runtime/pythonw.exe` -> `<root>/data`
    exe_parent = Path(sys.executable).resolve().parent
    if exe_parent.name.lower() == "runtime":
        return exe_parent.parent / "data"
    # Dev repo layout: `<repo>/src/media_dedup/desktop_main.py` -> `<repo>/data`
    return Path(__file__).resolve().parents[2] / "data"


def _write_runtime_lock(lock_path: Path, payload: dict) -> None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = lock_path.with_name(lock_path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(lock_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="media_dedup.desktop_main",
        description="Media-Dedup v2.0 Portable Desktop Backend Supervisor",
    )
    parser.add_argument("--data-dir", type=str, default="", help="Portable data directory")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Loopback bind host")
    parser.add_argument("--port", type=int, default=0, help="Loopback port (0 = dynamic)")
    parser.add_argument(
        "--parent-pid",
        type=int,
        default=0,
        help="Optional launcher PID; backend checkpoints WAL & exits if parent dies",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=0.0,
        help="Optional heartbeat idle timeout in seconds (0 = disabled)",
    )
    parser.add_argument(
        "--close-grace-sec",
        type=float,
        default=3.5,
        help="Grace period after pagehide beacon before shutdown (allows F5 reload)",
    )
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir).resolve() if args.data_dir else _default_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / "runtime_lock.json"

    stop_event = threading.Event()
    httpd_ref: list = []

    def _on_shutdown_requested() -> None:
        stop_event.set()
        if httpd_ref:
            threading.Thread(target=httpd_ref[0].shutdown, daemon=True).start()

    controller = DesktopHubController(
        data_dir=data_dir,
        shutdown_callback=_on_shutdown_requested,
        close_grace_sec=float(args.close_grace_sec),
    )

    httpd, base_url = create_desktop_web_server(
        controller, host=args.host, port=int(args.port)
    )
    httpd_ref.append(httpd)
    actual_port = int(httpd.server_address[1])

    _write_runtime_lock(
        lock_path,
        {
            "pid": os.getpid(),
            "port": actual_port,
            "url": base_url,
            "token": controller.app_token,
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        },
    )

    def _handle_sig(_signum, _frame) -> None:
        threading.Thread(target=controller.request_shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_sig)
            except (ValueError, OSError):
                pass

    parent_pid = int(args.parent_pid or 0)
    idle_timeout = float(args.idle_timeout or 0.0)
    boot_monotonic = time.monotonic()

    if parent_pid > 0 or idle_timeout > 0.0:
        def _watchdog() -> None:
            while not stop_event.wait(0.4):
                if parent_pid > 0 and not _is_win32_pid_alive(parent_pid):
                    controller.request_shutdown()
                    return
                if (
                    idle_timeout > 0.0
                    and (time.monotonic() - boot_monotonic) > idle_timeout
                    and controller.seconds_since_heartbeat() > idle_timeout
                    and not controller.get_scan_status().get("in_progress")
                ):
                    controller.request_shutdown()
                    return

        threading.Thread(target=_watchdog, daemon=True, name="parent-watchdog").start()

    try:
        httpd.serve_forever(poll_interval=0.2)
    finally:
        try:
            controller.prepare_shutdown()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass
        try:
            if lock_path.is_file():
                cur = json.loads(lock_path.read_text(encoding="utf-8"))
                if int(cur.get("pid", -1)) == os.getpid():
                    lock_path.unlink(missing_ok=True)
            else:
                lock_path.unlink(missing_ok=True)
        except Exception:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
