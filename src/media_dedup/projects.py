from __future__ import annotations

import os
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from media_dedup.storage import SQLiteStorage
from media_dedup.win_os import get_volume_serial, list_logical_drives

MDDP_SUFFIX = ".mddp"


class ProjectQuarantineNotEmptyError(RuntimeError):
    """Deleting a project while its quarantine still holds moved files (HTTP 409)."""

    def __init__(self, project_id: str, remaining: int) -> None:
        super().__init__(
            f"Project {project_id} still has {remaining} file(s) in quarantine; restore or recycle them first."
        )
        self.project_id = project_id
        self.remaining = remaining


class ProjectNotFoundError(KeyError):
    pass


@dataclass(slots=True)
class ProjectSummary:
    project_id: str
    name: str
    mddp_path: str
    mddp_size_bytes: int
    roots: list[str]
    offline_roots: list[str]
    suggested_rebinds: list[dict]
    total_indexed: int
    quarantined_active_count: int
    created_at: str
    updated_at: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ProjectManager:
    """Registry of `.mddp` project containers stored in a single projects directory."""

    def __init__(self, projects_dir: Path) -> None:
        self.projects_dir = Path(projects_dir)
        self.projects_dir.mkdir(parents=True, exist_ok=True)

    # --- paths ---

    def get_project_path(self, project_id: str) -> Path:
        if not project_id or not all(c.isalnum() or c in "-_" for c in project_id):
            raise ProjectNotFoundError(project_id)
        p = self.projects_dir / f"{project_id}{MDDP_SUFFIX}"
        if not p.is_file():
            raise ProjectNotFoundError(project_id)
        return p

    def open_storage(self, project_id: str) -> SQLiteStorage:
        return SQLiteStorage(self.get_project_path(project_id))

    # --- summaries ---

    def _summarize(self, project_id: str, path: Path, st: SQLiteStorage) -> ProjectSummary:
        meta = st.get_project_meta()
        roots = [r["path"] for r in st.list_project_roots()]
        offline: list[str] = []
        suggestions: list[dict] = []
        drives = None
        for r in st.list_project_roots():
            if Path(r["path"]).is_dir():
                continue
            offline.append(r["path"])
            if drives is None:
                drives = list_logical_drives()
            anchor = Path(r["path"]).anchor
            tail = r["path"][len(anchor):]
            for d in drives:
                if r["volume_serial"] and d.volume_serial == r["volume_serial"] and d.root != anchor:
                    cand = os.path.join(d.root, tail)
                    if Path(cand).is_dir():
                        suggestions.append({"old_root": r["path"], "new_root": cand})
        size = path.stat().st_size
        wal = Path(str(path) + "-wal")
        if wal.exists():
            size += wal.stat().st_size
        return ProjectSummary(
            project_id=project_id,
            name=meta.get("name", project_id),
            mddp_path=str(path),
            mddp_size_bytes=size,
            roots=roots,
            offline_roots=offline,
            suggested_rebinds=suggestions,
            total_indexed=st.count_media_items(),
            quarantined_active_count=st.count_active_quarantined(),
            created_at=meta.get("created_at", ""),
            updated_at=meta.get("updated_at", ""),
        )

    def get_summary(self, project_id: str) -> ProjectSummary:
        path = self.get_project_path(project_id)
        st = SQLiteStorage(path)
        try:
            s = self._summarize(project_id, path, st)
        finally:
            st.checkpoint_and_close()
        return s

    def list_projects(self) -> list[ProjectSummary]:
        out: list[ProjectSummary] = []
        for p in sorted(self.projects_dir.glob(f"*{MDDP_SUFFIX}")):
            try:
                out.append(self.get_summary(p.stem))
            except (sqlite3.DatabaseError, OSError):
                continue  # corrupt/foreign file: never crash the Hub
        out.sort(key=lambda s: s.updated_at, reverse=True)
        return out

    # --- mutations ---

    def create_project(
        self,
        name: str,
        roots: Sequence[str | Path],
        excluded_paths: Sequence[str | Path] = (),
    ) -> ProjectSummary:
        clean_roots = []
        for r in roots:
            rp = str(Path(r).resolve())
            if rp not in clean_roots:
                clean_roots.append(rp)
        if not clean_roots:
            raise ValueError("A project needs at least one folder.")
        project_id = uuid.uuid4().hex[:12]
        path = self.projects_dir / f"{project_id}{MDDP_SUFFIX}"
        st = SQLiteStorage(path)
        try:
            now = _now()
            st.set_project_meta(project_id=project_id, name=name.strip() or project_id, created_at=now, updated_at=now)
            st.set_project_roots([(r, get_volume_serial(r)) for r in clean_roots])
            st.set_excluded_paths([str(Path(e).resolve()) for e in excluded_paths])
        finally:
            st.checkpoint_and_close()
        return self.get_summary(project_id)

    def touch(self, project_id: str) -> None:
        st = self.open_storage(project_id)
        try:
            st.set_project_meta(updated_at=_now())
        finally:
            st.checkpoint_and_close()

    def update_project_roots(
        self,
        project_id: str,
        roots: Sequence[str | Path],
        excluded_paths: Sequence[str | Path] | None = None,
    ) -> ProjectSummary:
        clean = list(dict.fromkeys(str(Path(r).resolve()) for r in roots))
        if not clean:
            raise ValueError("A project needs at least one folder.")
        st = self.open_storage(project_id)
        try:
            st.set_project_roots([(r, get_volume_serial(r)) for r in clean])
            if excluded_paths is not None:
                st.set_excluded_paths([str(Path(e).resolve()) for e in excluded_paths])
            st.set_project_meta(updated_at=_now())
        finally:
            st.checkpoint_and_close()
        return self.get_summary(project_id)

    def rebind_project_root(self, project_id: str, old_root: str, new_root: str) -> ProjectSummary:
        new_path = Path(new_root)
        if not new_path.is_dir():
            raise FileNotFoundError(f"New root does not exist: {new_root}")
        st = self.open_storage(project_id)
        try:
            st.rebase_root_prefix(str(old_root), str(new_path.resolve()), get_volume_serial(new_path))
            st.set_project_meta(updated_at=_now())
        finally:
            st.checkpoint_and_close()
        return self.get_summary(project_id)

    def delete_project(self, project_id: str, force: bool = False) -> None:
        path = self.get_project_path(project_id)
        st = SQLiteStorage(path)
        try:
            remaining = st.count_active_quarantined()
        finally:
            st.checkpoint_and_close()
        if remaining and not force:
            raise ProjectQuarantineNotEmptyError(project_id, remaining)
        for suffix in ("", "-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)

    def import_legacy_sqlite(self, legacy_db: Path, name: str, root_dir: Path) -> ProjectSummary:
        """Import a v1.x cache DB (hashes, stage2 cosines, stream meta) as a ready `.mddp` project."""
        legacy_db = Path(legacy_db)
        if not legacy_db.is_file():
            raise FileNotFoundError(str(legacy_db))
        project_id = uuid.uuid4().hex[:12]
        dest = self.projects_dir / f"{project_id}{MDDP_SUFFIX}"
        src = sqlite3.connect(f"file:{legacy_db.as_posix()}?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(str(dest))
            try:
                src.backup(dst)  # includes unflushed WAL pages; legacy file is never modified
            finally:
                dst.close()
        finally:
            src.close()
        st = SQLiteStorage(dest)
        try:
            now = _now()
            root = str(Path(root_dir).resolve())
            st.set_project_meta(project_id=project_id, name=name, created_at=now, updated_at=now)
            st.set_project_roots([(root, get_volume_serial(root))])
        finally:
            st.checkpoint_and_close()
        return self.get_summary(project_id)
