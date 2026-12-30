import numpy as np

from media_dedup.aligner import TemporalAligner
from media_dedup.models import MediaItem, MediaType


def _item_from_seq(item_id: int, ts: np.ndarray, hashes: np.ndarray, duration: float | None = None) -> MediaItem:
    dur = duration if duration is not None else (float(ts[-1]) + 0.5 if len(ts) else 0.0)
    return MediaItem(
        item_id=item_id,
        path=f"/virtual/vid_{item_id}.mp4",
        media_type=MediaType.VIDEO,
        size=1024,
        mtime_ns=1,
        duration_sec=dur,
        timestamps=ts.astype(np.float32),
        hashes=hashes.astype(np.uint64),
    )


def test_aligner_detects_1_5s_shift_and_50_percent_trim() -> None:
    # ARCHITECTURE.md Section 6 specification:
    # 20 frames (10.0s at 2 FPS), shifted by +3 steps (1.5s) and trimmed to 50% length (10 frames)
    rng = np.random.default_rng(2026)
    hashes_a = rng.integers(1, (1 << 62), size=20, dtype=np.uint64)
    ts_a = np.arange(20, dtype=np.float32) * 0.5

    # Shift +3 steps (starts at 1.5s of A) and keep 10 frames (50%), inject 3-bit compression noise
    hashes_b = np.bitwise_xor(hashes_a[3:13], np.uint64(0b101))
    ts_b = np.arange(10, dtype=np.float32) * 0.5

    item_a = _item_from_seq(1, ts_a, hashes_a, duration=10.0)
    item_b = _item_from_seq(2, ts_b, hashes_b, duration=5.0)

    aligner = TemporalAligner(max_hamming=10, target_fps=2.0)
    res = aligner.align(item_a, item_b)

    assert res is not None
    assert abs(res.offset_sec - 1.5) < 1e-3
    assert res.stage1_score > 0.85
    assert res.matched_frames == 10


def test_aligner_survives_dropped_black_frames_in_middle_of_timeline() -> None:
    rng = np.random.default_rng(77)
    full_hashes = rng.integers(1, (1 << 62), size=16, dtype=np.uint64)
    full_ts = np.arange(16, dtype=np.float32) * 0.5

    # Drop frames 6 and 7 (t=3.0s, 3.5s black transition) in item A only!
    keep_a = [i for i in range(16) if i not in (6, 7)]
    item_a = _item_from_seq(1, full_ts[keep_a], full_hashes[keep_a], duration=8.0)
    item_b = _item_from_seq(2, full_ts, np.bitwise_xor(full_hashes, np.uint64(0x3)), duration=8.0)

    aligner = TemporalAligner(max_hamming=10, target_fps=2.0)
    res = aligner.align(item_a, item_b)

    assert res is not None
    assert abs(res.offset_sec - 0.0) < 1e-3
    assert res.stage1_score >= 0.85


def test_aligner_rejects_short_boundary_outro_collision_on_long_unrelated_videos() -> None:
    rng = np.random.default_rng(999)
    hashes_a = rng.integers(1, (1 << 62), size=40, dtype=np.uint64)
    hashes_b = rng.integers(1, (1 << 62), size=40, dtype=np.uint64)
    # Give A's first 4 frames (2s intro) the exact same hashes as B's last 4 frames (2s outro)
    shared = rng.integers(1, (1 << 62), size=4, dtype=np.uint64)
    hashes_a[:4] = shared
    hashes_b[-4:] = shared

    ts = np.arange(40, dtype=np.float32) * 0.5
    item_a = _item_from_seq(1, ts, hashes_a, duration=20.0)
    item_b = _item_from_seq(2, ts, hashes_b, duration=20.0)

    aligner = TemporalAligner(max_hamming=10, target_fps=2.0)
    assert aligner.align(item_a, item_b) is None
