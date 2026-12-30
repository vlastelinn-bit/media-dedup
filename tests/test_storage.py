from pathlib import Path
import numpy as np
import pytest

from media_dedup.models import Cluster, FrameSample, MatchResult, MediaItem, MediaStatus, MediaType
from media_dedup.safety import ReadOnlySourceError, assert_path_outside_source
from media_dedup.storage import SQLiteStorage


def test_assert_path_outside_source_blocks_writes_inside_source(tmp_path: Path) -> None:
    source_dir = tmp_path / "webm_source"
    source_dir.mkdir()

    with pytest.raises(ReadOnlySourceError):
        assert_path_outside_source(source_dir / "cache.db", source_dir)

    with pytest.raises(ReadOnlySourceError):
        assert_path_outside_source(source_dir / "sub" / "report.json", source_dir)

    safe_out = tmp_path / "outputs" / "cache.db"
    assert_path_outside_source(safe_out, source_dir)


def test_sqlite_storage_rejects_db_inside_source(tmp_path: Path) -> None:
    source_dir = tmp_path / "protected"
    source_dir.mkdir()

    with pytest.raises(ReadOnlySourceError):
        SQLiteStorage(source_dir / "dedup.db", protected_sources=[source_dir])


def test_sqlite_storage_roundtrip_and_cache_invalidation(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.db"
    media_file = tmp_path / "clip.mp4"
    media_file.write_bytes(b"fake-video-v1")
    st1 = media_file.stat()

    hashes = np.array([0x0102030405060708, 0xFFEEDDCCBBAA9988], dtype=np.uint64)
    timestamps = np.array([0.0, 0.5], dtype=np.float32)

    item = MediaItem(
        path=str(media_file.resolve()),
        media_type=MediaType.VIDEO,
        size=st1.st_size,
        mtime_ns=st1.st_mtime_ns,
        duration_sec=1.0,
        width=1280,
        height=720,
        status=MediaStatus.OK,
        timestamps=timestamps,
        hashes=hashes,
    )

    with SQLiteStorage(db_path) as store:
        saved = store.upsert_items([item])[0]
        assert saved.item_id is not None

        cached = store.get_if_fresh(media_file)
        assert cached is not None
        assert cached.item_id == saved.item_id
        assert cached.status == MediaStatus.OK
        assert cached.width == 1280
        assert cached.height == 720
        assert np.allclose(cached.timestamps, timestamps)
        assert np.array_equal(cached.hashes, hashes)

        # Modify file size -> cache must invalidate
        media_file.write_bytes(b"fake-video-v2-longer")
        assert store.get_if_fresh(media_file) is None


def test_sqlite_storage_caches_corrupt_files_without_hashes(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.db"
    bad_file = tmp_path / "zero.mp4"
    bad_file.write_bytes(b"")
    st = bad_file.stat()

    corrupt_item = MediaItem(
        path=str(bad_file.resolve()),
        media_type=MediaType.VIDEO,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        duration_sec=0.0,
        width=0,
        height=0,
        status=MediaStatus.CORRUPT,
        error_msg="Empty file (0 bytes)",
    )

    with SQLiteStorage(db_path) as store:
        store.upsert_items([corrupt_item])
        cached = store.get_if_fresh(bad_file)
        assert cached is not None
        assert cached.status == MediaStatus.CORRUPT
        assert cached.error_msg == "Empty file (0 bytes)"
        assert len(cached.hashes) == 0


def test_sqlite_storage_does_not_persist_transient_permission_errors(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.db"
    locked_file = tmp_path / "locked.mp4"
    locked_file.write_bytes(b"valid-bytes")
    st = locked_file.stat()

    transient_item = MediaItem(
        path=str(locked_file.resolve()),
        media_type=MediaType.VIDEO,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        status=MediaStatus.CORRUPT,
        error_msg="PyAV decode error: [Errno 13] Permission denied",
    )

    with SQLiteStorage(db_path) as store:
        persisted = store.upsert_items([transient_item])
        assert persisted == []
        assert store.get_if_fresh(locked_file) is None

