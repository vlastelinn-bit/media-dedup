from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
import ctypes
import gc
import os
from pathlib import Path
import sys
import threading
import time
import numpy as np

from media_dedup.aligner import TemporalAligner
from media_dedup.decoders.image_pil import ImagePILDecoder
from media_dedup.decoders.video_av import VideoAVDecoder
from media_dedup.index.faiss_index import FaissCandidateIndex
from media_dedup.models import (
    Cluster,
    MatchResult,
    MediaItem,
    MediaStatus,
    MediaType,
)
from media_dedup.preprocess import preprocess_frame
from media_dedup.safety import assert_path_outside_source
from media_dedup.storage import SQLiteStorage
from media_dedup.vectorizers.phash import PerceptualHasher

VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".webm", ".mkv", ".avi", ".mov", ".m4v", ".flv", ".wmv", ".ts", ".3gp"}
)
IMAGE_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".heic", ".heif"}
)

QUARANTINE_DIR_NAMES = frozenset({"_mediadedup_quarantine", "_media_dedup_quarantine"})

# Thread-local & process-local decoder/hasher instances (safe for both ThreadPool and ProcessPool)
_WORKER_TLS = threading.local()


def _get_windows_avail_commit_mb() -> float | None:
    if sys.platform != "win32":
        return None
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        ms = MEMORYSTATUSEX()
        ms.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
            return float(ms.ullAvailPageFile) / (1024.0 * 1024.0)
    except Exception:
        return None
    return None


def _extract_worker(args: tuple[str, float, float, int]) -> MediaItem:
    """Isolated worker function: decodes frames, auto-crops, hashes, and drops pixel buffers."""
    path_str, target_fps, min_std, max_frames = args
    p = Path(path_str)
    ext = p.suffix.lower()
    mtype = MediaType.IMAGE if ext in IMAGE_EXTENSIONS else MediaType.VIDEO

    try:
        st = p.stat()
        size = st.st_size
        mtime_ns = st.st_mtime_ns
    except OSError as exc:
        return MediaItem(
            path=path_str,
            media_type=mtype,
            size=0,
            mtime_ns=0,
            status=MediaStatus.CORRUPT,
            error_msg=f"stat error: {exc}",
        )

    try:
        hasher: PerceptualHasher | None = getattr(_WORKER_TLS, "hasher", None)
        if hasher is None:
            hasher = PerceptualHasher()
            _WORKER_TLS.hasher = hasher

        ts_list: list[float] = []
        hash_list: list[np.uint64] = []

        if mtype == MediaType.IMAGE:
            img_dec: ImagePILDecoder | None = getattr(_WORKER_TLS, "img_dec", None)
            if img_dec is None:
                img_dec = ImagePILDecoder()
                _WORKER_TLS.img_dec = img_dec
            meta, samples = img_dec.decode_all(p)
            for s in samples:
                gray32 = preprocess_frame(s.rgb, min_std=min_std, target_size=(32, 32))
                if gray32 is not None:
                    ts_list.append(s.timestamp)
                    hash_list.append(hasher.compute_uint64(gray32))
            del samples
        else:
            vid_dec: VideoAVDecoder | None = getattr(_WORKER_TLS, "vid_dec", None)
            if (
                vid_dec is None
                or vid_dec.target_fps != target_fps
                or vid_dec.max_frames != max_frames
            ):
                vid_dec = VideoAVDecoder(
                    target_fps=target_fps, max_frames=max_frames, threads=2
                )
                _WORKER_TLS.vid_dec = vid_dec
            from media_dedup.decoders.base import DecodeMetadata

            meta = DecodeMetadata(media_type=MediaType.VIDEO)
            # Stream 1 grayscale Y-plane frame at a time: O(1) ~0.5 MB RAM even on multi-hour videos!
            for s in vid_dec.stream_frames(p, meta_out=meta, pixel_format="gray"):
                gray32 = preprocess_frame(s.rgb, min_std=min_std, target_size=(32, 32))
                if gray32 is not None:
                    ts_list.append(s.timestamp)
                    hash_list.append(hasher.compute_uint64(gray32))

        if meta.error_msg and not hash_list:
            return MediaItem(
                path=path_str,
                media_type=mtype,
                size=size,
                mtime_ns=mtime_ns,
                duration_sec=meta.duration_sec,
                width=meta.width,
                height=meta.height,
                status=MediaStatus.CORRUPT,
                error_msg=meta.error_msg,
            )
        if not hash_list:
            return MediaItem(
                path=path_str,
                media_type=mtype,
                size=size,
                mtime_ns=mtime_ns,
                duration_sec=meta.duration_sec,
                width=meta.width,
                height=meta.height,
                status=MediaStatus.EMPTY_FRAMES,
                error_msg="All frames filtered out (blank/low-entropy)",
            )

        return MediaItem(
            path=path_str,
            media_type=mtype,
            size=size,
            mtime_ns=mtime_ns,
            duration_sec=meta.duration_sec,
            width=meta.width,
            height=meta.height,
            status=MediaStatus.OK,
            timestamps=np.array(ts_list, dtype=np.float32),
            hashes=np.array(hash_list, dtype=np.uint64),
        )
    except Exception as exc:
        return MediaItem(
            path=path_str,
            media_type=mtype,
            size=size,
            mtime_ns=mtime_ns,
            status=MediaStatus.CORRUPT,
            error_msg=f"Unexpected worker exception: {exc}",
        )


def scan_media_files(
    source_dir: str | Path,
    recursive: bool = True,
    include_images: bool = True,
    limit: int | None = None,
    exclude_dirs: Sequence[str | Path] | None = None,
) -> list[Path]:
    """Scan media files (including dot-prefixed `.trashed-*.mp4` files), skipping symlinks & excluded dirs."""
    root = Path(source_dir).resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Source directory not found: '{root}'")

    excluded = [Path(d).resolve() for d in (exclude_dirs or ())]
    allowed = (
        VIDEO_EXTENSIONS | IMAGE_EXTENSIONS if include_images else VIDEO_EXTENSIONS
    )
    found: list[Path] = []
    iterator = root.rglob("*") if recursive else root.iterdir()
    for entry in iterator:
        try:
            if entry.is_symlink():
                continue
            if entry.is_file() and entry.suffix.lower() in allowed:
                resolved = entry.resolve()
                if root in resolved.parents and any(
                    part.lower() in QUARANTINE_DIR_NAMES
                    for part in resolved.relative_to(root).parts[:-1]
                ):
                    continue
                if excluded and any(
                    resolved == ex or ex in resolved.parents for ex in excluded
                ):
                    continue
                if root == resolved or root not in resolved.parents:
                    continue
                found.append(resolved)
        except OSError:
            continue

    found.sort(key=lambda p: str(p).lower())
    if limit is not None and limit > 0:
        found = found[:limit]
    return found


def _canonical_sort_key(it: MediaItem) -> tuple[bool, float, int, int, str]:
    # Prefer non-.trashed filenames, longer duration, higher resolution, and larger file size
    name = Path(it.path).name.lower()
    is_clean_name = not name.startswith(".trashed")
    return (is_clean_name, round(it.duration_sec, 1), it.width * it.height, it.size, it.path)


def cluster_matches(
    items_by_id: dict[int, MediaItem],
    matches: Sequence[MatchResult],
    min_confidence: float = 0.65,
    min_mutual_overlap_sec: float = 1.5,
) -> list[Cluster]:
    """
    Build duplicate clusters while preventing compilation videos (`is_subclip=True`) or
    weak transitive bridges from merging temporally disjoint clips into one cluster.
    """
    eligible = [
        m
        for m in matches
        if not m.is_subclip
        and m.final_confidence >= min_confidence
        and m.item_a_id in items_by_id
        and m.item_b_id in items_by_id
    ]
    eligible.sort(
        key=lambda m: (m.final_confidence, m.matched_frames, -m.mean_hamming),
        reverse=True,
    )

    # Track cluster ownership and each member's projected `[start, end]` interval in cluster coordinates
    item_to_cid: dict[int, int] = {}
    cluster_members: dict[int, list[int]] = {}
    cluster_intervals: dict[int, dict[int, tuple[float, float]]] = {}
    cluster_edges: dict[int, list[MatchResult]] = {}
    next_cid = 1

    def _intervals_compatible(
        existing: dict[int, tuple[float, float]],
        proposed: dict[int, tuple[float, float]],
    ) -> bool:
        for uid, (s1, e1) in existing.items():
            it_u = items_by_id[uid]
            for vid, (s2, e2) in proposed.items():
                it_v = items_by_id[vid]
                if (
                    it_u.media_type == MediaType.IMAGE
                    and it_v.media_type == MediaType.IMAGE
                ):
                    continue
                ov = min(e1, e2) - max(s1, s2)
                min_dur = max(0.5, min(e1 - s1, e2 - s2))
                req = min(min_mutual_overlap_sec, 0.5 * min_dur)
                if ov < req:
                    return False
        return True

    for m in eligible:
        a, b = m.item_a_id, m.item_b_id
        it_a, it_b = items_by_id[a], items_by_id[b]
        dur_a = max(0.5, it_a.duration_sec) if it_a.media_type == MediaType.VIDEO else 1.0
        dur_b = max(0.5, it_b.duration_sec) if it_b.media_type == MediaType.VIDEO else 1.0
        # Convention: `t_a = t_b + m.offset_sec`
        ca = item_to_cid.get(a)
        cb = item_to_cid.get(b)

        if ca is None and cb is None:
            cid = next_cid
            next_cid += 1
            item_to_cid[a] = cid
            item_to_cid[b] = cid
            cluster_members[cid] = [a, b]
            cluster_intervals[cid] = {
                a: (0.0, dur_a),
                b: (m.offset_sec, m.offset_sec + dur_b),
            }
            cluster_edges[cid] = [m]
        elif ca is not None and cb is None:
            sa, _ = cluster_intervals[ca][a]
            prop_b = {b: (sa + m.offset_sec, sa + m.offset_sec + dur_b)}
            if _intervals_compatible(cluster_intervals[ca], prop_b):
                item_to_cid[b] = ca
                cluster_members[ca].append(b)
                cluster_intervals[ca].update(prop_b)
                cluster_edges[ca].append(m)
        elif ca is None and cb is not None:
            sb, _ = cluster_intervals[cb][b]
            # t_a = 0 corresponds to t_b = -offset_sec -> shifted by sb: `sb - offset_sec`
            prop_a = {a: (sb - m.offset_sec, sb - m.offset_sec + dur_a)}
            if _intervals_compatible(cluster_intervals[cb], prop_a):
                item_to_cid[a] = cb
                cluster_members[cb].append(a)
                cluster_intervals[cb].update(prop_a)
                cluster_edges[cb].append(m)
        elif ca == cb:
            cluster_edges[ca].append(m)
        else:
            # Shift cluster cb's coordinate frame into ca's coordinate frame
            assert ca is not None and cb is not None
            sa, _ = cluster_intervals[ca][a]
            sb, _ = cluster_intervals[cb][b]
            # b's start in ca should be `sa + m.offset_sec`; currently in cb it is `sb`
            shift = (sa + m.offset_sec) - sb
            shifted_cb = {
                vid: (iv[0] + shift, iv[1] + shift)
                for vid, iv in cluster_intervals[cb].items()
            }
            if _intervals_compatible(cluster_intervals[ca], shifted_cb):
                for vid in cluster_members[cb]:
                    item_to_cid[vid] = ca
                cluster_members[ca].extend(cluster_members[cb])
                cluster_intervals[ca].update(shifted_cb)
                cluster_edges[ca].extend(cluster_edges[cb])
                cluster_edges[ca].append(m)
                del cluster_members[cb]
                del cluster_intervals[cb]
                del cluster_edges[cb]

    results: list[Cluster] = []
    for idx, (cid, member_ids) in enumerate(
        sorted(cluster_members.items(), key=lambda kv: -len(kv[1])), start=1
    ):
        unique_ids = sorted(
            set(member_ids),
            key=lambda i: _canonical_sort_key(items_by_id[i]),
            reverse=True,
        )
        canonical = items_by_id[unique_ids[0]]
        results.append(
            Cluster(
                cluster_id=idx,
                canonical_id=unique_ids[0],
                canonical_path=canonical.path,
                member_ids=unique_ids,
                member_paths=[items_by_id[i].path for i in unique_ids],
                matches=cluster_edges[cid],
            )
        )
    return results


@dataclass(slots=True)
class DedupConfig:
    target_fps: float = 2.0
    min_std: float = 8.0
    max_frames: int = 2400
    max_hamming: int = 12
    min_shared_frames: int = 3
    max_bucket_ratio: float = 0.05
    min_bucket_abs: int = 50
    min_stage1_score: float = 0.62
    use_stage2: bool = True
    stage2_mode: str = "smart"  # "smart" | "all" | "off"
    min_stage2_cosine: float = 0.72
    min_final_confidence: float = 0.65
    workers: int = field(
        default_factory=lambda: max(1, min(8, (os.cpu_count() or 4) - 2))
    )
    executor: str = "auto"  # "auto" | "process" | "thread"
    max_tasks_per_child: int = 50
    sqlite_batch_size: int = 200
    include_images: bool = True
    recursive: bool = True


@dataclass(slots=True)
class PipelineResult:
    source_dir: str
    total_scanned: int
    cached_count: int
    newly_extracted: int
    ok_count: int
    empty_count: int
    corrupt_count: int
    candidate_pairs_count: int
    stage1_matches_count: int
    stage2_verified_count: int
    matches: list[MatchResult]
    subclip_matches: list[MatchResult]
    clusters: list[Cluster]
    timings_sec: dict[str, float]
    cancelled: bool = False
    source_roots: list[str] = field(default_factory=list)
    items: list[MediaItem] = field(default_factory=list)


class DedupPipeline:
    """End-to-end modular pipeline: Scan -> MP Extract + SQLite Cache -> Stage 1 -> Stage 2 -> Cluster."""

    def __init__(self, config: DedupConfig | None = None) -> None:
        self.config = config or DedupConfig()

    def extract_and_cache(
        self,
        source_dir: str | Path,
        store: SQLiteStorage,
        limit: int | None = None,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> tuple[list[MediaItem], int, int]:
        files = scan_media_files(
            source_dir,
            recursive=self.config.recursive,
            include_images=self.config.include_images,
            limit=limit,
        )
        ready, hits, pending, _ = self.extract_files(files, store, progress_cb=progress_cb)
        return ready, hits, pending

    def extract_files(
        self,
        files: Sequence[Path],
        store: SQLiteStorage,
        progress_cb: Callable[[int, int], None] | None = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
        concurrency_limiter: Callable[[], int] | None = None,
        event_cb: Callable[[dict], None] | None = None,
    ) -> tuple[list[MediaItem], int, int, bool]:
        """Extract/cached-load `files`. Returns (items, cache_hits, newly_pending, cancelled).

        Supports live cooperative pause (`pause_event`), dynamic quiet-mode throttling
        (`concurrency_limiter`), and batch-flushed item callbacks (`event_cb`).
        """
        cached_map = store.load_all_map()
        cancelled = False

        def _is_cancelled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        def _wait_if_paused() -> bool:
            if pause_event is None:
                return _is_cancelled()
            while not pause_event.is_set():
                if _is_cancelled():
                    return True
                pause_event.wait(0.15)
            return _is_cancelled()

        ready_items: list[MediaItem] = []
        pending_paths: list[str] = []

        for p in files:
            p_str = str(p)
            cached = cached_map.get(p_str)
            if cached is not None:
                try:
                    st = p.stat()
                    if cached.size == st.st_size and cached.mtime_ns == st.st_mtime_ns:
                        ready_items.append(cached)
                        continue
                except OSError:
                    pass
            pending_paths.append(p_str)

        cached_hits = len(ready_items)
        total_pending = len(pending_paths)
        ok_so_far = sum(1 for it in ready_items if it.status == MediaStatus.OK)
        corrupt_so_far = sum(1 for it in ready_items if it.status != MediaStatus.OK)

        if event_cb is not None:
            event_cb(
                {
                    "phase": "extracting",
                    "done": 0,
                    "total": total_pending,
                    "cached_hits": cached_hits,
                    "ok_count": ok_so_far,
                    "corrupt_count": corrupt_so_far,
                    "current_file": Path(pending_paths[0]).name if pending_paths else "",
                    "ready_snapshot": list(ready_items) if ready_items else None,
                }
            )

        if total_pending > 0:
            buffer: list[MediaItem] = []
            done_count = 0

            def _flush_buffer() -> list[MediaItem]:
                if not buffer:
                    return []
                persisted = store.upsert_items(buffer)
                persisted_paths = {it.path for it in persisted}
                flushed = list(persisted) + [
                    it for it in buffer if it.path not in persisted_paths
                ]
                ready_items.extend(flushed)
                buffer.clear()
                gc.collect()
                return flushed

            def _record_item(item: MediaItem) -> None:
                nonlocal done_count, ok_so_far, corrupt_so_far
                buffer.append(item)
                done_count += 1
                if item.status == MediaStatus.OK:
                    ok_so_far += 1
                else:
                    corrupt_so_far += 1
                flushed: list[MediaItem] = []
                if len(buffer) >= self.config.sqlite_batch_size:
                    flushed = _flush_buffer()
                if progress_cb is not None:
                    progress_cb(done_count, total_pending)
                if event_cb is not None:
                    event_cb(
                        {
                            "phase": "extracting",
                            "done": done_count,
                            "total": total_pending,
                            "cached_hits": cached_hits,
                            "ok_count": ok_so_far,
                            "corrupt_count": corrupt_so_far,
                            "current_file": Path(item.path).name,
                            "flushed_items": flushed or None,
                        }
                    )

            def _run_threaded(paths_subset: list[str], n_workers: int) -> None:
                """Windowed thread dispatcher: respects pause_event & live quiet-mode worker cap!"""
                nonlocal cancelled
                max_w = max(1, n_workers)
                it_paths = iter(paths_subset)
                exhausted = False
                in_flight: set = set()

                with ThreadPoolExecutor(max_workers=max_w) as tpool:
                    while not exhausted or in_flight:
                        if _is_cancelled():
                            cancelled = True
                            tpool.shutdown(wait=False, cancel_futures=True)
                            break

                        # Pause cleanly before submitting new tasks once current wave drains or cap allows
                        if pause_event is not None and not pause_event.is_set() and not in_flight:
                            if _wait_if_paused():
                                cancelled = True
                                break

                        dyn_cap = (
                            max(1, min(max_w, int(concurrency_limiter())))
                            if concurrency_limiter is not None
                            else max_w
                        )
                        is_paused_now = pause_event is not None and not pause_event.is_set()

                        while not exhausted and not is_paused_now and len(in_flight) < dyn_cap:
                            try:
                                p_s = next(it_paths)
                            except StopIteration:
                                exhausted = True
                                break
                            fut = tpool.submit(
                                _extract_worker,
                                (p_s, self.config.target_fps, self.config.min_std, self.config.max_frames),
                            )
                            in_flight.add(fut)

                        if not in_flight:
                            if is_paused_now:
                                if _wait_if_paused():
                                    cancelled = True
                                    break
                            continue

                        # Wait for at least one in-flight file to finish
                        from concurrent.futures import FIRST_COMPLETED, wait

                        done_futs, in_flight = wait(in_flight, timeout=0.25, return_when=FIRST_COMPLETED)
                        for fut in done_futs:
                            if not fut.cancelled():
                                _record_item(fut.result())

            exec_mode = self.config.executor
            eff_workers = self.config.workers
            if exec_mode == "auto":
                avail_mb = _get_windows_avail_commit_mb()
                # Each spawned Windows Python worker reserves ~550 MB commit charge for native DLLs
                if avail_mb is not None and avail_mb < 3200.0:
                    exec_mode = "thread"
                else:
                    exec_mode = "process"
                    if avail_mb is not None:
                        safe_proc_cap = max(2, int((avail_mb - 1200.0) // 580.0))
                        eff_workers = min(eff_workers, safe_proc_cap)

            if eff_workers <= 1 or total_pending <= 2:
                for p_str in pending_paths:
                    if _is_cancelled():
                        cancelled = True
                        break
                    _record_item(
                        _extract_worker(
                            (
                                p_str,
                                self.config.target_fps,
                                self.config.min_std,
                                self.config.max_frames,
                            )
                        )
                    )
            elif exec_mode == "thread":
                _run_threaded(pending_paths, self.config.workers)
            else:
                completed_paths: set[str] = set()
                try:
                    tasks = [
                        (
                            p_str,
                            self.config.target_fps,
                            self.config.min_std,
                            self.config.max_frames,
                        )
                        for p_str in pending_paths
                    ]
                    with ProcessPoolExecutor(
                        max_workers=eff_workers,
                        max_tasks_per_child=self.config.max_tasks_per_child,
                    ) as pool:
                        fut_to_path = {
                            pool.submit(_extract_worker, t): t[0] for t in tasks
                        }
                        for fut in as_completed(fut_to_path):
                            if fut.cancelled():
                                continue
                            res_item = fut.result()
                            completed_paths.add(fut_to_path[fut])
                            _record_item(res_item)
                            if _is_cancelled():
                                cancelled = True
                                pool.shutdown(wait=False, cancel_futures=True)
                                break
                except (BrokenProcessPool, MemoryError, OSError):
                    # Automatic zero-loss fallback to GIL-releasing ThreadPoolExecutor on Windows commit limit
                    remaining = [p for p in pending_paths if p not in completed_paths]
                    if remaining and not cancelled:
                        _run_threaded(remaining, self.config.workers)

            flushed_tail = _flush_buffer()
            if flushed_tail and event_cb is not None:
                event_cb(
                    {
                        "phase": "extracting",
                        "done": done_count,
                        "total": total_pending,
                        "cached_hits": cached_hits,
                        "ok_count": ok_so_far,
                        "corrupt_count": corrupt_so_far,
                        "current_file": "",
                        "flushed_items": flushed_tail,
                    }
                )

        ready_items.sort(key=lambda it: it.path.lower())
        return ready_items, cached_hits, total_pending, cancelled

    def run(
        self,
        source_dir: str | Path,
        db_path: str | Path,
        limit: int | None = None,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> PipelineResult:
        return self.run_multi(
            [source_dir], db_path, limit=limit, progress_cb=progress_cb
        )

    def run_multi(
        self,
        source_roots: Sequence[str | Path],
        db_path: str | Path,
        excluded_paths: Sequence[str | Path] = (),
        min_duration_sec: float = 0.0,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
        concurrency_limiter: Callable[[], int] | None = None,
        event_cb: Callable[[dict], None] | None = None,
        progress_cb: Callable[[int, int], None] | None = None,
        limit: int | None = None,
        store: SQLiteStorage | None = None,
    ) -> PipelineResult:
        roots = [Path(r).resolve() for r in source_roots]
        if not roots:
            raise ValueError("run_multi needs at least one source root")
        assert_path_outside_source(db_path, roots)
        src = roots[0]

        timings: dict[str, float] = {}
        t0 = time.perf_counter()

        def _emit(ev: dict) -> None:
            if event_cb is not None:
                event_cb(ev)

        own_store = store is None
        store = store if store is not None else SQLiteStorage(db_path, protected_sources=roots)
        try:
            t_ext0 = time.perf_counter()
            files_map: dict[str, Path] = {}
            for root in roots:
                _emit({"phase": "discovering", "done": len(files_map), "total": 0, "current_file": str(root)})
                for f in scan_media_files(
                    root,
                    recursive=self.config.recursive,
                    include_images=self.config.include_images,
                    exclude_dirs=excluded_paths,
                ):
                    files_map.setdefault(str(f), f)
            files = sorted(files_map.values(), key=lambda p: str(p).lower())
            if limit is not None and limit > 0:
                files = files[:limit]
            _emit({"phase": "discovering", "done": len(files), "total": len(files), "discovered_files": len(files)})
            all_items, cached_hits, newly_extracted, cancelled = self.extract_files(
                files,
                store,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                pause_event=pause_event,
                concurrency_limiter=concurrency_limiter,
                event_cb=event_cb,
            )
            timings["extract_sec"] = round(time.perf_counter() - t_ext0, 4)
            if min_duration_sec > 0:
                all_items = [
                    it
                    for it in all_items
                    if it.media_type == MediaType.IMAGE or it.duration_sec >= min_duration_sec
                ]
            if cancelled:
                timings["total_sec"] = round(time.perf_counter() - t0, 4)
                return PipelineResult(
                    source_dir=str(src),
                    total_scanned=len(all_items),
                    cached_count=cached_hits,
                    newly_extracted=newly_extracted,
                    ok_count=sum(1 for it in all_items if it.status == MediaStatus.OK),
                    empty_count=0,
                    corrupt_count=0,
                    candidate_pairs_count=0,
                    stage1_matches_count=0,
                    stage2_verified_count=0,
                    matches=[],
                    subclip_matches=[],
                    clusters=[],
                    timings_sec=timings,
                    cancelled=True,
                    source_roots=[str(r) for r in roots],
                )

            ok_items = [
                it
                for it in all_items
                if it.status == MediaStatus.OK
                and it.num_frames > 0
                and it.item_id is not None
            ]
            empty_count = sum(
                1 for it in all_items if it.status == MediaStatus.EMPTY_FRAMES
            )
            corrupt_count = sum(
                1 for it in all_items if it.status == MediaStatus.CORRUPT
            )
            items_by_id = {int(it.item_id): it for it in ok_items}  # type: ignore[arg-type]

            # Stage 1A: FAISS Binary Candidate Search
            _emit(
                {
                    "phase": "matching",
                    "subphase": "faiss",
                    "done": 0,
                    "total": max(1, len(ok_items)),
                    "current_file": f"FAISS индекс ({len(ok_items)} файлов)",
                }
            )
            t_idx0 = time.perf_counter()
            index = FaissCandidateIndex(
                max_hamming=self.config.max_hamming,
                min_shared_frames=self.config.min_shared_frames,
                max_bucket_ratio=self.config.max_bucket_ratio,
                min_bucket_abs=self.config.min_bucket_abs,
            )
            candidate_pairs = index.query_candidates(ok_items)
            timings["faiss_sec"] = round(time.perf_counter() - t_idx0, 4)

            # Stage 1B: Temporal Alignment
            t_aln0 = time.perf_counter()
            aligner = TemporalAligner(
                max_hamming=self.config.max_hamming,
                target_fps=self.config.target_fps,
                min_matched_frames=self.config.min_shared_frames,
                min_stage1_score=self.config.min_stage1_score,
            )
            stage1_matches: list[MatchResult] = []
            cand_total = len(candidate_pairs)
            for idx_pair, (id_a, id_b, _) in enumerate(candidate_pairs, 1):
                if idx_pair == 1 or idx_pair % 250 == 0 or idx_pair == cand_total:
                    _emit(
                        {
                            "phase": "matching",
                            "subphase": "align",
                            "done": idx_pair,
                            "total": max(1, cand_total),
                            "current_file": f"Сверка таймлайнов ({idx_pair} / {cand_total})",
                        }
                    )
                res = aligner.align(items_by_id[id_a], items_by_id[id_b])
                if res is not None:
                    stage1_matches.append(res)
            timings["align_sec"] = round(time.perf_counter() - t_aln0, 4)

            # Stage 2: ONNX Neural Verification
            t_s2 = time.perf_counter()
            verified_matches: list[MatchResult] = []
            stage2_runs = 0
            mode = (
                self.config.stage2_mode
                if self.config.use_stage2
                else "off"
            )

            onnx_needed_total = sum(
                1
                for m in stage1_matches
                if mode != "off"
                and (
                    mode == "all"
                    or m.is_subclip
                    or m.stage1_score < 0.94
                    or m.mean_hamming > 4.0
                    or m.matched_frames < 6
                )
            )
            onnx_checked = 0

            embedder = None
            for m in stage1_matches:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                if pause_event is not None:
                    while not pause_event.is_set():
                        if cancel_event is not None and cancel_event.is_set():
                            cancelled = True
                            break
                        pause_event.wait(0.15)
                    if cancelled:
                        break

                if mode == "off":
                    verified_matches.append(m)
                    continue

                needs_onnx = (
                    mode == "all"
                    or m.is_subclip
                    or m.stage1_score < 0.94
                    or m.mean_hamming > 4.0
                    or m.matched_frames < 6
                )
                if not needs_onnx:
                    verified_matches.append(m)
                    continue

                onnx_checked += 1
                it_a = items_by_id[m.item_a_id]
                it_b = items_by_id[m.item_b_id]
                _emit(
                    {
                        "phase": "matching",
                        "subphase": "onnx",
                        "done": onnx_checked,
                        "total": max(1, onnx_needed_total),
                        "current_file": f"ИИ-проверка: {Path(it_a.path).name} ↔ {Path(it_b.path).name}",
                    }
                )
                cached_cos = store.get_stage2_cosine(
                    it_a.path, it_a.mtime_ns, it_b.path, it_b.mtime_ns, m.offset_sec
                )
                if cached_cos is None:
                    if not Path(it_a.path).is_file() or not Path(it_b.path).is_file():
                        continue
                    if embedder is None:
                        from media_dedup.vectorizers.onnx_embed import ONNXEmbedder

                        embedder = ONNXEmbedder()
                    cached_cos = embedder.verify_pair(
                        it_a.path,
                        it_b.path,
                        offset_sec=m.offset_sec,
                        num_frames=4,
                        dur_a=it_a.duration_sec,
                        dur_b=it_b.duration_sec,
                    )
                    if Path(it_a.path).is_file() and Path(it_b.path).is_file():
                        store.save_stage2_cosine(
                            it_a.path,
                            it_a.mtime_ns,
                            it_b.path,
                            it_b.mtime_ns,
                            m.offset_sec,
                            cached_cos,
                        )
                    stage2_runs += 1

                m.stage2_cosine = round(cached_cos, 4)
                if cached_cos < self.config.min_stage2_cosine:
                    continue
                m.final_confidence = round(
                    0.55 * m.stage1_score + 0.45 * cached_cos, 4
                )
                if m.final_confidence >= self.config.min_final_confidence:
                    verified_matches.append(m)

            timings["stage2_sec"] = round(time.perf_counter() - t_s2, 4)

            t_cl0 = time.perf_counter()
            clusters = cluster_matches(
                items_by_id,
                verified_matches,
                min_confidence=self.config.min_final_confidence,
            )
            subclips = [m for m in verified_matches if m.is_subclip]
            timings["cluster_sec"] = round(time.perf_counter() - t_cl0, 4)
            timings["total_sec"] = round(time.perf_counter() - t0, 4)

            return PipelineResult(
                source_dir=str(src),
                total_scanned=len(all_items),
                cached_count=cached_hits,
                newly_extracted=newly_extracted,
                ok_count=len(ok_items),
                empty_count=empty_count,
                corrupt_count=corrupt_count,
                candidate_pairs_count=len(candidate_pairs),
                stage1_matches_count=len(stage1_matches),
                stage2_verified_count=stage2_runs,
                matches=verified_matches,
                subclip_matches=subclips,
                clusters=clusters,
                timings_sec=timings,
                cancelled=cancelled,
                source_roots=[str(r) for r in roots],
                items=all_items,
            )
        finally:
            if own_store:
                store.close()
