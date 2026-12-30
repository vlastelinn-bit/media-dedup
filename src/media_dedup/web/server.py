from __future__ import annotations

from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import threading
from urllib.parse import parse_qs, urlsplit

from media_dedup.projects import ProjectNotFoundError, ProjectQuarantineNotEmptyError
from media_dedup.quarantine import QuarantineConflictError, QuarantineSafetyError
from media_dedup.safety import ReadOnlySourceError
from media_dedup.web.app_controller import (
    DesktopHubController,
    HubError,
    NoActiveProjectError,
    ProjectOfflineError,
)
from media_dedup.web.state import WebAppState
from media_dedup.win_os import pick_folder_dialog

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_MAX_STREAM_CHUNK = 2 * 1024 * 1024  # 2 MB closed-handle buffer per HTTP 206 Range response
_MAX_POST_BYTES = 2 * 1024 * 1024
_BEACON_ROUTES = frozenset({"/api/app/window-closed", "/api/app/heartbeat"})
_LAUNCHER_APP_ROUTES = frozenset({"/api/app/shutdown", "/api/app/focus"})


class _DaemonThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def create_web_server(
    state: WebAppState,
    host: str = "127.0.0.1",
    port: int = 47835,
) -> tuple[ThreadingHTTPServer, str]:
    """v1.1 single-project server (100% backward compatible)."""
    return _build_server(state, state, None, host, port)


def create_desktop_web_server(
    controller: DesktopHubController,
    host: str = "127.0.0.1",
    port: int = 0,
) -> tuple[ThreadingHTTPServer, str]:
    """v2.0 desktop server: Startup Hub + one active `.mddp` project workspace."""
    return _build_server(controller, controller, controller, host, port)


def _build_server(
    sec,
    actions,
    hub: DesktopHubController | None,
    host: str,
    port: int,
) -> tuple[ThreadingHTTPServer, str]:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("Media-Dedup Web UI must bind strictly to loopback 127.0.0.1.")

    class Handler(BaseHTTPRequestHandler):
        server_version = "MediaDedupWeb/2.0"

        def log_message(self, format: str, *args) -> None:
            return

        def _server_port(self) -> int:
            return int(self.server.server_address[1])

        def _check_host_and_fetch_site(self) -> bool:
            srv_port = self._server_port()
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            allowed_hosts = {
                f"127.0.0.1:{srv_port}",
                f"localhost:{srv_port}",
                "127.0.0.1",
                "localhost",
            }
            if host_hdr not in allowed_hosts:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid Host header"})
                return False

            sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site == "cross-site":
                self._send_json(
                    HTTPStatus.FORBIDDEN, {"error": "Cross-site requests forbidden"}
                )
                return False
            return True

        def _has_valid_session_cookie(self) -> bool:
            raw_cookie = self.headers.get("Cookie") or ""
            if not raw_cookie:
                return False
            c = SimpleCookie()
            try:
                c.load(raw_cookie)
            except Exception:
                return False
            morsel = c.get("md_sid")
            return morsel is not None and morsel.value == sec.session_id

        def _has_valid_app_token(self) -> bool:
            if hub is None:
                return False
            tok = (self.headers.get("X-App-Token") or "").strip()
            return bool(tok) and tok == hub.app_token

        def _verify_post_security(self, route: str, body: dict | None = None) -> bool:
            if not self._check_host_and_fetch_site():
                return False

            # Native Win32 MediaDedup.exe launcher authenticates via `runtime_lock.json` X-App-Token
            if route in _LAUNCHER_APP_ROUTES and self._has_valid_app_token():
                return True

            if not self._has_valid_session_cookie():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Missing session cookie"})
                return False

            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                sp = urlsplit(origin)
                if (
                    sp.scheme != "http"
                    or sp.hostname not in ("127.0.0.1", "localhost")
                    or (sp.port is not None and sp.port != self._server_port())
                ):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid Origin"})
                    return False

            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            is_beacon = route in _BEACON_ROUTES
            if ctype != "application/json" and not (is_beacon and ctype in ("text/plain", "application/json")):
                self._send_json(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"error": "Content-Type must be application/json"},
                )
                return False

            csrf = (self.headers.get("X-CSRF-Token") or "").strip()
            if not csrf and is_beacon and isinstance(body, dict):
                csrf = str(body.get("csrf_token") or "").strip()
            if csrf != sec.csrf_token:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid X-CSRF-Token"})
                return False
            return True

        def _send_json(
            self,
            status: HTTPStatus | int,
            payload: dict,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _send_static(self, filename: str, content_type: str, set_cookie: bool = False) -> None:
            fpath = _STATIC_DIR / filename
            if not fpath.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Static asset not found"})
                return
            data = fpath.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            if set_cookie:
                self.send_header(
                    "Set-Cookie",
                    f"md_sid={sec.session_id}; HttpOnly; SameSite=Strict; Path=/",
                )
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _handle_stream(self, item_id: int) -> None:
            try:
                it = actions.get_item_for_media_serving(item_id)
                p = Path(it.path)
                file_size = p.stat().st_size
            except (KeyError, NoActiveProjectError, ReadOnlySourceError, OSError):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Media item unavailable"})
                return

            mime, _ = mimetypes.guess_type(p.name)
            content_type = mime or "application/octet-stream"
            range_hdr = (self.headers.get("Range") or "").strip()

            if not range_hdr:
                read_len = min(file_size, 16 * 1024 * 1024)
                with open(p, "rb") as f:
                    buf = f.read(read_len)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(buf)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                try:
                    self.wfile.write(buf)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                return

            m = _RANGE_RE.match(range_hdr)
            if not m or file_size == 0:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return

            start_s, end_s = m.group(1), m.group(2)
            if start_s == "" and end_s != "":
                suffix_len = int(end_s)
                start = max(0, file_size - suffix_len)
                end = file_size - 1
            else:
                start = int(start_s) if start_s else 0
                if end_s:
                    end = min(file_size - 1, int(end_s), start + _MAX_STREAM_CHUNK * 2 - 1)
                else:
                    end = min(file_size - 1, start + _MAX_STREAM_CHUNK - 1)

            if start < 0 or start >= file_size or end < start:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return

            length = end - start + 1
            with open(p, "rb") as f:
                f.seek(start)
                buf = f.read(length)

            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{start + len(buf) - 1}/{file_size}")
            self.send_header("Content-Length", str(len(buf)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                self.wfile.write(buf)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_GET(self) -> None:
            if not self._check_host_and_fetch_site():
                return
            parsed = urlsplit(self.path)
            route = parsed.path

            if route in ("/", "/index.html"):
                self._send_static("index.html", "text/html; charset=utf-8", set_cookie=True)
                return
            if route == "/styles.css":
                self._send_static("styles.css", "text/css; charset=utf-8")
                return
            if route == "/i18n.js":
                self._send_static("i18n.js", "application/javascript; charset=utf-8")
                return
            if route == "/app.js":
                self._send_static("app.js", "application/javascript; charset=utf-8")
                return

            if not self._has_valid_session_cookie() and not self._has_valid_app_token():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Session cookie required"})
                return

            try:
                if route == "/api/app/bootstrap":
                    if hub is not None:
                        self._send_json(HTTPStatus.OK, hub.get_bootstrap())
                    else:
                        snap = actions.get_snapshot()
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "app_version": "1.1",
                                "mode": "project",
                                "csrf_token": sec.csrf_token,
                                "project_info": {
                                    "project_id": None,
                                    "name": Path(snap["source_dir"]).name or snap["source_dir"],
                                    "roots": snap.get("source_roots", [snap["source_dir"]]),
                                },
                                "project": snap,
                                "draft_state": {},
                                "action_history": [],
                            },
                        )
                    return

                if route == "/api/bootstrap":
                    self._send_json(HTTPStatus.OK, actions.get_snapshot())
                    return

                if route == "/api/scan/status":
                    self._send_json(HTTPStatus.OK, actions.get_scan_status())
                    return

                if hub is not None:
                    if route == "/api/hub/state":
                        self._send_json(HTTPStatus.OK, hub.get_hub_state())
                        return
                    if route == "/api/settings":
                        self._send_json(HTTPStatus.OK, {"settings": hub.get_settings()})
                        return
                    if route == "/api/discovery/status":
                        self._send_json(HTTPStatus.OK, hub.get_discovery_status())
                        return
                    if route == "/api/history":
                        self._send_json(
                            HTTPStatus.OK, {"action_history": hub.get_action_history()}
                        )
                        return
                    if route == "/api/project/draft":
                        self._send_json(
                            HTTPStatus.OK, {"draft_state": hub.get_draft_state()}
                        )
                        return

                if route.startswith("/api/stream/"):
                    try:
                        iid = int(route.rsplit("/", 1)[-1])
                    except ValueError:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid item_id"})
                        return
                    self._handle_stream(iid)
                    return

                if route.startswith("/api/thumb/"):
                    try:
                        iid = int(route.rsplit("/", 1)[-1])
                        qs = parse_qs(parsed.query)
                        t_ms = int(qs.get("t_ms", ["1000"])[0])
                        max_side = max(64, min(720, int(qs.get("size", ["360"])[0])))
                        jpg = actions.get_thumbnail_bytes(iid, t_ms=t_ms, max_side=max_side)
                    except (ValueError, KeyError, NoActiveProjectError, ReadOnlySourceError, OSError) as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                        return

                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(jpg)))
                    self.send_header("Cache-Control", "private, max-age=300")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    try:
                        self.wfile.write(jpg)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        pass
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown route"})
            except NoActiveProjectError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc), "code": "no_active_project"})

        def do_POST(self) -> None:
            route = urlsplit(self.path).path

            clen = int(self.headers.get("Content-Length") or "0")
            if clen < 0 or clen > _MAX_POST_BYTES:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Payload too large"}
                )
                return

            raw = self.rfile.read(clen) if clen > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                if not isinstance(body, dict):
                    raise ValueError("JSON root must be an object")
            except Exception as exc:
                if not self._check_host_and_fetch_site():
                    return
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
                return

            if not self._verify_post_security(route, body):
                return

            try:
                # ---------------- Hub, Discovery, Settings, History & App Lifecycle (v2.0) ----------------
                if hub is not None:
                    if route == "/api/hub/pick-folder":
                        title = str(body.get("title") or "Выберите папку с медиафайлами")
                        chosen = pick_folder_dialog(title=title)
                        self._send_json(HTTPStatus.OK, {"path": chosen})
                        return

                    if route == "/api/hub/projects/create":
                        boot = hub.create_and_open_project(
                            name=str(body.get("name") or "Новый проект"),
                            roots=[str(r) for r in body.get("roots", [])],
                            excluded_paths=[str(e) for e in body.get("excluded_paths", [])],
                            start_scan=bool(body.get("start_scan", False)),
                        )
                        self._send_json(HTTPStatus.OK, boot)
                        return

                    if route == "/api/hub/projects/open":
                        boot = hub.open_project(str(body["project_id"]))
                        self._send_json(HTTPStatus.OK, boot)
                        return

                    if route == "/api/hub/projects/close":
                        hub.close_active_project()
                        self._send_json(HTTPStatus.OK, hub.get_bootstrap())
                        return

                    if route == "/api/hub/projects/delete":
                        hub.delete_project(
                            str(body["project_id"]),
                            force=bool(body.get("force", False)),
                        )
                        self._send_json(HTTPStatus.OK, hub.get_hub_state())
                        return

                    if route == "/api/hub/projects/rebind":
                        proj = hub.rebind_root(
                            str(body["project_id"]),
                            str(body["old_root"]),
                            str(body["new_root"]),
                        )
                        self._send_json(
                            HTTPStatus.OK, {"project": proj, "hub": hub.get_hub_state()}
                        )
                        return

                    if route == "/api/hub/projects/update-roots":
                        excluded = body.get("excluded_paths")
                        proj = hub.update_roots(
                            str(body["project_id"]),
                            [str(r) for r in body.get("roots", [])],
                            [str(e) for e in excluded] if excluded is not None else None,
                        )
                        self._send_json(
                            HTTPStatus.OK, {"project": proj, "hub": hub.get_hub_state()}
                        )
                        return

                    if route == "/api/discovery/start":
                        sr = body.get("search_roots")
                        st = hub.start_discovery_async(
                            [str(r) for r in sr] if sr else None
                        )
                        self._send_json(HTTPStatus.ACCEPTED, st)
                        return

                    if route == "/api/discovery/stop":
                        self._send_json(HTTPStatus.OK, hub.stop_discovery())
                        return

                    if route == "/api/project/draft":
                        draft = body.get("draft") if "draft" in body else body
                        hub.save_draft_state(draft)
                        self._send_json(HTTPStatus.OK, {"ok": True})
                        return

                    if route == "/api/history/record":
                        seq_id = hub.record_ui_action(
                            action_type=str(body["action_type"]),
                            summary=str(body.get("summary") or ""),
                            payload=body.get("payload") or {},
                        )
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "seq_id": seq_id,
                                "action_history": hub.get_action_history(),
                            },
                        )
                        return

                    if route == "/api/history/undo":
                        t_seq = body.get("target_seq_id")
                        res = hub.undo_latest_history_step(
                            int(t_seq) if t_seq is not None else None
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return

                    if route == "/api/settings":
                        patch = body.get("settings") if "settings" in body else body
                        updated = hub.update_settings(patch)
                        self._send_json(HTTPStatus.OK, {"settings": updated})
                        return

                    if route == "/api/app/heartbeat":
                        hub.record_heartbeat()
                        self._send_json(
                            HTTPStatus.OK,
                            {"ok": True, "focus_requests": hub.focus_requests},
                        )
                        return

                    if route == "/api/app/window-closed":
                        hub.window_closed()
                        self._send_json(HTTPStatus.OK, {"ok": True})
                        return

                    if route == "/api/app/focus":
                        hub.request_focus()
                        self._send_json(
                            HTTPStatus.OK,
                            {"ok": True, "focus_requests": hub.focus_requests},
                        )
                        return

                    if route == "/api/app/shutdown":
                        # Synchronously checkpoint & close `.mddp` WAL BEFORE returning HTTP 200
                        hub.prepare_shutdown()
                        self._send_json(HTTPStatus.OK, {"ok": True})
                        threading.Thread(target=hub.request_shutdown, daemon=True).start()
                        return

                # ---------------- Active Workspace Actions (v1.1 & v2.0) ----------------
                if route == "/api/arm":
                    armed = actions.set_armed(bool(body.get("armed", False)))
                    self._send_json(HTTPStatus.OK, {"armed": armed})
                    return

                if route == "/api/scan/start":
                    workers = max(1, min(16, int(body.get("workers", 8))))
                    limit_val = body.get("limit")
                    limit = int(limit_val) if limit_val else None
                    st = actions.start_scan_async(workers=workers, limit=limit)
                    self._send_json(HTTPStatus.ACCEPTED, st)
                    return

                if route == "/api/scan/stop":
                    st = actions.stop_scan()
                    self._send_json(HTTPStatus.OK, st)
                    return

                if route == "/api/scan/pause":
                    st = actions.set_scan_paused(bool(body.get("paused", True)))
                    self._send_json(HTTPStatus.OK, st)
                    return

                if route == "/api/scan/throttle":
                    st = actions.set_scan_quiet_mode(bool(body.get("quiet", False)))
                    self._send_json(HTTPStatus.OK, st)
                    return

                if route == "/api/scan/reset-cache":
                    workers = max(1, min(16, int(body.get("workers", 8))))
                    st = actions.reset_cache_and_rescan(workers=workers)
                    self._send_json(HTTPStatus.ACCEPTED, {"scan_status": st, "snapshot": actions.get_snapshot()})
                    return

                if route == "/api/cluster/set-canonical":
                    snap = actions.set_canonical(
                        cluster_key=str(body["cluster_key"]),
                        item_id=int(body["item_id"]),
                    )
                    if hub is not None:
                        snap = dict(snap)
                        snap["action_history"] = hub.get_action_history()
                    self._send_json(HTTPStatus.OK, snap)
                    return

                if route == "/api/whitelist/ignore-member":
                    gid = actions.ignore_member_from_cluster(
                        cluster_key=str(body["cluster_key"]),
                        item_id=int(body["item_id"]),
                        reason=str(body.get("reason", "user_not_duplicate")),
                    )
                    resp = {"group_id": gid, "snapshot": actions.get_snapshot()}
                    if hub is not None:
                        resp["action_history"] = hub.get_action_history()
                    self._send_json(HTTPStatus.OK, resp)
                    return

                if route == "/api/whitelist/ignore-pair":
                    gid = actions.ignore_pair_direct(
                        item_a_id=int(body["item_a_id"]),
                        item_b_id=int(body["item_b_id"]),
                        reason=str(body.get("reason", "subclip_ignored")),
                    )
                    resp = {"group_id": gid, "snapshot": actions.get_snapshot()}
                    if hub is not None:
                        resp["action_history"] = hub.get_action_history()
                    self._send_json(HTTPStatus.OK, resp)
                    return

                if route == "/api/whitelist/unignore":
                    snap = actions.unignore_group(str(body["group_id"]))
                    self._send_json(HTTPStatus.OK, snap)
                    return

                if route == "/api/quarantine/execute":
                    res = actions.execute_quarantine(
                        item_ids=[int(x) for x in body.get("item_ids", [])],
                        snapshot_version=int(body["snapshot_version"]),
                        force_override_warnings=bool(
                            body.get("force_override_warnings", False)
                        ),
                    )
                    resp = {"result": res, "snapshot": actions.get_snapshot()}
                    if hub is not None:
                        resp["action_history"] = hub.get_action_history()
                    self._send_json(HTTPStatus.OK, resp)
                    return

                if route == "/api/quarantine/undo":
                    res = actions.undo_quarantine_batch(str(body["batch_id"]))
                    self._send_json(
                        HTTPStatus.OK,
                        {"result": res, "snapshot": actions.get_snapshot()},
                    )
                    return

                if route == "/api/quarantine/restore":
                    raw_ids = body.get("item_ids")
                    item_ids = [int(x) for x in raw_ids] if raw_ids is not None else None
                    res = actions.restore_items(str(body["batch_id"]), item_ids)
                    self._send_json(
                        HTTPStatus.OK,
                        {"result": res, "snapshot": actions.get_snapshot()},
                    )
                    return

                if route == "/api/quarantine/recycle":
                    res = actions.recycle_batch(str(body["batch_id"]))
                    self._send_json(
                        HTTPStatus.OK,
                        {"result": res, "snapshot": actions.get_snapshot()},
                    )
                    return

                if route == "/api/quarantine/purge":
                    res = actions.purge_batch(
                        str(body["batch_id"]), bool(body.get("confirmed", False))
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {"result": res, "snapshot": actions.get_snapshot()},
                    )
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown POST endpoint"})
            except ProjectOfflineError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": str(exc),
                        "code": "offline_roots",
                        "offline_roots": exc.offline_roots,
                        "suggested_rebinds": exc.suggested_rebinds,
                    },
                )
            except ProjectQuarantineNotEmptyError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": str(exc),
                        "code": "quarantine_not_empty",
                        "remaining": exc.remaining,
                    },
                )
            except ProjectNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Project not found: {exc}"})
            except (
                QuarantineSafetyError,
                QuarantineConflictError,
                ReadOnlySourceError,
                HubError,
                ValueError,
                FileNotFoundError,
            ) as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            except KeyError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Missing field: {exc}"})

    httpd = _DaemonThreadingHTTPServer((host, int(port)), Handler)
    actual_port = int(httpd.server_address[1])
    return httpd, f"http://{host}:{actual_port}"
