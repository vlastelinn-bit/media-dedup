from __future__ import annotations

import dataclasses
import threading
import time
import secrets
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Callable, Sequence

from media_dedup.discovery import SmartDiscoveryScanner
from media_dedup.projects import ProjectManager, ProjectQuarantineNotEmptyError, ProjectSummary
from media_dedup.quarantine import QuarantineConflictError, QuarantineSafetyError
from media_dedup.settings import (
    AppSettings,
    load_settings,
    save_settings,
    settings_to_dedup_config,
)
from media_dedup.web.state import WebAppState
from media_dedup.win_os import list_logical_drives

MAX_DRAFT_BYTES = 1_000_000
UI_RECORDABLE_ACTIONS = frozenset({"stage_autosafe", "clear_stage", "toggle_stage"})


class HubError(RuntimeError):
    """Operational error reported to the UI as HTTP 409."""


class NoActiveProjectError(HubError):
    pass


class ProjectOfflineError(HubError):
    def __init__(self, project_id: str, offline_roots: list[str], suggested_rebinds: list[dict]):
        super().__init__(
            "Project folders are offline: " + ", ".join(offline_roots)
            + ". Rebind the drive letter or disable the missing folder first."
        )
        self.project_id = project_id
        self.offline_roots = offline_roots
        self.suggested_rebinds = suggested_rebinds


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class DesktopHubController:
    """Owns the Startup Hub, the single active `.mddp` project workspace, discovery, history and app lifecycle."""

    def __init__(
        self,
        data_dir: Path,
        shutdown_callback: Callable[[], None] | None = None,
        close_grace_sec: float = 4.0,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.pm = ProjectManager(self.data_dir / "projects")
        self.settings: AppSettings = load_settings(self.data_dir)
        self.csrf_token = secrets.token_urlsafe(32)
        self.session_id = secrets.token_urlsafe(32)
        self.app_token = secrets.token_urlsafe(32)
        self._lock = threading.RLock()
        self._state: WebAppState | None = None
        self._project_id: str | None = None
        self._project_name = ""

        self._disc_thread: threading.Thread | None = None
        self._disc_cancel = threading.Event()
        self._disc_status: dict = self._empty_discovery_status()

        self._shutdown_cb = shutdown_callback
        self._shutdown_requested = False
        self._close_grace_sec = close_grace_sec
        self._close_timer: threading.Timer | None = None
        self._last_heartbeat = time.monotonic()
        self.focus_requests = 0

    # ------------------------------------------------------------------ hub & projects

    def get_hub_state(self) -> dict:
        return {
            "projects": [dataclasses.asdict(s) for s in self.pm.list_projects()],
            "settings": dataclasses.asdict(self.settings),
            "drives": [dataclasses.asdict(d) for d in list_logical_drives()],
            "active_project_id": self._project_id,
        }

    def create_and_open_project(
        self,
        name: str,
        roots: Sequence[str | Path],
        excluded_paths: Sequence[str | Path] = (),
        start_scan: bool = False,
    ) -> dict:
        for r in roots:
            if not Path(r).is_dir():
                raise HubError(f"Folder does not exist: {r}")
        summary = self.pm.create_project(name, roots, excluded_paths)
        self.open_project(summary.project_id)
        if start_scan:
            workers = self.settings.workers if self.settings.workers > 0 else 8
            self.start_scan_async(workers=workers)
        return self.get_bootstrap()

    def open_project(self, project_id: str) -> dict:
        summary = self.pm.get_summary(project_id)
        if summary.offline_roots:
            raise ProjectOfflineError(project_id, summary.offline_roots, summary.suggested_rebinds)
        with self._lock:
            if self._state is not None:
                self.close_active_project()
            store = self.pm.open_storage(project_id)
            try:
                roots = [r["path"] for r in store.list_project_roots()]
                excluded = store.list_excluded_paths()
                custom = (
                    self.settings.custom_quarantine_dir
                    if self.settings.quarantine_mode == "custom"
                    else ""
                )
                state = WebAppState(
                    roots[0],
                    source_roots=roots,
                    excluded_paths=excluded,
                    store=store,
                    project_id=project_id,
                    custom_quarantine_dir=custom,
                    dedup_config=settings_to_dedup_config(self.settings),
                    stage2_mode=self.settings.stage2_mode,
                    min_duration_sec=self.settings.min_duration_sec,
                )
            except Exception as exc:
                store.checkpoint_and_close()
                if isinstance(exc, (OSError, ValueError)):
                    raise HubError(f"Cannot open project: {exc}") from exc
                raise
            self._state = state
            self._project_id = project_id
            self._project_name = summary.name
        self.pm.touch(project_id)
        return self.get_bootstrap()

    def close_active_project(self) -> None:
        with self._lock:
            state = self._state
            if state is None:
                return
            pid = self._project_id
            state.stop_scan()
            deadline = time.monotonic() + 15.0
            while state.scan_in_progress and time.monotonic() < deadline:
                time.sleep(0.05)
            self._state = None
            self._project_id = None
            self._project_name = ""
            state.close()  # PRAGMA wal_checkpoint(TRUNCATE) -> single portable .mddp
        if pid:
            try:
                self.pm.touch(pid)
            except KeyError:
                pass

    def delete_project(self, project_id: str, force: bool = False) -> None:
        if project_id == self._project_id:
            # never delete a project out from under an open workspace
            if not force and self._state is not None:
                remaining = self._state.store.count_active_quarantined()
                if remaining:
                    raise ProjectQuarantineNotEmptyError(project_id, remaining)
            self.close_active_project()
        self.pm.delete_project(project_id, force=force)

    def rebind_root(self, project_id: str, old_root: str, new_root: str) -> dict:
        if project_id == self._project_id:
            self.close_active_project()
        return dataclasses.asdict(self.pm.rebind_project_root(project_id, old_root, new_root))

    def update_roots(
        self, project_id: str, roots: Sequence[str], excluded_paths: Sequence[str] | None = None
    ) -> dict:
        if project_id == self._project_id:
            self.close_active_project()
        return dataclasses.asdict(self.pm.update_project_roots(project_id, roots, excluded_paths))

    # ------------------------------------------------------------------ settings

    def get_settings(self) -> dict:
        return dataclasses.asdict(self.settings)

    def update_settings(self, patch: dict) -> dict:
        known = {f.name for f in dataclasses.fields(AppSettings)}
        merged = dataclasses.asdict(self.settings)
        merged.update({k: v for k, v in patch.items() if k in known})
        try:
            self.settings = save_settings(self.data_dir, AppSettings(**merged))
        except (TypeError, ValueError) as exc:
            raise HubError(f"Invalid settings: {exc}") from exc
        return dataclasses.asdict(self.settings)

    # ------------------------------------------------------------------ smart discovery

    @staticmethod
    def _empty_discovery_status() -> dict:
        return {
            "running": False,
            "done": False,
            "cancelled": False,
            "error": "",
            "folders_checked": 0,
            "videos_found": 0,
            "current": "",
            "groups": [],
        }

    def start_discovery_async(self, search_roots: Sequence[str] | None = None) -> dict:
        roots: list[Path] | None = None
        if search_roots:
            roots = [Path(r) for r in search_roots]
            for r in roots:
                if not r.is_dir():
                    raise HubError(f"Search folder does not exist: {r}")
        with self._lock:
            if self._disc_status["running"]:
                raise HubError("Discovery is already running.")
            self._disc_cancel = threading.Event()
            self._disc_status = self._empty_discovery_status()
            self._disc_status["running"] = True
            cancel = self._disc_cancel
            min_dur = self.settings.min_duration_sec
            min_kb = self.settings.min_file_size_kb

        def _progress(ev: dict) -> None:
            with self._lock:
                self._disc_status.update(ev)

        def _run() -> None:
            try:
                groups = SmartDiscoveryScanner().discover(
                    roots,
                    min_duration_sec=min_dur,
                    min_file_size_kb=min_kb,
                    cancel_event=cancel,
                    progress_cb=_progress,
                )
                with self._lock:
                    self._disc_status["groups"] = [dataclasses.asdict(g) for g in groups]
                    self._disc_status["cancelled"] = cancel.is_set()
                    self._disc_status["done"] = True
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._disc_status["error"] = str(exc)
            finally:
                with self._lock:
                    self._disc_status["running"] = False

        self._disc_thread = threading.Thread(target=_run, daemon=True, name="discovery")
        self._disc_thread.start()
        return self.get_discovery_status()

    def get_discovery_status(self) -> dict:
        with self._lock:
            return dict(self._disc_status)

    def stop_discovery(self) -> dict:
        self._disc_cancel.set()
        return self.get_discovery_status()

    def wait_discovery(self, timeout: float = 30.0) -> None:
        th = self._disc_thread
        if th is not None:
            th.join(timeout)

    # ------------------------------------------------------------------ workspace (delegating, history-recording)

    def _require_state(self) -> WebAppState:
        st = self._state
        if st is None:
            raise NoActiveProjectError("No project is open.")
        return st

    @property
    def active_state(self) -> WebAppState | None:
        return self._state

    def get_snapshot(self) -> dict:
        snap = dict(self._require_state().get_snapshot())
        snap["csrf_token"] = self.csrf_token  # the desktop server authenticates with the hub token
        return snap

    def get_scan_status(self) -> dict:
        st = self._state
        if st is None:
            return {"in_progress": False, "phase": "idle", "done": 0, "total": 0, "error": "",
                    "timings": {}, "cancelled": False}
        return st.get_scan_status()

    def set_armed(self, armed: bool) -> bool:
        return self._require_state().set_armed(armed)

    def start_scan_async(self, workers: int = 8, limit: int | None = None) -> dict:
        return self._require_state().start_scan_async(workers=workers, limit=limit)

    def stop_scan(self) -> dict:
        return self._require_state().stop_scan()

    def set_scan_paused(self, paused: bool) -> dict:
        return self._require_state().set_scan_paused(paused)

    def set_scan_quiet_mode(self, quiet: bool) -> dict:
        return self._require_state().set_scan_quiet_mode(quiet)

    def reset_cache_and_rescan(self, workers: int = 8) -> dict:
        eff_w = workers if workers > 0 else (self.settings.workers if self.settings.workers > 0 else 8)
        return self._require_state().reset_cache_and_rescan(workers=eff_w)

    def get_item_for_media_serving(self, item_id: int):
        return self._require_state().get_item_for_media_serving(item_id)

    def get_thumbnail_bytes(self, item_id: int, t_ms: int = 1000, max_side: int = 360) -> bytes:
        return self._require_state().get_thumbnail_bytes(item_id, t_ms=t_ms, max_side=max_side)

    def _record(self, action_type: str, summary: str, payload: dict) -> int:
        return self._require_state().store.append_action_history(action_type, summary, payload)

    def set_canonical(self, cluster_key: str, item_id: int) -> dict:
        st = self._require_state()
        previous = st.store.load_canonical_overrides().get(cluster_key)
        st.set_canonical(cluster_key, item_id)
        self._record(
            "set_canonical",
            f"Эталон кластера {cluster_key}",
            {"cluster_key": cluster_key, "item_id": int(item_id), "previous_path": previous},
        )
        return self.get_snapshot()

    def ignore_member_from_cluster(self, cluster_key: str, item_id: int, reason: str = "user_not_duplicate") -> str:
        gid = self._require_state().ignore_member_from_cluster(cluster_key, item_id, reason)
        self._record("whitelist_add", f"Не дубликат: #{item_id}", {"group_id": gid})
        return gid

    def ignore_pair_direct(self, item_a_id: int, item_b_id: int, reason: str = "subclip_ignored") -> str:
        gid = self._require_state().ignore_pair_direct(item_a_id, item_b_id, reason)
        self._record("whitelist_add", f"Игнор пары #{item_a_id}/#{item_b_id}", {"group_id": gid})
        return gid

    def unignore_group(self, group_id: str) -> dict:
        self._require_state().unignore_group(group_id)
        return self.get_snapshot()

    def execute_quarantine(self, item_ids: list[int], snapshot_version: int, force_override_warnings: bool = False) -> dict:
        st = self._require_state()
        res = st.execute_quarantine(item_ids, snapshot_version, force_override_warnings)
        if res.get("moved_count", 0) > 0:
            self._record(
                "quarantine_move",
                f"В карантин: {res['moved_count']} файл(ов)",
                {"batch_id": res["batch_id"], "moved_count": res["moved_count"]},
            )
        return res

    def undo_quarantine_batch(self, batch_id: str) -> dict:
        return self._require_state().undo_quarantine_batch(batch_id)

    def restore_items(self, batch_id: str, item_ids: list[int] | None = None) -> dict:
        return self._require_state().restore_items(batch_id, item_ids)

    def recycle_batch(self, batch_id: str) -> dict:
        return self._require_state().recycle_batch(batch_id)

    def purge_batch(self, batch_id: str, confirmed: bool) -> dict:
        return self._require_state().purge_batch(batch_id, confirmed)

    # ------------------------------------------------------------------ draft & history

    def save_draft_state(self, draft: dict) -> None:
        import json

        if not isinstance(draft, dict):
            raise HubError("Draft must be an object.")
        if len(json.dumps(draft, ensure_ascii=False)) > MAX_DRAFT_BYTES:
            raise HubError("Draft too large.")
        st = self._require_state()
        with st._lock:
            st.store.save_ui_draft(draft)

    def get_draft_state(self) -> dict:
        return self._require_state().store.load_ui_draft()

    def record_ui_action(self, action_type: str, summary: str, payload: dict) -> int:
        if action_type not in UI_RECORDABLE_ACTIONS:
            raise HubError(f"Action '{action_type}' cannot be recorded from the UI.")
        return self._record(action_type, summary, payload if isinstance(payload, dict) else {})

    def get_action_history(self) -> list[dict]:
        return self._require_state().store.list_action_history()

    def undo_latest_history_step(self, target_seq_id: int | None = None) -> dict:
        st = self._require_state()
        with st._lock:
            active = [h for h in st.store.list_action_history() if not h["undone"]]
            if not active:
                raise HubError("Nothing to undo.")
            if target_seq_id is None:
                steps = [active[-1]]
            else:
                steps = [h for h in active if h["seq_id"] >= int(target_seq_id)]
                if not steps or steps[0]["seq_id"] != int(target_seq_id):
                    raise HubError(f"History step #{target_seq_id} is not undoable.")
            undone: list[dict] = []
            for h in reversed(steps):
                note = self._undo_one(st, h)
                st.store.mark_history_undone(h["seq_id"])
                undone.append({"seq_id": h["seq_id"], "action_type": h["action_type"], "note": note})
            st.rebuild_view()
            return {
                "undone": undone,
                "snapshot": self.get_snapshot(),
                "draft_state": st.store.load_ui_draft(),
                "action_history": st.store.list_action_history(),
            }

    def _undo_one(self, st: WebAppState, h: dict) -> str:
        kind, p = h["action_type"], h["payload"]
        if kind == "set_canonical":
            if p.get("previous_path"):
                st.store.set_canonical_override(p["cluster_key"], p["previous_path"], _now())
            else:
                st.store.delete_canonical_override(p["cluster_key"])
            return ""
        if kind == "whitelist_add":
            st.store.remove_ignored_group(p["group_id"])
            return ""
        if kind == "quarantine_move":
            batch = st.store.get_quarantine_batch(p["batch_id"])
            if batch is None or batch["status"] in ("recycled", "purged"):
                return "irreversible: files already sent to Recycle Bin / deleted"
            res = st.undo_quarantine_batch(p["batch_id"])
            if res["conflicts"]:
                raise QuarantineConflictError(
                    "Cannot fully restore quarantine batch: "
                    + "; ".join(c["reason"] for c in res["conflicts"])
                )
            return ""
        if kind in ("stage_autosafe", "clear_stage", "toggle_stage"):
            draft = st.store.load_ui_draft()
            draft["stagedIds"] = list(p.get("previous_staged_ids", []))
            st.store.save_ui_draft(draft)
            return ""
        return f"unknown action '{kind}' skipped"

    # ------------------------------------------------------------------ bootstrap & lifecycle

    def get_bootstrap(self) -> dict:
        base = {
            "app_version": "2.0",
            "csrf_token": self.csrf_token,
            "settings": dataclasses.asdict(self.settings),
        }
        st = self._state
        if st is None:
            return {**base, "mode": "hub", "hub": self.get_hub_state()}
        return {
            **base,
            "mode": "project",
            "project_info": {
                "project_id": self._project_id,
                "name": self._project_name,
                "roots": [str(r) for r in st.source_roots],
            },
            "project": self.get_snapshot(),
            "draft_state": st.store.load_ui_draft(),
            "action_history": st.store.list_action_history(),
        }

    def record_heartbeat(self) -> None:
        self._last_heartbeat = time.monotonic()
        t = self._close_timer
        if t is not None:
            t.cancel()
            self._close_timer = None

    def seconds_since_heartbeat(self) -> float:
        return time.monotonic() - self._last_heartbeat

    def window_closed(self) -> None:
        """`sendBeacon` from `beforeunload`: shut down after a grace period unless the page reloads."""
        self.record_heartbeat()
        t = threading.Timer(self._close_grace_sec, self.request_shutdown)
        t.daemon = True
        self._close_timer = t
        t.start()

    def request_focus(self) -> None:
        self.focus_requests += 1

    @property
    def shutdown_requested(self) -> bool:
        return self._shutdown_requested

    def prepare_shutdown(self) -> None:
        """Synchronously cancel background jobs and checkpoint/close active `.mddp` WAL."""
        self._disc_cancel.set()
        t = self._close_timer
        if t is not None:
            t.cancel()
            self._close_timer = None
        self.close_active_project()

    def request_shutdown(self) -> None:
        with self._lock:
            if self._shutdown_requested:
                return
            self._shutdown_requested = True
        try:
            self.prepare_shutdown()
        finally:
            if self._shutdown_cb is not None:
                self._shutdown_cb()
