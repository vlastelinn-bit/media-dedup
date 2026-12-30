from __future__ import annotations

from collections import deque
import dataclasses
from datetime import UTC, datetime
from functools import cmp_to_key
import hashlib
import os
from pathlib import Path
import secrets
import threading
import time
import uuid

from media_dedup.aligner import TemporalAligner
from media_dedup.index.faiss_index import FaissCandidateIndex
from media_dedup.models import MatchResult, MediaItem, MediaStatus
from media_dedup.pipeline import DedupConfig, DedupPipeline, cluster_matches
from media_dedup.probe import extract_thumbnail_jpeg, probe_media_file
from media_dedup.quarantine import (
    QuarantineConflictError,
    QuarantineEngine,
    QuarantineSafetyError,
    RichClusterMember,
)
from media_dedup.safety import (
    assert_path_inside_roots,
    resolve_quarantine_dir_for_file,
    validate_quarantine_dir,
)
from media_dedup.storage import SQLiteStorage, StoredStreamMeta


def _norm_pair_key(path_a: str, path_b: str) -> str:
    na = os.path.normcase(str(Path(path_a).resolve()))
    nb = os.path.normcase(str(Path(path_b).resolve()))
    lo, hi = (na, nb) if na <= nb else (nb, na)
    return f"{lo}||{hi}"


def _compare_canonical_candidates(a: RichClusterMember, b: RichClusterMember) -> int:
    """
    Return >0 if `a` is a better Canonical Survivor than `b`, <0 if `b` is better:
    1. Audio presence (`has_audio=True` beats silent DASH rip)
    2. Non-`.trashed-*` filename beats `.trashed-*`
    3. Duration beats shorter ONLY when `|dur_a - dur_b| > 1.0s` (no 1s bucket cliff!)
    4. Active cropped content resolution (`active_area`, ignoring black letterbox bars!)
    5. File size (higher bitrate)
    6. Deterministic path tie-breaker
    """
    if a.has_audio != b.has_audio:
        return 1 if a.has_audio else -1

    a_clean = not Path(a.path).name.lower().startswith(".trashed")
    b_clean = not Path(b.path).name.lower().startswith(".trashed")
    if a_clean != b_clean:
        return 1 if a_clean else -1

    if abs(a.effective_duration - b.effective_duration) > 1.0:
        return 1 if a.effective_duration > b.effective_duration else -1

    area_a = a.active_area
    area_b = b.active_area
    max_area = max(area_a, area_b, 1)
    if abs(area_a - area_b) / float(max_area) > 0.04:
        return 1 if area_a > area_b else -1

    if a.size != b.size:
        return 1 if a.size > b.size else -1

    # Prefer original clean filename over browser/OS duplicate suffixes like ` (1).mp4` or ` - Copy.mp4`
    import re

    dup_re = re.compile(r"(?:\(\d+\)|[\s_-](?:copy|копия))\.[a-z0-9]+$", re.IGNORECASE)
    a_no_suf = not bool(dup_re.search(Path(a.path).name))
    b_no_suf = not bool(dup_re.search(Path(b.path).name))
    if a_no_suf != b_no_suf:
        return 1 if a_no_suf else -1

    if len(a.path) != len(b.path):
        return 1 if len(a.path) < len(b.path) else -1

    return 1 if a.path < b.path else (-1 if a.path > b.path else 0)


def _compute_bfs_offsets(
    canonical_id: int, member_ids: list[int], matches: list[MatchResult]
) -> dict[int, float]:
    """
    Compute `offset_map[vid]` in canonical's timeline such that `t_canonical = t_vid + offset_map[vid]`.
    Then for any UI pair `(left, right)`, `rel_offset = offset_map[right] - offset_map[left]` (`t_left = t_right + rel_offset`).
    """
    adj: dict[int, list[tuple[int, float]]] = {mid: [] for mid in member_ids}
    for m in matches:
        a, b = m.item_a_id, m.item_b_id
        if a in adj and b in adj:
            # `t_a = t_b + m.offset_sec`
            adj[a].append((b, float(m.offset_sec)))
            adj[b].append((a, -float(m.offset_sec)))

    offsets: dict[int, float] = {canonical_id: 0.0}
    queue: deque[int] = deque([canonical_id])
    while queue:
        u = queue.popleft()
        off_u = offsets[u]
        for v, delta_uv in adj.get(u, ()):
            if v not in offsets:
                offsets[v] = round(off_u + delta_uv, 4)
                queue.append(v)

    for mid in member_ids:
        offsets.setdefault(mid, 0.0)
    return offsets


class WebAppState:
    """Thread-safe controller managing SQLite cache, background scans, clusters, and quarantine."""

    def __init__(
        self,
        source_dir: str | Path,
        db_path: str | Path | None = None,
        quarantine_dir: str | Path | None = None,
        strict_readonly: bool = False,
        stage2_mode: str = "smart",
        *,
        source_roots: list[str | Path] | None = None,
        excluded_paths: list[str | Path] | None = None,
        store: SQLiteStorage | None = None,
        project_id: str | None = None,
        custom_quarantine_dir: str = "",
        dedup_config: DedupConfig | None = None,
        min_duration_sec: float = 0.0,
    ) -> None:
        roots = [Path(r).resolve() for r in (source_roots or [source_dir])]
        for r in roots:
            if not r.is_dir():
                raise NotADirectoryError(f"Source directory not found: '{r}'")
        self.source_roots = roots
        self.source_dir = roots[0]
        self.excluded_paths = [Path(p).resolve() for p in (excluded_paths or [])]
        self.project_id = project_id
        self.custom_quarantine_dir = custom_quarantine_dir
        self.dedup_config = dedup_config
        self.min_duration_sec = float(min_duration_sec)
        self.max_hamming = dedup_config.max_hamming if dedup_config else 12
        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self.scan_cancelled = False
        self.scan_paused = False
        self.scan_quiet_mode = False
        self._scan_requested_workers = dedup_config.workers if (dedup_config and dedup_config.workers > 0) else 8

        if quarantine_dir is None:
            if project_id:
                q_default = resolve_quarantine_dir_for_file(
                    self.source_dir, project_id, roots, custom_quarantine_dir
                )
            elif self.source_dir.parent == self.source_dir:
                q_default = self.source_dir / "_media_dedup_quarantine"
            else:
                q_default = (
                    self.source_dir.parent
                    / f"_{self.source_dir.name}_dedup_quarantine"
                )
        else:
            q_default = Path(quarantine_dir)
        for r in roots:
            validate_quarantine_dir(q_default, r)
        self.quarantine_dir = Path(q_default).resolve()

        if store is not None:
            self.db_path = store.db_path
        elif db_path is not None:
            self.db_path = Path(db_path).resolve()
        else:
            raise ValueError("WebAppState needs either db_path or an open store")
        self.strict_readonly = bool(strict_readonly)
        self.stage2_mode = stage2_mode
        self.armed = False

        self.csrf_token = secrets.token_urlsafe(32)
        self.session_id = secrets.token_urlsafe(32)

        self._lock = threading.RLock()
        if store is not None:
            self.store = store
        else:
            self.store = SQLiteStorage(
                self.db_path,
                protected_sources=[]
                if self.source_dir.parent == self.source_dir
                else roots,
            )
        self.store.reconcile_pending_quarantine_items()

        # Scan job tracking & human-friendly live telemetry
        self.scan_in_progress = False
        self.scan_phase = "idle"
        self.scan_subphase = ""
        self.scan_done = 0
        self.scan_total = 0
        self.scan_error = ""
        self.scan_current_file = ""
        self.scan_overall_percent = 0.0
        self._scan_started_mono = 0.0
        self._scan_paused_accum_sec = 0.0
        self._scan_pause_started_mono: float | None = None
        self._phase_started_mono = 0.0
        self._phase_paused_accum_sec = 0.0
        self.scan_live_stats: dict[str, int] = {
            "discovered_files": 0,
            "cached_hits": 0,
            "newly_hashed": 0,
            "ok_count": 0,
            "corrupt_count": 0,
            "prelim_clusters": 0,
        }
        self.last_timings: dict[str, float] = {}

        # Cached match graph in memory for instant (<5 ms) re-clustering on UI actions
        self._items_by_id: dict[int, MediaItem] = {}
        self._all_verified_matches: list[MatchResult] = []
        self._snapshot: dict | None = None
        self._snapshot_version = 0
        self._clusters_rich_map: dict[str, list[RichClusterMember]] = {}
        self._item_to_cluster_key: dict[int, str] = {}
        self._rich_members_by_id: dict[int, RichClusterMember] = {}

        # Attempt warm load from existing SQLite DB immediately (0 re-decoding!)
        self.reload_matches_from_cache()

    def close(self) -> None:
        with self._lock:
            self.store.checkpoint_and_close()

    def _assert_inside(self, p: str | Path) -> Path:
        return assert_path_inside_roots(p, self.source_roots, self.excluded_paths)

    def rebuild_view(self) -> None:
        with self._lock:
            self._rebuild_clusters_view_locked()

    def stop_scan(self) -> dict:
        """Request cooperative cancellation; wake if paused; already-hashed items stay in SQLite."""
        self._cancel_event.set()
        self._pause_event.set()
        with self._lock:
            if self._scan_pause_started_mono is not None:
                now = time.monotonic()
                delta = max(0.0, now - self._scan_pause_started_mono)
                self._scan_paused_accum_sec += delta
                self._phase_paused_accum_sec += delta
                self._scan_pause_started_mono = None
            self.scan_paused = False
        return self.get_scan_status()

    def set_scan_paused(self, paused: bool) -> dict:
        """Cooperatively pause or resume the active scan without losing a single frame."""
        with self._lock:
            if not self.scan_in_progress:
                return self.get_scan_status()
            want = bool(paused)
            now = time.monotonic()
            if want and not self.scan_paused:
                self.scan_paused = True
                self._scan_pause_started_mono = now
                self._pause_event.clear()
            elif not want and self.scan_paused:
                if self._scan_pause_started_mono is not None:
                    delta = max(0.0, now - self._scan_pause_started_mono)
                    self._scan_paused_accum_sec += delta
                    self._phase_paused_accum_sec += delta
                    self._scan_pause_started_mono = None
                self.scan_paused = False
                self._pause_event.set()
        return self.get_scan_status()

    def set_scan_quiet_mode(self, quiet: bool) -> dict:
        """Switch live scan between Quiet Mode (2 threads) and Full Speed on the fly."""
        with self._lock:
            self.scan_quiet_mode = bool(quiet)
        return self.get_scan_status()

    def reset_cache_and_rescan(self, workers: int = 8) -> dict:
        """Clear cached hashes/scores for this project and immediately start a fresh 0% scan."""
        with self._lock:
            if self.scan_in_progress:
                raise QuarantineConflictError(
                    "Сначала дождитесь окончания или остановите текущее сканирование."
                )
            rem_q = self.store.count_active_quarantined()
            if rem_q > 0:
                raise QuarantineConflictError(
                    f"В карантине проекта сейчас лежит {rem_q} файл(ов). Верните их или очистите карантин перед полным сбросом кэша."
                )
            self.store.clear_scan_cache()
            self._items_by_id = {}
            self._all_verified_matches = []
            self._rebuild_clusters_view_locked()
        return self.start_scan_async(workers=workers)

    def set_armed(self, armed: bool) -> bool:
        with self._lock:
            if self.strict_readonly and armed:
                raise QuarantineSafetyError(
                    "Server was started with --strict-readonly; arming is disabled."
                )
            self.armed = bool(armed)
            if self._snapshot is not None:
                self._snapshot["armed"] = self.armed
            return self.armed

    def get_item_for_media_serving(self, item_id: int) -> MediaItem:
        with self._lock:
            it = self._items_by_id.get(int(item_id))
            if it is None:
                raise KeyError(f"Unknown item_id {item_id}")
            self._assert_inside(it.path)
            return it

    def get_thumbnail_bytes(
        self, item_id: int, t_ms: int = 1000, max_side: int = 360
    ) -> bytes:
        it = self.get_item_for_media_serving(item_id)
        return extract_thumbnail_jpeg(
            it.path, media_type=it.media_type, t_ms=t_ms, max_side=max_side
        )

    def reload_matches_from_cache(self) -> None:
        """Load active items strictly inside `source_dir` from SQLite and compute Stage 1 + cached Stage 2."""
        with self._lock:
            t0 = time.perf_counter()
            all_map = self.store.load_all_map()
            stage2_map = self.store.load_all_stage2_map()

            active_items: list[MediaItem] = []
            for p_str, it in all_map.items():
                if it.item_id is None:
                    continue
                p = Path(p_str)
                try:
                    self._assert_inside(p)
                except Exception:
                    continue
                if (
                    self.quarantine_dir == p
                    or self.quarantine_dir in p.parents
                    or any(
                        part.lower() in ("_mediadedup_quarantine", "_media_dedup_quarantine")
                        for part in p.parts
                    )
                ):
                    continue
                active_items.append(it)

            self._items_by_id = {int(it.item_id): it for it in active_items}  # type: ignore[arg-type]
            ok_items = [
                it
                for it in active_items
                if it.status == MediaStatus.OK and it.num_frames > 0
            ]
            if len(ok_items) < 2:
                self._all_verified_matches = []
                self._rebuild_clusters_view_locked()
                return

            idx = FaissCandidateIndex(max_hamming=self.max_hamming, min_shared_frames=3)
            cands = idx.query_candidates(ok_items)
            aligner = TemporalAligner(max_hamming=self.max_hamming, target_fps=2.0)

            verified: list[MatchResult] = []
            for id_a, id_b, _ in cands:
                it_a = self._items_by_id[id_a]
                it_b = self._items_by_id[id_b]
                m = aligner.align(it_a, it_b)
                if m is None:
                    continue

                if self.stage2_mode == "off":
                    verified.append(m)
                    continue

                needs_s2 = (
                    self.stage2_mode == "all"
                    or m.is_subclip
                    or m.stage1_score < 0.94
                    or m.mean_hamming > 4.0
                    or m.matched_frames < 6
                )
                if not needs_s2:
                    verified.append(m)
                    continue

                pa, ma, pb, mb, off = (
                    it_a.path,
                    it_a.mtime_ns,
                    it_b.path,
                    it_b.mtime_ns,
                    m.offset_sec,
                )
                if pa > pb:
                    pa, pb = pb, pa
                    ma, mb = mb, ma
                    off = -off
                key = (pa, ma, pb, mb, int(round(off * 1000.0)))
                cos = stage2_map.get(key)
                if cos is not None:
                    m.stage2_cosine = round(cos, 4)
                    if cos < 0.72:
                        continue
                    m.final_confidence = round(0.55 * m.stage1_score + 0.45 * cos, 4)
                    if m.final_confidence >= 0.65:
                        verified.append(m)
                else:
                    # If Stage 2 wasn't cached yet for this pair, keep provisional Stage 1 score if strong
                    if m.stage1_score >= 0.78:
                        verified.append(m)

            self._all_verified_matches = verified
            self.last_timings["warm_reload_sec"] = round(time.perf_counter() - t0, 3)
            self._rebuild_clusters_view_locked()

    def _ensure_stream_meta_locked(
        self,
        item_ids: set[int],
        progress_cb=None,
        skip_disk_probe: bool = False,
    ) -> dict[str, StoredStreamMeta]:
        from concurrent.futures import ThreadPoolExecutor

        meta_map = self.store.load_stream_meta_map()
        if skip_disk_probe:
            return meta_map
        missing_paths: list[Path] = []
        for iid in item_ids:
            it = self._items_by_id.get(iid)
            if it is None:
                continue
            cached = meta_map.get(it.path)
            if (
                cached is not None
                and cached.size == it.size
                and cached.mtime_ns == it.mtime_ns
            ):
                continue
            p = Path(it.path)
            if p.is_file():
                missing_paths.append(p)

        if missing_paths:
            total_m = len(missing_paths)
            probed_list: list[StoredStreamMeta] = []
            if total_m <= 4:
                for idx_p, p in enumerate(missing_paths, 1):
                    if progress_cb is not None:
                        progress_cb(idx_p, total_m, p.name)
                    probed_list.append(probe_media_file(p))
            else:
                with ThreadPoolExecutor(max_workers=6) as pool:
                    for idx_p, (p, probed) in enumerate(
                        zip(missing_paths, pool.map(probe_media_file, missing_paths)), 1
                    ):
                        if progress_cb is not None:
                            progress_cb(idx_p, total_m, p.name)
                        probed_list.append(probed)
            for probed in probed_list:
                meta_map[probed.path] = probed
            self.store.upsert_stream_meta(probed_list)
        return meta_map

    def _make_rich_member(
        self, it: MediaItem, meta_map: dict[str, StoredStreamMeta]
    ) -> RichClusterMember:
        eff_dur = float(it.duration_sec)
        if eff_dur <= 0.0 and len(it.timestamps) > 0:
            eff_dur = float(it.timestamps[-1]) + 0.5
        sm = meta_map.get(it.path)
        return RichClusterMember(
            item_id=int(it.item_id),  # type: ignore[arg-type]
            path=it.path,
            media_type=str(it.media_type),
            size=it.size,
            mtime_ns=it.mtime_ns,
            effective_duration=round(eff_dur, 2),
            width=it.width,
            height=it.height,
            active_width=sm.active_width if sm else it.width,
            active_height=sm.active_height if sm else it.height,
            has_audio=sm.has_audio if sm else False,
            audio_codec=sm.audio_codec if sm else "",
            video_codec=sm.video_codec if sm else "",
            fps=sm.fps if sm else 0.0,
            bitrate_kbps=sm.bitrate_kbps if sm else 0,
            nlink=sm.nlink if sm else 1,
            fast_hash=sm.fast_hash if sm else "",
        )

    def _rebuild_clusters_view_locked(
        self,
        *,
        probe_progress_cb=None,
        skip_disk_probe: bool = False,
        is_preliminary: bool = False,
    ) -> None:
        quarantined_paths = self.store.load_active_quarantined_paths()
        ignored_keys = self.store.load_ignored_pair_keys()
        overrides = self.store.load_canonical_overrides()

        live_items_by_id: dict[int, MediaItem] = {}
        for iid, it in self._items_by_id.items():
            if it.path in quarantined_paths:
                continue
            if not is_preliminary and not Path(it.path).is_file():
                continue
            live_items_by_id[iid] = it

        filtered_matches: list[MatchResult] = []
        for m in self._all_verified_matches:
            if m.item_a_id not in live_items_by_id or m.item_b_id not in live_items_by_id:
                continue
            pkey = _norm_pair_key(m.path_a, m.path_b)
            if pkey in ignored_keys:
                continue
            filtered_matches.append(m)

        raw_clusters = cluster_matches(live_items_by_id, filtered_matches)
        subclip_matches = [m for m in filtered_matches if m.is_subclip]

        # Probe audio/stream metadata lazily ONLY for items participating in clusters or subclips
        involved_ids: set[int] = set()
        for c in raw_clusters:
            involved_ids.update(c.member_ids)
        for sm in subclip_matches:
            involved_ids.add(sm.item_a_id)
            involved_ids.update((sm.item_a_id, sm.item_b_id))

        meta_map = self._ensure_stream_meta_locked(
            involved_ids,
            progress_cb=probe_progress_cb,
            skip_disk_probe=skip_disk_probe,
        )

        clusters_out: list[dict] = []
        self._clusters_rich_map.clear()
        self._item_to_cluster_key.clear()
        self._rich_members_by_id.clear()

        auto_safe_count = 0
        needs_review_count = 0
        reclaimable_auto_bytes = 0
        reclaimable_total_bytes = 0

        for c in raw_clusters:
            rich_members = [
                self._make_rich_member(live_items_by_id[mid], meta_map)
                for mid in c.member_ids
            ]
            # Stable cluster_key derived from sorted member normalized paths
            sig_str = "|".join(
                sorted(os.path.normcase(m.path) for m in rich_members)
            )
            cluster_key = "cl_" + hashlib.blake2b(
                sig_str.encode("utf-8"), digest_size=6
            ).hexdigest()

            rich_members.sort(
                key=cmp_to_key(_compare_canonical_candidates), reverse=True
            )

            override_path = overrides.get(cluster_key)
            if override_path:
                for idx_m, rm in enumerate(rich_members):
                    if os.path.normcase(rm.path) == os.path.normcase(override_path):
                        chosen = rich_members.pop(idx_m)
                        rich_members.insert(0, chosen)
                        break

            canonical = rich_members[0]
            offsets_map = _compute_bfs_offsets(
                canonical.item_id,
                [m.item_id for m in rich_members],
                c.matches,
            )

            # Build direct-edge confidence map to canonical
            direct_conf_to_canon: dict[int, float] = {}
            for m in c.matches:
                if m.item_a_id == canonical.item_id:
                    direct_conf_to_canon[m.item_b_id] = max(
                        direct_conf_to_canon.get(m.item_b_id, 0.0), m.final_confidence
                    )
                elif m.item_b_id == canonical.item_id:
                    direct_conf_to_canon[m.item_a_id] = max(
                        direct_conf_to_canon.get(m.item_a_id, 0.0), m.final_confidence
                    )

            cluster_warnings: list[str] = []
            all_direct_high = True
            same_type = len({m.media_type for m in rich_members}) == 1
            canon_ar = (
                (canonical.active_width / float(max(1, canonical.active_height)))
                if canonical.active_height
                else 1.0
            )
            canon_is_trashed = Path(canonical.path).name.lower().startswith(".trashed")
            if canon_is_trashed:
                cluster_warnings.append("canonical_is_trashed")

            members_payload: list[dict] = []
            cluster_reclaim_bytes = 0

            for idx_m, rm in enumerate(rich_members):
                self._rich_members_by_id[rm.item_id] = rm
                self._item_to_cluster_key[rm.item_id] = cluster_key
                item_warnings: list[str] = []
                is_canon = idx_m == 0

                if not is_canon:
                    d_conf = direct_conf_to_canon.get(rm.item_id, 0.0)
                    if d_conf < 0.92:
                        all_direct_high = False
                    if rm.has_audio and not canonical.has_audio:
                        item_warnings.append("audio_loss")
                    if (
                        rm.media_type == "video"
                        and (
                            canonical.effective_duration <= 0
                            or rm.effective_duration > canonical.effective_duration + 0.75
                        )
                    ):
                        item_warnings.append("longer_duration")
                    elif (
                        rm.media_type == "video"
                        and abs(rm.effective_duration - canonical.effective_duration) > 0.75
                    ):
                        item_warnings.append("duration_trimmed")
                    if rm.active_area > canonical.active_area * 1.08:
                        item_warnings.append("higher_resolution")
                    rm_ar = (
                        (rm.active_width / float(max(1, rm.active_height)))
                        if rm.active_height
                        else 1.0
                    )
                    if abs(rm_ar - canon_ar) / max(canon_ar, 0.1) > 0.08:
                        item_warnings.append("aspect_mismatch")

                    is_hardlink = False
                    if rm.nlink > 1 and canonical.nlink > 1:
                        try:
                            is_hardlink = os.path.samefile(rm.path, canonical.path)
                        except OSError:
                            is_hardlink = False
                    if is_hardlink:
                        item_warnings.append("hardlink_zero_space")
                    else:
                        cluster_reclaim_bytes += rm.size

                    cluster_warnings.extend(item_warnings)

                members_payload.append(
                    {
                        "item_id": rm.item_id,
                        "path": rm.path,
                        "name": Path(rm.path).name,
                        "is_canonical": is_canon,
                        "is_trashed": Path(rm.path).name.lower().startswith(".trashed"),
                        "media_type": rm.media_type,
                        "size": rm.size,
                        "duration_sec": rm.effective_duration,
                        "width": rm.width,
                        "height": rm.height,
                        "active_width": rm.active_width,
                        "active_height": rm.active_height,
                        "has_audio": rm.has_audio,
                        "audio_codec": rm.audio_codec,
                        "video_codec": rm.video_codec,
                        "fps": rm.fps,
                        "bitrate_kbps": rm.bitrate_kbps,
                        "nlink": rm.nlink,
                        "offset_from_canonical_sec": offsets_map[rm.item_id],
                        "direct_confidence": round(
                            1.0
                            if is_canon
                            else direct_conf_to_canon.get(rm.item_id, 0.0),
                            4,
                        ),
                        "warnings": item_warnings,
                    }
                )

            is_auto_safe = (
                same_type
                and all_direct_high
                and not cluster_warnings
                and (
                    canonical.media_type == "image"
                    or canonical.effective_duration > 0
                )
            )
            bucket = "auto_safe" if is_auto_safe else "needs_review"
            if is_auto_safe:
                auto_safe_count += 1
                reclaimable_auto_bytes += cluster_reclaim_bytes
            else:
                needs_review_count += 1
            reclaimable_total_bytes += cluster_reclaim_bytes

            min_conf = min((m.final_confidence for m in c.matches), default=1.0)
            max_conf = max((m.final_confidence for m in c.matches), default=1.0)

            self._clusters_rich_map[cluster_key] = rich_members
            clusters_out.append(
                {
                    "cluster_id": c.cluster_id,
                    "cluster_key": cluster_key,
                    "triage_bucket": bucket,
                    "canonical_id": canonical.item_id,
                    "canonical_path": canonical.path,
                    "min_confidence": round(min_conf, 4),
                    "max_confidence": round(max_conf, 4),
                    "reclaimable_bytes": cluster_reclaim_bytes,
                    "warnings": sorted(set(cluster_warnings)),
                    "members": members_payload,
                    "edges": [
                        {
                            "item_a_id": m.item_a_id,
                            "item_b_id": m.item_b_id,
                            "offset_sec": m.offset_sec,
                            "stage1_score": m.stage1_score,
                            "stage2_cosine": m.stage2_cosine,
                            "final_confidence": m.final_confidence,
                            "matched_frames": m.matched_frames,
                            "mean_hamming": m.mean_hamming,
                        }
                        for m in c.matches
                    ],
                }
            )

        # Orient Subclips strictly as `(long_item, short_item)` with positive `position_in_long_sec`
        subclips_out: list[dict] = []
        for idx_s, sm in enumerate(subclip_matches, start=1):
            rm_a = self._make_rich_member(live_items_by_id[sm.item_a_id], meta_map)
            rm_b = self._make_rich_member(live_items_by_id[sm.item_b_id], meta_map)
            if rm_a.effective_duration >= rm_b.effective_duration:
                long_m, short_m = rm_a, rm_b
                # `t_a = t_b + offset_sec` -> `t_long = 0 + offset_sec`
                pos_sec = sm.offset_sec
            else:
                long_m, short_m = rm_b, rm_a
                # `t_short = t_long + offset_sec` -> `t_long = -offset_sec`
                pos_sec = -sm.offset_sec
            pos_clamped = max(0.0, min(long_m.effective_duration, round(pos_sec, 2)))

            subclips_out.append(
                {
                    "subclip_id": idx_s,
                    "long_item": {
                        "item_id": long_m.item_id,
                        "path": long_m.path,
                        "name": Path(long_m.path).name,
                        "duration_sec": long_m.effective_duration,
                        "width": long_m.width,
                        "height": long_m.height,
                        "size": long_m.size,
                        "has_audio": long_m.has_audio,
                    },
                    "short_item": {
                        "item_id": short_m.item_id,
                        "path": short_m.path,
                        "name": Path(short_m.path).name,
                        "duration_sec": short_m.effective_duration,
                        "width": short_m.width,
                        "height": short_m.height,
                        "size": short_m.size,
                        "has_audio": short_m.has_audio,
                    },
                    "position_in_long_sec": pos_clamped,
                    "final_confidence": sm.final_confidence,
                    "stage1_score": sm.stage1_score,
                    "stage2_cosine": sm.stage2_cosine,
                }
            )

        self._snapshot_version += 1
        self._snapshot = {
            "snapshot_version": self._snapshot_version,
            "csrf_token": self.csrf_token,
            "source_dir": str(self.source_dir),
            "source_roots": [str(r) for r in self.source_roots],
            "project_id": self.project_id,
            "db_path": str(self.db_path),
            "quarantine_dir": str(self.quarantine_dir),
            "armed": self.armed,
            "strict_readonly": self.strict_readonly,
            "scan_status": self.get_scan_status(),
            "stats": {
                "total_indexed": len(self._items_by_id),
                "live_files": len(live_items_by_id),
                "clusters_total": len(clusters_out),
                "auto_safe_clusters": auto_safe_count,
                "needs_review_clusters": needs_review_count,
                "subclips_total": len(subclips_out),
                "reclaimable_auto_bytes": reclaimable_auto_bytes,
                "reclaimable_total_bytes": reclaimable_total_bytes,
                "quarantine_batches_count": len(self.store.list_quarantine_batches()),
                "ignored_pairs_count": len(self.store.list_ignored_pairs()),
            },
            "clusters": clusters_out,
            "subclips": subclips_out,
            "quarantine_batches": self.store.list_quarantine_batches(),
            "ignored_pairs": self.store.list_ignored_pairs(),
            "is_preliminary_scan": bool(is_preliminary),
        }

    def get_snapshot(self) -> dict:
        with self._lock:
            if self._snapshot is None:
                self._rebuild_clusters_view_locked()
            assert self._snapshot is not None
            self._snapshot["scan_status"] = self.get_scan_status()
            return self._snapshot

    def _phase_label_ru(self) -> str:
        ph = self.scan_phase
        sub = self.scan_subphase
        if ph == "discovering":
            return "Шаг 1 из 4: Поиск видео и медиафайлов в папках..."
        if ph == "extracting":
            return "Шаг 2 из 4: Чтение и хэширование кадров"
        if ph == "matching":
            if sub == "faiss":
                return "Шаг 3 из 4: Мгновенный поиск кандидатов (FAISS)"
            if sub == "align":
                return "Шаг 3 из 4: Синхронизация таймлайнов видео"
            if sub == "onnx":
                return "Шаг 3 из 4: Нейросетевая проверка спорных пар (ONNX)"
            return "Шаг 3 из 4: Поиск совпадений и сверка пар"
        if ph == "probing":
            return "Шаг 4 из 4: Проверка звука, кодеков и выбор Эталонов"
        if ph == "clustering":
            return "Шаг 4 из 4: Финальная сборка кластеров"
        if ph == "error":
            return f"Ошибка сканирования: {self.scan_error}"
        return "Готово"

    def get_scan_status(self) -> dict:
        now = time.monotonic()
        pause_extra = (
            max(0.0, now - self._scan_pause_started_mono)
            if (self.scan_paused and self._scan_pause_started_mono is not None)
            else 0.0
        )
        elapsed = 0.0
        if self.scan_in_progress and self._scan_started_mono > 0.0:
            elapsed = max(0.0, now - self._scan_started_mono - self._scan_paused_accum_sec - pause_extra)

        phase_elapsed = 0.0
        if self.scan_in_progress and self._phase_started_mono > 0.0:
            phase_elapsed = max(
                0.0, now - self._phase_started_mono - self._phase_paused_accum_sec - pause_extra
            )

        speed = 0.0
        eta_sec: float | None = None
        done = self.scan_done
        total = self.scan_total
        if self.scan_in_progress and total > 0 and done > 0 and phase_elapsed >= 0.35:
            speed = round(done / phase_elapsed, 2)
            rem = max(0, total - done)
            if speed > 0.01:
                tail_buf = 3.0 if self.scan_phase == "extracting" else 0.5
                eta_sec = round(rem / speed + (tail_buf if rem > 0 else 0.0), 1)

        eff_workers = (
            min(2, max(1, self._scan_requested_workers))
            if self.scan_quiet_mode
            else max(1, self._scan_requested_workers)
        )
        return {
            "in_progress": self.scan_in_progress,
            "paused": self.scan_paused,
            "quiet_mode": self.scan_quiet_mode,
            "active_workers": eff_workers,
            "requested_workers": self._scan_requested_workers,
            "phase": self.scan_phase,
            "subphase": self.scan_subphase,
            "phase_label": self._phase_label_ru(),
            "done": done,
            "total": total,
            "overall_percent": round(self.scan_overall_percent, 1),
            "current_file": self.scan_current_file,
            "elapsed_sec": round(elapsed, 1),
            "eta_sec": eta_sec,
            "speed_per_sec": speed,
            "live_stats": dict(self.scan_live_stats),
            "snapshot_version": self._snapshot_version,
            "error": self.scan_error,
            "timings": self.last_timings,
            "cancelled": self.scan_cancelled,
        }

    def _reset_scan_telemetry_locked(self, workers: int) -> None:
        now = time.monotonic()
        self.scan_in_progress = True
        self.scan_paused = False
        self._scan_requested_workers = max(1, int(workers))
        self.scan_phase = "discovering"
        self.scan_subphase = ""
        self.scan_done = 0
        self.scan_total = 0
        self.scan_overall_percent = 1.0
        self.scan_current_file = ""
        self.scan_error = ""
        self.scan_cancelled = False
        self._scan_started_mono = now
        self._scan_paused_accum_sec = 0.0
        self._scan_pause_started_mono = None
        self._phase_started_mono = now
        self._phase_paused_accum_sec = 0.0
        self.scan_live_stats = {
            "discovered_files": 0,
            "cached_hits": 0,
            "newly_hashed": 0,
            "ok_count": 0,
            "corrupt_count": 0,
            "prelim_clusters": 0,
        }
        self._cancel_event.clear()
        self._pause_event.set()

    def _publish_preliminary_clusters(self, items_snapshot: list[MediaItem]) -> None:
        """Build fast non-blocking Stage-1 clusters during a long scan so the screen is alive!"""
        active_items: list[MediaItem] = []
        for it in items_snapshot:
            if it.item_id is None:
                continue
            if self.min_duration_sec > 0 and str(it.media_type) == "video" and it.duration_sec < self.min_duration_sec:
                continue
            p = Path(it.path)
            try:
                self._assert_inside(p)
            except Exception:
                continue
            if (
                self.quarantine_dir == p
                or self.quarantine_dir in p.parents
                or any(
                    part.lower() in ("_mediadedup_quarantine", "_media_dedup_quarantine")
                    for part in p.parts
                )
            ):
                continue
            active_items.append(it)

        ok_items = [
            it for it in active_items if it.status == MediaStatus.OK and it.num_frames > 0
        ]
        prelim_matches: list[MatchResult] = []
        if len(ok_items) >= 2:
            items_map = {int(it.item_id): it for it in ok_items}  # type: ignore[arg-type]
            idx = FaissCandidateIndex(max_hamming=self.max_hamming, min_shared_frames=3)
            cands = idx.query_candidates(ok_items)
            aligner = TemporalAligner(max_hamming=self.max_hamming, target_fps=2.0)
            for id_a, id_b, _ in cands:
                m = aligner.align(items_map[id_a], items_map[id_b])
                if m is not None and m.stage1_score >= 0.78:
                    prelim_matches.append(m)

        with self._lock:
            if not self.scan_in_progress:
                return
            self._items_by_id = {int(it.item_id): it for it in active_items}  # type: ignore[arg-type]
            self._all_verified_matches = prelim_matches
            self._rebuild_clusters_view_locked(skip_disk_probe=True, is_preliminary=True)
            if self._snapshot is not None:
                self.scan_live_stats["prelim_clusters"] = int(
                    self._snapshot["stats"]["clusters_total"]
                )

    def _run_scan_body(self, workers: int = 8, limit: int | None = None) -> dict:
        try:
            if self.dedup_config is not None:
                cfg = dataclasses.replace(self.dedup_config, executor="thread")
                if workers != 8:
                    cfg.workers = workers
            else:
                cfg = DedupConfig(
                    workers=workers,
                    executor="thread",
                    use_stage2=(self.stage2_mode != "off"),
                    stage2_mode=self.stage2_mode,
                )
            self._scan_requested_workers = max(1, int(cfg.workers))
            pipe = DedupPipeline(cfg)

            live_accum: list[MediaItem] = []
            last_preview_mono = time.monotonic()
            last_preview_count = 0

            def _limiter() -> int:
                return 2 if self.scan_quiet_mode else max(1, self._scan_requested_workers)

            def _on_event(ev: dict) -> None:
                nonlocal last_preview_mono, last_preview_count
                ph = ev.get("phase", self.scan_phase)
                sub = ev.get("subphase", "")
                if ph != self.scan_phase or sub != self.scan_subphase:
                    self._phase_started_mono = time.monotonic()
                    self._phase_paused_accum_sec = 0.0
                self.scan_phase = ph
                self.scan_subphase = sub
                if "done" in ev:
                    self.scan_done = int(ev["done"])
                if "total" in ev:
                    self.scan_total = int(ev["total"])
                if ev.get("current_file"):
                    self.scan_current_file = str(ev["current_file"])
                if "discovered_files" in ev:
                    self.scan_live_stats["discovered_files"] = int(ev["discovered_files"])
                if "cached_hits" in ev:
                    self.scan_live_stats["cached_hits"] = int(ev["cached_hits"])
                if "ok_count" in ev:
                    self.scan_live_stats["ok_count"] = int(ev["ok_count"])
                if "corrupt_count" in ev:
                    self.scan_live_stats["corrupt_count"] = int(ev["corrupt_count"])

                # Smooth overall 0..100% calculation across all 4 phases (never freezes at 99%!)
                d, t = self.scan_done, self.scan_total
                if ph == "discovering":
                    self.scan_overall_percent = 2.0
                elif ph == "extracting":
                    self.scan_live_stats["newly_hashed"] = d
                    self.scan_overall_percent = 2.0 + (80.0 * (d / t) if t > 0 else 80.0)
                elif ph == "matching":
                    if sub == "faiss":
                        self.scan_overall_percent = 83.0
                    elif sub == "align":
                        self.scan_overall_percent = 84.0 + (4.0 * (d / t) if t > 0 else 4.0)
                    else:
                        self.scan_overall_percent = 88.0 + (6.0 * (d / t) if t > 0 else 6.0)

                ready_init = ev.get("ready_snapshot")
                if ready_init:
                    live_accum.extend(ready_init)
                flushed = ev.get("flushed_items")
                if flushed:
                    live_accum.extend(flushed)

                now_m = time.monotonic()
                if (
                    ph == "extracting"
                    and len(live_accum) >= 4
                    and (now_m - last_preview_mono >= 5.5 or (last_preview_count == 0 and len(live_accum) >= 16))
                    and len(live_accum) > last_preview_count
                ):
                    last_preview_mono = now_m
                    last_preview_count = len(live_accum)
                    try:
                        self._publish_preliminary_clusters(list(live_accum))
                    except Exception:
                        pass

            res = pipe.run_multi(
                self.source_roots,
                self.db_path,
                excluded_paths=self.excluded_paths + [self.quarantine_dir],
                min_duration_sec=self.min_duration_sec,
                cancel_event=self._cancel_event,
                pause_event=self._pause_event,
                concurrency_limiter=_limiter,
                event_cb=_on_event,
                limit=limit,
                store=self.store,
            )

            with self._lock:
                self.last_timings = res.timings_sec
                self.scan_cancelled = bool(res.cancelled)
                self.scan_phase = "probing"
                self.scan_subphase = ""
                self.scan_done = 0
                self.scan_total = 0
                self.scan_overall_percent = 94.5
                self._phase_started_mono = time.monotonic()
                self._phase_paused_accum_sec = 0.0

                if res.cancelled:
                    # Stopped early: build verified clusters from everything hashed in SQLite so far
                    self.reload_matches_from_cache()
                else:
                    # Avoid running FAISS + Aligner a SECOND time! Reuse `res.items` & `res.matches` directly.
                    active_items: list[MediaItem] = []
                    for it in res.items:
                        if it.item_id is None:
                            continue
                        p = Path(it.path)
                        try:
                            self._assert_inside(p)
                        except Exception:
                            continue
                        if (
                            self.quarantine_dir == p
                            or self.quarantine_dir in p.parents
                            or any(
                                part.lower() in ("_mediadedup_quarantine", "_media_dedup_quarantine")
                                for part in p.parts
                            )
                        ):
                            continue
                        active_items.append(it)
                    self._items_by_id = {int(it.item_id): it for it in active_items}  # type: ignore[arg-type]
                    self._all_verified_matches = [
                        m
                        for m in res.matches
                        if m.item_a_id in self._items_by_id and m.item_b_id in self._items_by_id
                    ]

                    def _probe_prog(p_done: int, p_tot: int, fname: str) -> None:
                        self.scan_phase = "probing"
                        self.scan_done = p_done
                        self.scan_total = p_tot
                        self.scan_current_file = fname
                        self.scan_overall_percent = 94.5 + 5.0 * (p_done / max(1, p_tot))

                    self._rebuild_clusters_view_locked(probe_progress_cb=_probe_prog)

                if self._snapshot is not None:
                    self.scan_live_stats["prelim_clusters"] = int(
                        self._snapshot["stats"]["clusters_total"]
                    )
                self.scan_overall_percent = 100.0
                self.scan_current_file = ""
                self.scan_phase = "idle"
                self.scan_subphase = ""
                self.scan_in_progress = False
                self.scan_paused = False
                return self.get_snapshot()
        except Exception as exc:
            with self._lock:
                self.scan_error = str(exc)
                self.scan_phase = "error"
                self.scan_in_progress = False
                self.scan_paused = False
            raise
        finally:
            with self._lock:
                self.scan_in_progress = False
                self.scan_paused = False
                self._pause_event.set()

    def run_scan_sync(self, workers: int = 8, limit: int | None = None) -> dict:
        with self._lock:
            if self.scan_in_progress:
                raise QuarantineConflictError("A scan is already running.")
            self._reset_scan_telemetry_locked(workers)
        return self._run_scan_body(workers=workers, limit=limit)

    def start_scan_async(self, workers: int = 8, limit: int | None = None) -> dict:
        with self._lock:
            if self.scan_in_progress:
                raise QuarantineConflictError("A scan is already running.")
            # Set `scan_in_progress = True` BEFORE spawning thread so bootstrap/status never races!
            self._reset_scan_telemetry_locked(workers)

        def _bg() -> None:
            try:
                self._run_scan_body(workers=workers, limit=limit)
            except Exception:
                pass

        th = threading.Thread(target=_bg, daemon=True, name="media-dedup-scan")
        th.start()
        return self.get_scan_status()

    def set_canonical(self, cluster_key: str, item_id: int) -> dict:
        with self._lock:
            if self.scan_in_progress:
                raise QuarantineConflictError("Cannot modify clusters while scan is running.")
            members = self._clusters_rich_map.get(cluster_key)
            if not members:
                raise QuarantineSafetyError(f"Cluster '{cluster_key}' not found.")
            target = next((m for m in members if m.item_id == int(item_id)), None)
            if target is None:
                raise QuarantineSafetyError(f"Item #{item_id} is not in cluster '{cluster_key}'.")
            self.store.set_canonical_override(
                cluster_key, target.path, datetime.now(UTC).isoformat()
            )
            self._rebuild_clusters_view_locked()
            return self.get_snapshot()

    def ignore_member_from_cluster(
        self, cluster_key: str, item_id: int, reason: str = "user_not_duplicate"
    ) -> str:
        """Detach `item_id` from ALL members of `cluster_key` so transitive edges cannot re-merge it."""
        with self._lock:
            if self.scan_in_progress:
                raise QuarantineConflictError("Cannot modify whitelist while scan is running.")
            members = self._clusters_rich_map.get(cluster_key)
            if not members:
                raise QuarantineSafetyError(f"Cluster '{cluster_key}' not found.")
            target = next((m for m in members if m.item_id == int(item_id)), None)
            if target is None:
                raise QuarantineSafetyError(f"Item #{item_id} is not in cluster '{cluster_key}'.")

            group_id = "ig_" + uuid.uuid4().hex[:10]
            now_s = datetime.now(UTC).isoformat()
            entries = []
            for sib in members:
                if sib.item_id == target.item_id:
                    continue
                pkey = _norm_pair_key(target.path, sib.path)
                entries.append((pkey, group_id, target.path, sib.path, now_s, reason))

            self.store.add_ignored_pairs(entries)
            self._rebuild_clusters_view_locked()
            return group_id

    def ignore_pair_direct(
        self, item_a_id: int, item_b_id: int, reason: str = "subclip_ignored"
    ) -> str:
        with self._lock:
            if self.scan_in_progress:
                raise QuarantineConflictError("Cannot modify whitelist while scan is running.")
            it_a = self._items_by_id.get(int(item_a_id))
            it_b = self._items_by_id.get(int(item_b_id))
            if it_a is None or it_b is None:
                raise QuarantineSafetyError("Unknown item_id in pair.")
            group_id = "ig_" + uuid.uuid4().hex[:10]
            pkey = _norm_pair_key(it_a.path, it_b.path)
            self.store.add_ignored_pairs(
                [(pkey, group_id, it_a.path, it_b.path, datetime.now(UTC).isoformat(), reason)]
            )
            self._rebuild_clusters_view_locked()
            return group_id

    def unignore_group(self, group_id: str) -> dict:
        with self._lock:
            if self.scan_in_progress:
                raise QuarantineConflictError("Cannot modify whitelist while scan is running.")
            self.store.remove_ignored_group(group_id)
            self._rebuild_clusters_view_locked()
            return self.get_snapshot()

    def execute_quarantine(
        self,
        item_ids: list[int],
        snapshot_version: int,
        force_override_warnings: bool = False,
    ) -> dict:
        with self._lock:
            if self.scan_in_progress:
                raise QuarantineConflictError(
                    "Scan is currently in progress; wait for scan completion before moving files."
                )
            if int(snapshot_version) != self._snapshot_version:
                raise QuarantineConflictError(
                    "Cluster snapshot changed since your selection; refresh view before executing."
                )
            engine = self._make_engine()
            result = engine.execute_batch(
                requested_ids=item_ids,
                clusters_map=self._clusters_rich_map,
                item_to_cluster_key=self._item_to_cluster_key,
                members_by_id=self._rich_members_by_id,
                armed=self.armed,
                strict_readonly=self.strict_readonly,
                force_override_warnings=force_override_warnings,
            )
            self._rebuild_clusters_view_locked()
            return result

    def undo_quarantine_batch(self, batch_id: str) -> dict:
        with self._lock:
            if self.scan_in_progress:
                raise QuarantineConflictError(
                    "Scan is currently in progress; cannot undo quarantine during scan."
                )
            engine = self._make_engine()
            res = engine.undo_batch(batch_id)
            self._rebuild_clusters_view_locked()
            return res

    def _make_engine(self) -> QuarantineEngine:
        return QuarantineEngine(
            source_dir=self.source_dir,
            quarantine_dir=self.quarantine_dir,
            store=self.store,
            source_roots=self.source_roots,
            excluded_paths=self.excluded_paths,
            project_id=self.project_id,
            custom_quarantine_dir=self.custom_quarantine_dir,
        )

    def _quarantine_op(self, fn_name: str, batch_id: str, *args) -> dict:
        with self._lock:
            if self.scan_in_progress:
                raise QuarantineConflictError("Scan is in progress; wait for it to finish.")
            engine = self._make_engine()
            res = getattr(engine, fn_name)(batch_id, *args)
            self._rebuild_clusters_view_locked()
            return res

    def restore_items(self, batch_id: str, item_ids: list[int] | None = None) -> dict:
        return self._quarantine_op("restore_items", batch_id, item_ids)

    def recycle_batch(self, batch_id: str) -> dict:
        return self._quarantine_op("recycle_batch", batch_id)

    def purge_batch(self, batch_id: str, confirmed: bool) -> dict:
        return self._quarantine_op("purge_batch", batch_id, bool(confirmed))
