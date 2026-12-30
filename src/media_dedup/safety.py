from __future__ import annotations

from collections.abc import Iterable, Sequence
import os
from pathlib import Path


class ReadOnlySourceError(PermissionError):
    """Raised when a path violates protected media source containment rules."""


def assert_path_outside_source(
    target_path: str | Path,
    protected_sources: str | Path | Iterable[str | Path],
) -> None:
    """Ensure `target_path` cannot write inside any protected source media directory."""
    resolved_target = Path(target_path).resolve()
    if isinstance(protected_sources, (str, Path)):
        sources = [protected_sources]
    else:
        sources = list(protected_sources)

    for src in sources:
        resolved_src = Path(src).resolve()
        if resolved_target == resolved_src or resolved_src in resolved_target.parents:
            raise ReadOnlySourceError(
                f"Refusing to write output '{resolved_target}' inside protected read-only source '{resolved_src}'."
            )


def assert_path_inside_source(
    target_path: str | Path,
    source_dir: str | Path,
    forbid_symlinks: bool = True,
) -> Path:
    """Ensure `target_path` is strictly inside `source_dir` and is not a symlink escaping outside."""
    raw = Path(target_path)
    if forbid_symlinks and raw.exists() and raw.is_symlink():
        raise ReadOnlySourceError(f"Refusing to operate on symlink '{raw}'.")

    resolved_target = raw.resolve()
    resolved_src = Path(source_dir).resolve()
    if resolved_target == resolved_src or resolved_src not in resolved_target.parents:
        raise ReadOnlySourceError(
            f"Path '{resolved_target}' is outside active source directory '{resolved_src}'."
        )
    return resolved_target


def validate_quarantine_dir(
    quarantine_dir: str | Path,
    source_dir: str | Path,
) -> Path:
    """
    Validate quarantine directory:
    1. Must not be equal to `source_dir`.
    2. Must not be an ancestor containing `source_dir` (except drive root when source is a subfolder).
    3. Must not reside inside `source_dir` (unless `source_dir` itself is a drive root like `W:\\`,
       in which case a top-level `_media_dedup_quarantine` folder is allowed and excluded from scan).
    """
    q_res = Path(quarantine_dir).resolve()
    s_res = Path(source_dir).resolve()

    if q_res == s_res:
        raise ReadOnlySourceError(
            f"Quarantine directory '{q_res}' cannot equal source directory '{s_res}'."
        )

    # Forbid quarantine_dir from wrapping/containing source_dir (e.g. quarantine=tmp_path, source=tmp_path/media)
    if q_res in s_res.parents:
        raise ReadOnlySourceError(
            f"Quarantine directory '{q_res}' cannot be an ancestor containing source directory '{s_res}'."
        )

    # Forbid quarantine_dir inside source_dir unless source_dir is a filesystem root (s_res.parent == s_res)
    is_drive_root = s_res.parent == s_res
    if s_res in q_res.parents and not is_drive_root:
        raise ReadOnlySourceError(
            f"Quarantine directory '{q_res}' cannot reside inside protected source '{s_res}'."
        )

    return q_res


def assert_path_inside_roots(
    target_path: str | Path,
    roots: Sequence[str | Path],
    excluded_paths: Sequence[str | Path] = (),
    forbid_symlinks: bool = True,
) -> Path:
    """Ensure `target_path` is strictly inside at least one of `roots` and not in an excluded path."""
    raw = Path(target_path)
    if forbid_symlinks and raw.is_symlink():
        raise ReadOnlySourceError(f"Refusing to operate on symlink '{raw}'.")
    resolved = raw.resolve()
    for ex in excluded_paths:
        ex_res = Path(ex).resolve()
        if resolved == ex_res or ex_res in resolved.parents:
            raise ReadOnlySourceError(f"Path '{resolved}' is inside excluded path '{ex_res}'.")
    for root in roots:
        r = Path(root).resolve()
        if resolved != r and r in resolved.parents:
            return resolved
    raise ReadOnlySourceError(f"Path '{resolved}' is outside all project roots.")


QUARANTINE_DIRNAME = "_MediaDedup_Quarantine"


def _find_posix_mountpoint(p: Path) -> Path:
    cur = p
    while not os.path.ismount(cur) and cur.parent != cur:
        cur = cur.parent
    return cur


def resolve_quarantine_dir_for_file(
    file_path: str | Path,
    project_id: str,
    roots: Sequence[str | Path],
    custom_quarantine_dir: str = "",
) -> Path:
    """Quarantine dir on the file's own volume (instant os.replace), or the custom dir."""
    if custom_quarantine_dir:
        return Path(custom_quarantine_dir).resolve() / project_id
    resolved = Path(file_path).resolve()
    if os.name == "nt":
        return Path(resolved.anchor) / QUARANTINE_DIRNAME / project_id

    # POSIX (Linux / macOS): `/` is owned by root, so use writable mountpoint (for external drives)
    # or a sibling `_MediaDedup_Quarantine/<project_id>` next to the matching project root (same st_dev -> instant os.replace).
    mp = _find_posix_mountpoint(resolved)
    if mp != Path("/") and os.access(mp, os.W_OK):
        cand = mp / QUARANTINE_DIRNAME / project_id
        # Ensure `mp` isn't equal to a project root unless `mp` is a mount root
        if not any(Path(r).resolve() == mp for r in roots):
            return cand

    for r in roots:
        r_res = Path(r).resolve()
        if resolved == r_res or r_res in resolved.parents:
            base = r_res.parent if r_res.parent != r_res else Path.home() / ".local" / "share"
            return base / QUARANTINE_DIRNAME / project_id

    fallback_base = resolved.parent if resolved.parent != resolved else Path.home() / ".local" / "share"
    return fallback_base / QUARANTINE_DIRNAME / project_id
