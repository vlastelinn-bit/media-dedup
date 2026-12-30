import numpy as np

from media_dedup.index.faiss_index import FaissCandidateIndex
from media_dedup.models import MediaItem, MediaType


def _make_item(item_id: int, hashes: list[int], media_type: MediaType = MediaType.VIDEO) -> MediaItem:
    n = len(hashes)
    return MediaItem(
        item_id=item_id,
        path=f"/virtual/item_{item_id}.mp4",
        media_type=media_type,
        size=1000,
        mtime_ns=1,
        duration_sec=0.5 * n,
        timestamps=np.arange(n, dtype=np.float32) * 0.5,
        hashes=np.array(hashes, dtype=np.uint64),
    )


def test_faiss_index_respects_inclusive_max_hamming_boundary() -> None:
    base = [0x1111222233334444, 0x5555666677778888, 0x9999AAAABBBBCCCC, 0xDDDDEEEEFFFF0001]
    # Flip exactly 10 bits in each hash for item 2
    mask_10 = (1 << 10) - 1
    near_10 = [h ^ mask_10 for h in base]
    # Flip 11 bits in each hash for item 3
    mask_11 = (1 << 11) - 1
    far_11 = [h ^ mask_11 for h in base]

    items = [
        _make_item(1, base),
        _make_item(2, near_10),
        _make_item(3, far_11),
    ]

    idx = FaissCandidateIndex(max_hamming=10, min_shared_frames=3, min_bucket_abs=50)
    pairs = idx.query_candidates(items)
    pair_ids = {(a, b) for a, b, _ in pairs}

    assert (1, 2) in pair_ids
    # Note: near_10 and far_11 differ by only 1 bit (bit 10), so (2, 3) matches, while (1, 3) is 11 bits apart!
    assert (1, 3) not in pair_ids


def test_faiss_index_bucket_cap_drops_common_intro_stop_hashes() -> None:
    common_logo = [0xAAAAAAAAAAAAAAAA, 0x5555555555555555, 0xF0F0F0F0F0F0F0F0, 0x0F0F0F0F0F0F0F0F]
    rng = np.random.default_rng(123)

    items: list[MediaItem] = []
    # Create 10 unrelated videos that all share the same 4-frame intro logo
    for vid in range(1, 11):
        unique_tail = [int(x) for x in rng.integers(0, (1 << 63) - 1, size=6, dtype=np.uint64)]
        items.append(_make_item(vid, common_logo + unique_tail))

    # Also add a real duplicate of item 1's unique tail (item 99)
    dup_hashes = [int(h) ^ 0x3 for h in items[0].hashes[4:]]
    items.append(_make_item(99, dup_hashes))

    # Set min_bucket_abs=5 so logo appearing in 10 videos (>5) is treated as stop-word
    idx = FaissCandidateIndex(
        max_hamming=8,
        min_shared_frames=3,
        max_bucket_ratio=0.05,
        min_bucket_abs=5,
    )
    pairs = idx.query_candidates(items)
    pair_ids = {(a, b) for a, b, _ in pairs}

    assert (1, 99) in pair_ids
    # Unrelated videos sharing only the 10-video stop-logo must NOT pair up
    assert (1, 2) not in pair_ids
    assert (3, 7) not in pair_ids


def test_faiss_index_supports_single_frame_images() -> None:
    img_a = _make_item(10, [0xABCDEF0123456789], media_type=MediaType.IMAGE)
    img_b = _make_item(11, [0xABCDEF0123456789 ^ 0x7], media_type=MediaType.IMAGE)
    img_c = _make_item(12, [0x00000000FFFFFFFF], media_type=MediaType.IMAGE)

    idx = FaissCandidateIndex(max_hamming=8, min_shared_frames=3)
    pairs = idx.query_candidates([img_a, img_b, img_c])
    pair_ids = {(a, b) for a, b, _ in pairs}
    assert (10, 11) in pair_ids
    assert (10, 12) not in pair_ids
