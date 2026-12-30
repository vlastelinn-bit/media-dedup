from __future__ import annotations

import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from media_dedup.pipeline import VIDEO_EXTENSIONS
from media_dedup.win_os import list_logical_drives

BLACKLISTED_DIR_NAMES = frozenset(
    n.lower()
    for n in (
        "Windows",
        "Program Files",
        "Program Files (x86)",
        "ProgramData",
        "$Recycle.Bin",
        "System Volume Information",
        "node_modules",
        "SteamLibrary",
        "AppData",
        ".git",
        ".venv",
        "venv",
        "site-packages",
        "_MediaDedup_Quarantine",
        "_media_dedup_quarantine",
    )
)


@dataclass(slots=True)
class DiscoveredFolderGroup:
    folder_path: str
    drive_root: str
    video_count: int
    total_bytes: int
    sample_names: list[str] = field(default_factory=list)


def probe_header_duration_fast(path: Path) -> float | None:
    """Container-header duration in seconds, or None when the header has none / is unreadable."""
    try:
        import av

        with av.open(str(path)) as c:
            if c.duration:
                return float(c.duration) / float(av.time_base)
            for s in c.streams.video:
                if s.duration and s.time_base:
                    return float(s.duration * s.time_base)
    except Exception:
        return None
    return None


class SmartDiscoveryScanner:
    """4-stage funnel: dir blacklist -> extension+size -> header duration -> folder grouping."""

    def default_search_roots(self) -> list[Path]:
        roots: list[Path] = []
        home = Path(os.path.expanduser("~"))
        for sub in ("Videos", "Downloads", "Desktop", "Documents", "Pictures"):
            p = home / sub
            if p.is_dir():
                roots.append(p)
        for d in list_logical_drives():
            if not d.is_system:
                roots.append(Path(d.root))
        return roots

    def discover(
        self,
        search_roots: Sequence[Path] | None = None,
        min_duration_sec: float = 3.0,
        min_file_size_kb: int = 128,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[dict], None] | None = None,
    ) -> list[DiscoveredFolderGroup]:
        roots = [Path(r) for r in (search_roots if search_roots is not None else self.default_search_roots())]
        min_bytes = max(0, int(min_file_size_kb)) * 1024
        folders_checked = 0
        videos_found = 0
        groups: dict[str, DiscoveredFolderGroup] = {}

        def cancelled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        def report(current: str) -> None:
            if progress_cb is not None:
                progress_cb(
                    {
                        "folders_checked": folders_checked,
                        "videos_found": videos_found,
                        "current": current,
                    }
                )

        for root in roots:
            if cancelled():
                break
            try:
                root_res = root.resolve()
            except OSError:
                continue
            if not root_res.is_dir():
                continue
            stack = [root_res]
            while stack:
                if cancelled():
                    break
                cur = stack.pop()
                folders_checked += 1
                try:
                    entries = list(os.scandir(cur))
                except OSError:
                    continue
                if any(e.name.lower() == ".nomedia" for e in entries):
                    continue
                for e in entries:
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            if e.name.lower() not in BLACKLISTED_DIR_NAMES:
                                stack.append(Path(e.path))
                            continue
                        if not e.is_file(follow_symlinks=False):
                            continue
                        if Path(e.name).suffix.lower() not in VIDEO_EXTENSIONS:
                            continue
                        size = e.stat().st_size
                    except OSError:
                        continue
                    if size < min_bytes:
                        continue
                    dur = probe_header_duration_fast(Path(e.path))
                    if dur is not None and dur < min_duration_sec:
                        continue  # confirmed short clip; unknown duration (None) is kept
                    rel = Path(e.path).relative_to(root_res)
                    group_dir = root_res / rel.parts[0] if len(rel.parts) > 1 else root_res
                    key = str(group_dir)
                    g = groups.get(key)
                    if g is None:
                        g = DiscoveredFolderGroup(
                            folder_path=key,
                            drive_root=group_dir.anchor,
                            video_count=0,
                            total_bytes=0,
                        )
                        groups[key] = g
                    g.video_count += 1
                    g.total_bytes += size
                    if len(g.sample_names) < 3:
                        g.sample_names.append(e.name)
                    videos_found += 1
                if folders_checked % 50 == 0:
                    report(str(cur))
        report("")
        return sorted(groups.values(), key=lambda g: (-g.video_count, g.folder_path.lower()))
