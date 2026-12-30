from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import errno
import json
import os
from pathlib import Path
import re
import shutil
import time
import uuid

from media_dedup.probe import compute_fast_blake2b, compute_full_blake2b
from media_dedup.safety import (
    assert_path_inside_roots,
    resolve_quarantine_dir_for_file,
    validate_quarantine_dir,
)
from media_dedup.storage import SQLiteStorage


class QuarantineSafetyError(RuntimeError):
    """Raised when a safety/insurance invariant blocks a quarantine mutation."""


class QuarantineConflictError(RuntimeError):
    """Raised on stale snapshot_version, concurrent scan lock, or file restore collision."""


@dataclass(slots=True)
class RichClusterMember:
    item_id: int
    path: str
    media_type: str
    size: int
    mtime_ns: int
    effective_duration: float
    width: int
    height: int
    active_width: int
    active_height: int
    has_audio: bool
    audio_codec: str
    video_codec: str
    fps: float
    bitrate_kbps: int
    nlink: int
    fast_hash: str

    @property
    def active_area(self) -> int:
        aw = self.active_width or self.width
        ah = self.active_height or self.height
        return max(1, int(aw) * int(ah))


def _sanitize_quarantine_filename(item_id: int, orig_path: Path) -> str:
    ext = orig_path.suffix[:16]
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", orig_path.stem)
    if len(stem) > 130:
        stem = stem[:130]
    return f"{item_id}_{stem}{ext}"


def _safe_move_file(src_path: Path, dst_path: Path, retries: int = 6) -> None:
    """
    Move `src_path -> dst_path` safely on Windows & POSIX:
    - Retries `WinError 32` (`ERROR_SHARING_VIOLATION`) up to `retries * 150 ms`.
    - Same-volume: instant $O(1)$ `os.replace` (0 data bytes written).
    - Cross-volume (`EXDEV` / `WinError 17`): stream-copy to `.part` with full `BLAKE2b-256`
      + `fsync` + re-read verification + atomic `.part -> dst` rename before source removal.
    """
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    last_exc: BaseException | None = None

    for attempt in range(retries):
        try:
            os.replace(src_path, dst_path)
            return
        except PermissionError as exc:
            last_exc = exc
            if getattr(exc, "winerror", None) == 32 and attempt + 1 < retries:
                time.sleep(0.15)
                continue
            raise
        except OSError as exc:
            is_cross_dev = exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17
            if not is_cross_dev:
                raise
            # Verified cross-volume move
            part_path = dst_path.with_name(dst_path.name + f".{uuid.uuid4().hex[:8]}.part")
            import hashlib

            src_stat = src_path.stat()
            hasher = hashlib.blake2b(digest_size=32)
            try:
                with open(src_path, "rb") as f_in, open(part_path, "wb") as f_out:
                    while chunk := f_in.read(1024 * 1024):
                        hasher.update(chunk)
                        f_out.write(chunk)
                    f_out.flush()
                    os.fsync(f_out.fileno())
                shutil.copystat(src_path, part_path)
                src_digest = hasher.hexdigest()
                part_digest = compute_full_blake2b(part_path)
                if (
                    part_path.stat().st_size != src_stat.st_size
                    or part_digest != src_digest
                ):
                    raise QuarantineSafetyError(
                        f"Cross-volume integrity check failed for '{src_path.name}'."
                    )
                os.replace(part_path, dst_path)
            except Exception:
                try:
                    if part_path.exists():
                        part_path.unlink()
                except OSError:
                    pass
                raise

            # Remove original only after verified destination is atomically in place
            removed = False
            for rm_attempt in range(retries):
                try:
                    src_path.unlink()
                    removed = True
                    break
                except PermissionError as rm_exc:
                    last_exc = rm_exc
                    if getattr(rm_exc, "winerror", None) == 32 and rm_attempt + 1 < retries:
                        time.sleep(0.15)
                        continue
                    break
            if not removed:
                # Roll back destination copy so we never create ghost duplicates on failure
                try:
                    dst_path.unlink()
                except OSError:
                    pass
                raise PermissionError(
                    f"Source file '{src_path}' is locked by another process: {last_exc}"
                )
            return

    if last_exc is not None:
        raise last_exc


class QuarantineEngine:
    """Two-phase Write-Ahead Intent quarantine mover with Survivor/Audio/Cut/Resolution insurances."""

    def __init__(
        self,
        source_dir: Path,
        quarantine_dir: Path,
        store: SQLiteStorage,
        source_roots: list[Path] | None = None,
        excluded_paths: list[Path] | None = None,
        project_id: str | None = None,
        custom_quarantine_dir: str = "",
    ) -> None:
        self.source_roots = [Path(r).resolve() for r in (source_roots or [source_dir])]
        self.source_dir = self.source_roots[0]
        self.excluded_paths = [Path(p).resolve() for p in (excluded_paths or [])]
        self.project_id = project_id
        self.custom_quarantine_dir = custom_quarantine_dir
        q = Path(quarantine_dir).resolve()
        for r in self.source_roots:
            validate_quarantine_dir(q, r)
        self.quarantine_dir = q
        self.store = store

    def _batch_dir_for(self, orig_path: Path, batch_id: str) -> Path:
        """Per-volume mode: each file is quarantined on its OWN volume (instant os.replace)."""
        if self.project_id:
            qd = resolve_quarantine_dir_for_file(
                orig_path, self.project_id, self.source_roots, self.custom_quarantine_dir
            )
            for r in self.source_roots:
                validate_quarantine_dir(qd, r)
            return qd / batch_id
        return self.quarantine_dir / batch_id

    def _inside_roots(self, p: Path) -> bool:
        rp = p.resolve()
        return any(rp != r and r in rp.parents for r in self.source_roots)

    def execute_batch(
        self,
        requested_ids: list[int],
        clusters_map: dict[str, list[RichClusterMember]],
        item_to_cluster_key: dict[int, str],
        members_by_id: dict[int, RichClusterMember],
        armed: bool,
        strict_readonly: bool = False,
        force_override_warnings: bool = False,
    ) -> dict:
        if strict_readonly or not armed:
            raise QuarantineSafetyError(
                "Read-Only lock is active. Unlock Quarantine Mode before moving files."
            )

        unique_req = list(dict.fromkeys(int(x) for x in requested_ids))
        if not unique_req:
            raise QuarantineSafetyError("No items selected for quarantine.")

        # Group requested items by cluster and validate every target path
        req_set = set(unique_req)
        affected_clusters: set[str] = set()
        for iid in unique_req:
            if iid not in members_by_id or iid not in item_to_cluster_key:
                raise QuarantineSafetyError(
                    f"Item #{iid} does not belong to an active duplicate cluster."
                )
            member = members_by_id[iid]
            p = assert_path_inside_roots(
                member.path, self.source_roots, excluded_paths=self.excluded_paths
            )
            if not p.is_file():
                raise QuarantineSafetyError(f"File no longer exists on disk: '{p}'")
            affected_clusters.add(item_to_cluster_key[iid])

        # Enforce Cluster-Level Safety Insurances against ACTUAL remaining survivors on disk
        cluster_primary_survivor: dict[str, RichClusterMember] = {}
        for ckey in affected_clusters:
            c_members = clusters_map[ckey]
            remaining = [m for m in c_members if m.item_id not in req_set]
            live_survivors: list[RichClusterMember] = []
            for s in remaining:
                sp = Path(s.path)
                try:
                    if sp.is_file() and sp.stat().st_size > 0:
                        live_survivors.append(s)
                except OSError:
                    continue

            if not live_survivors:
                raise QuarantineSafetyError(
                    f"Last-Copy Survivor Guard: cannot quarantine all copies in cluster '{ckey}'. At least 1 valid survivor must remain."
                )

            survivor_resolved = {Path(s.path).resolve() for s in live_survivors}
            targets_in_cluster = [m for m in c_members if m.item_id in req_set]

            survivor_has_audio = any(s.has_audio for s in live_survivors)
            max_survivor_dur = max(s.effective_duration for s in live_survivors)
            max_survivor_area = max(s.active_area for s in live_survivors)

            for t in targets_in_cluster:
                t_res = Path(t.path).resolve()
                if t_res in survivor_resolved:
                    raise QuarantineSafetyError(
                        f"Alias collision: '{t_res}' resolves to the exact same path as a survivor."
                    )
                if t.has_audio and not survivor_has_audio and not force_override_warnings:
                    raise QuarantineSafetyError(
                        f"Audio-Loss Guard: '{Path(t.path).name}' has an audio track while remaining survivor is silent!"
                    )
                if (
                    t.media_type == "video"
                    and max_survivor_dur > 0
                    and t.effective_duration > max_survivor_dur + 1.0
                    and not force_override_warnings
                ):
                    diff = t.effective_duration - max_survivor_dur
                    raise QuarantineSafetyError(
                        f"Cut-Loss Guard: '{Path(t.path).name}' is longer than remaining survivor by +{diff:.1f}s!"
                    )
                if (
                    t.active_area > max_survivor_area * 1.15
                    and not force_override_warnings
                ):
                    raise QuarantineSafetyError(
                        f"Resolution-Loss Guard: '{Path(t.path).name}' has higher active resolution than remaining survivor!"
                    )

            cluster_primary_survivor[ckey] = live_survivors[0]

        now_dt = datetime.now(UTC)
        batch_id = now_dt.strftime("batch_%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
        created_at = now_dt.isoformat()
        batch_dirs: dict[str, Path] = {}
        primary_batch_dir: Path | None = None

        # Phase 1: Commit Write-Ahead Intent BEFORE touching any media file
        pending_rows: list[tuple[str, int, str, str, str, int, int, str]] = []
        manifest_entries: list[dict] = []
        for iid in unique_req:
            m = members_by_id[iid]
            ckey = item_to_cluster_key[iid]
            orig_p = Path(m.path).resolve()
            q_name = _sanitize_quarantine_filename(iid, orig_p)
            batch_dir = self._batch_dir_for(orig_p, batch_id)
            batch_dirs.setdefault(str(batch_dir), batch_dir)
            if primary_batch_dir is None:
                primary_batch_dir = batch_dir
            q_p = (batch_dir / q_name).resolve()
            surv = cluster_primary_survivor[ckey]
            f_hash = m.fast_hash or compute_fast_blake2b(orig_p, m.size)
            pending_rows.append(
                (
                    ckey,
                    iid,
                    str(orig_p),
                    str(q_p),
                    surv.path,
                    m.size,
                    m.mtime_ns,
                    f_hash,
                )
            )
            manifest_entries.append(
                {
                    "item_id": iid,
                    "cluster_key": ckey,
                    "orig_path": str(orig_p),
                    "quarantine_path": str(q_p),
                    "survivor_path": surv.path,
                    "size": m.size,
                    "mtime_ns": m.mtime_ns,
                    "fast_hash": f_hash,
                }
            )

        self.store.create_pending_quarantine_batch(
            batch_id=batch_id,
            created_at=created_at,
            quarantine_dir=str(primary_batch_dir),
            items=pending_rows,
        )
        for bd in batch_dirs.values():
            bd.mkdir(parents=True, exist_ok=True)
            own = [e for e in manifest_entries if Path(e["quarantine_path"]).parent == bd.resolve()]
            (bd / "manifest.json").write_text(
                json.dumps(
                    {
                        "batch_id": batch_id,
                        "created_at": created_at,
                        "source_dir": str(self.source_dir),
                        "source_roots": [str(r) for r in self.source_roots],
                        "items": own,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

        # Phase 2: Perform file moves
        moved_count = 0
        moved_bytes = 0
        locked_items: list[dict] = []
        failed_items: list[dict] = []

        for row in pending_rows:
            _, iid, orig_s, q_s, _, sz, _, _ = row
            try:
                _safe_move_file(Path(orig_s), Path(q_s))
                self.store.update_quarantine_item_status(batch_id, iid, "moved")
                moved_count += 1
                moved_bytes += int(sz)
            except PermissionError as exc:
                self.store.update_quarantine_item_status(
                    batch_id, iid, "locked", str(exc)
                )
                locked_items.append({"item_id": iid, "path": orig_s, "error": str(exc)})
            except Exception as exc:
                self.store.update_quarantine_item_status(
                    batch_id, iid, "failed", str(exc)
                )
                failed_items.append({"item_id": iid, "path": orig_s, "error": str(exc)})

        final_status = (
            "active"
            if moved_count == len(pending_rows)
            else ("partial" if moved_count > 0 else "failed")
        )
        self.store.update_quarantine_batch_status(
            batch_id, final_status, moved_count, moved_bytes
        )

        return {
            "batch_id": batch_id,
            "status": final_status,
            "moved_count": moved_count,
            "moved_bytes": moved_bytes,
            "locked": locked_items,
            "failed": failed_items,
            "quarantine_batch_dir": str(primary_batch_dir),
            "quarantine_batch_dirs": sorted(batch_dirs),
        }

    def restore_items(self, batch_id: str, item_ids: list[int] | None = None) -> dict:
        """Selectively (or fully when `item_ids is None`) restore moved files to their original paths."""
        return self.undo_batch(batch_id, item_ids)

    def _moved_rows(self, batch_id: str) -> list[dict]:
        if self.store.get_quarantine_batch(batch_id) is None:
            raise QuarantineSafetyError(f"Quarantine batch '{batch_id}' not found.")
        return [
            r
            for r in self.store.get_quarantine_batch_items(batch_id)
            if r["status"] == "moved"
        ]

    def _finish_batch_status(self, batch_id: str, default_done: str) -> str:
        rows = self.store.get_quarantine_batch_items(batch_id)
        if any(r["status"] == "moved" for r in rows):
            status = "partial"
        else:
            status = default_done
        self.store.update_quarantine_batch_status(batch_id, status)
        return status

    def recycle_batch(self, batch_id: str) -> dict:
        """Send every still-quarantined file of the batch to the Windows Recycle Bin (recoverable)."""
        from media_dedup.win_os import send_paths_to_recycle_bin

        rows = self._moved_rows(batch_id)
        recycled = 0
        failed: list[dict] = []
        for r in rows:
            q_p = Path(str(r["quarantine_path"]))
            if not q_p.exists():
                self.store.update_quarantine_item_status(
                    batch_id, int(r["item_id"]), "failed", "Quarantined file missing"
                )
                failed.append({"item_id": int(r["item_id"]), "error": "Quarantined file missing"})
                continue
            res = send_paths_to_recycle_bin([q_p])
            if res["deleted_count"] == 1:
                self.store.update_quarantine_item_status(batch_id, int(r["item_id"]), "recycled")
                recycled += 1
            else:
                err = str(res["failed"][0]["error"]) if res["failed"] else "unknown"
                failed.append({"item_id": int(r["item_id"]), "error": err})
        status = self._finish_batch_status(batch_id, "recycled")
        return {"batch_id": batch_id, "status": status, "recycled_count": recycled, "failed": failed}

    def purge_batch(self, batch_id: str, confirmed: bool) -> dict:
        """PERMANENTLY delete quarantined copies (only inside this batch's quarantine dirs). Needs `confirmed`."""
        if not confirmed:
            raise QuarantineSafetyError("Permanent deletion requires explicit confirmation.")
        rows = self._moved_rows(batch_id)
        purged = 0
        failed: list[dict] = []
        for r in rows:
            q_p = Path(str(r["quarantine_path"])).resolve()
            iid = int(r["item_id"])
            if batch_id not in q_p.parts:
                failed.append({"item_id": iid, "error": "Path is not inside a quarantine batch directory"})
                continue
            try:
                q_p.unlink()
                self.store.update_quarantine_item_status(batch_id, iid, "purged")
                purged += 1
            except FileNotFoundError:
                self.store.update_quarantine_item_status(batch_id, iid, "purged", "already gone")
                purged += 1
            except OSError as exc:
                failed.append({"item_id": iid, "error": str(exc)})
        status = self._finish_batch_status(batch_id, "purged")
        return {"batch_id": batch_id, "status": status, "purged_count": purged, "failed": failed}

    def undo_batch(self, batch_id: str, item_ids: list[int] | None = None) -> dict:
        batch = self.store.get_quarantine_batch(batch_id)
        if batch is None:
            raise QuarantineSafetyError(f"Quarantine batch '{batch_id}' not found.")

        rows = self.store.get_quarantine_batch_items(batch_id)
        wanted = None if item_ids is None else {int(x) for x in item_ids}
        to_restore = [
            r
            for r in rows
            if r["status"] == "moved" and (wanted is None or int(r["item_id"]) in wanted)
        ]
        if not to_restore:
            return {
                "batch_id": batch_id,
                "status": batch["status"],
                "restored_count": 0,
                "conflicts": [],
            }

        restored_count = 0
        conflicts: list[dict] = []

        for r in to_restore:
            iid = int(r["item_id"])
            orig_p = Path(str(r["orig_path"]))
            q_p = Path(str(r["quarantine_path"]))
            exp_size = int(r["size"])
            exp_hash = str(r["fast_hash"])

            # Verify original target still resolves strictly inside source_dir
            resolved_parent = orig_p.parent.resolve()
            if not any(
                resolved_parent == r or r in resolved_parent.parents
                for r in self.source_roots
            ):
                conflicts.append(
                    {
                        "item_id": iid,
                        "orig_path": str(orig_p),
                        "reason": "Original path lies outside active source_dir",
                    }
                )
                continue

            if not q_p.is_file():
                conflicts.append(
                    {
                        "item_id": iid,
                        "orig_path": str(orig_p),
                        "reason": "Quarantined file missing from batch directory",
                    }
                )
                continue

            if orig_p.exists():
                conflicts.append(
                    {
                        "item_id": iid,
                        "orig_path": str(orig_p),
                        "reason": "Destination path already exists (refusing to overwrite)",
                    }
                )
                continue

            actual_size = q_p.stat().st_size
            actual_hash = compute_fast_blake2b(q_p, actual_size)
            if actual_size != exp_size or (exp_hash and actual_hash != exp_hash):
                conflicts.append(
                    {
                        "item_id": iid,
                        "orig_path": str(orig_p),
                        "reason": "Size or BLAKE2b fingerprint mismatch in quarantine",
                    }
                )
                continue

            orig_p.parent.mkdir(parents=True, exist_ok=True)
            _safe_move_file(q_p, orig_p)
            self.store.update_quarantine_item_status(batch_id, iid, "restored")
            restored_count += 1

        remaining_moved = [
            x
            for x in self.store.get_quarantine_batch_items(batch_id)
            if x["status"] == "moved"
        ]
        new_status = "undone" if not remaining_moved else "partial"
        self.store.update_quarantine_batch_status(batch_id, new_status)

        return {
            "batch_id": batch_id,
            "status": new_status,
            "restored_count": restored_count,
            "conflicts": conflicts,
        }
