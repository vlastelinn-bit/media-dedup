from __future__ import annotations

import shutil
import threading
from pathlib import Path

import pytest

from media_dedup.discovery import (
    SmartDiscoveryScanner,
    probe_header_duration_fast,
)
from media_dedup.pipeline import DedupConfig, DedupPipeline
from media_dedup.storage import SQLiteStorage
from tests.conftest import run_ffmpeg


@pytest.fixture(scope="module")
def clips(tmp_path_factory, ffmpeg_exe) -> dict[str, Path]:
    d = tmp_path_factory.mktemp("disc_clips")
    long_mp4 = d / "long.mp4"
    short_mp4 = d / "short.mp4"
    ts = d / "raw.ts"
    run_ffmpeg(ffmpeg_exe, ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12:duration=5",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", str(long_mp4)])
    run_ffmpeg(ffmpeg_exe, ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12:duration=1.5",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", str(short_mp4)])
    run_ffmpeg(ffmpeg_exe, ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12:duration=5",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                            "-f", "mpegts", str(ts)])
    return {"long": long_mp4, "short": short_mp4, "ts": ts}


def test_probe_header_duration(clips):
    assert probe_header_duration_fast(clips["long"]) == pytest.approx(5.0, abs=0.3)
    assert probe_header_duration_fast(clips["short"]) == pytest.approx(1.5, abs=0.3)
    assert probe_header_duration_fast(clips["short"].parent / "missing.mp4") is None


def test_discovery_funnel(tmp_path: Path, clips):
    root = tmp_path / "root"
    for sub in ("Clips/a", "Clips/b", "Memes", "Windows", "node_modules/x", "SteamLibrary", "Nomedia"):
        (root / sub).mkdir(parents=True)
    shutil.copy(clips["long"], root / "Clips" / "a" / "1.mp4")
    shutil.copy(clips["long"], root / "Clips" / "b" / "2.mp4")
    shutil.copy(clips["long"], root / "Memes" / "3.mp4")
    shutil.copy(clips["short"], root / "Memes" / "short.mp4")  # < 3s -> dropped
    shutil.copy(clips["ts"], root / "Memes" / "raw.ts")  # header duration maybe None -> kept
    shutil.copy(clips["long"], root / "Windows" / "bad.mp4")
    shutil.copy(clips["long"], root / "node_modules" / "x" / "bad.mp4")
    shutil.copy(clips["long"], root / "SteamLibrary" / "bad.mp4")
    shutil.copy(clips["long"], root / "Nomedia" / "bad.mp4")
    (root / "Nomedia" / ".nomedia").write_bytes(b"")
    (root / "Memes" / "tiny.mp4").write_bytes(b"x" * 100)  # < 128 KB size filter
    (root / "root_video.mp4").write_bytes(b"")  # 0 bytes dropped

    events: list[dict] = []
    groups = SmartDiscoveryScanner().discover([root], min_file_size_kb=16, progress_cb=events.append)
    by_folder = {Path(g.folder_path).name: g for g in groups}
    assert set(by_folder) == {"Clips", "Memes"}
    assert by_folder["Clips"].video_count == 2  # subfolders a/b collapsed into one group
    names = set(by_folder["Memes"].sample_names)
    assert "short.mp4" not in names and "tiny.mp4" not in names
    assert by_folder["Memes"].video_count == 2  # 3.mp4 + raw.ts (unknown/long duration kept)
    assert by_folder["Clips"].drive_root == Path(root).anchor
    assert events and events[-1]["videos_found"] == 4


def test_discovery_unknown_duration_is_kept(tmp_path: Path, clips, monkeypatch):
    import media_dedup.discovery as disc

    monkeypatch.setattr(disc, "probe_header_duration_fast", lambda p: None)
    root = tmp_path / "r"
    root.mkdir()
    shutil.copy(clips["long"], root / "x.mp4")
    groups = SmartDiscoveryScanner().discover([root], min_file_size_kb=1)
    assert len(groups) == 1 and groups[0].video_count == 1


def test_discovery_cancel(tmp_path: Path, clips):
    root = tmp_path / "r"
    root.mkdir()
    shutil.copy(clips["long"], root / "x.mp4")
    ev = threading.Event()
    ev.set()
    assert SmartDiscoveryScanner().discover([root], cancel_event=ev) == []


def _mk_two_folders(tmp_path: Path, golden_dataset_dir: Path):
    a = tmp_path / "folder_A"
    b = tmp_path / "folder_B"
    (a / "skipme").mkdir(parents=True)
    b.mkdir()
    shutil.copy(golden_dataset_dir / "00_reference.mp4", a / "ref.mp4")
    shutil.copy(golden_dataset_dir / "01_var_crf35_360p.mp4", b / "var.mp4")
    shutil.copy(golden_dataset_dir / "10_distinct_mandelbrot.mp4", b / "other.mp4")
    shutil.copy(golden_dataset_dir / "00_reference.mp4", a / "skipme" / "excluded_copy.mp4")
    return a, b


def test_run_multi_cross_folder_duplicates_and_exclusion(tmp_path: Path, golden_dataset_dir: Path):
    a, b = _mk_two_folders(tmp_path, golden_dataset_dir)
    cfg = DedupConfig(workers=1, stage2_mode="off", use_stage2=False)
    res = DedupPipeline(cfg).run_multi([a, b], tmp_path / "out" / "p.mddp", excluded_paths=[a / "skipme"])
    assert res.total_scanned == 3
    assert len(res.clusters) == 1
    members = {Path(p).name for p in res.clusters[0].member_paths}
    assert members == {"ref.mp4", "var.mp4"}


def test_run_multi_min_duration_filter(tmp_path: Path, golden_dataset_dir: Path):
    a, b = _mk_two_folders(tmp_path, golden_dataset_dir)
    cfg = DedupConfig(workers=1, stage2_mode="off", use_stage2=False)
    res = DedupPipeline(cfg).run_multi([a, b], tmp_path / "o.mddp", min_duration_sec=999.0)
    assert res.total_scanned == 0 and res.clusters == []


def test_run_multi_cancel_saves_partial_progress(tmp_path: Path, golden_dataset_dir: Path):
    a, b = _mk_two_folders(tmp_path, golden_dataset_dir)
    db = tmp_path / "out" / "p.mddp"
    ev = threading.Event()
    cfg = DedupConfig(workers=1, stage2_mode="off", use_stage2=False, sqlite_batch_size=1)

    def cb(done: int, total: int) -> None:
        if done >= 1:
            ev.set()

    res = DedupPipeline(cfg).run_multi([a, b], db, excluded_paths=[a / "skipme"], cancel_event=ev, progress_cb=cb)
    assert res.cancelled is True
    assert res.clusters == []
    with SQLiteStorage(db) as st:
        saved = st.count_media_items()
    assert 1 <= saved < 3
    # resume: remaining files get extracted, earlier ones come from cache
    res2 = DedupPipeline(cfg).run_multi([a, b], db, excluded_paths=[a / "skipme"])
    assert res2.cancelled is False
    assert res2.cached_count == saved
    assert len(res2.clusters) == 1


def test_scan_skips_quarantine_folder(tmp_path: Path, golden_dataset_dir: Path):
    from media_dedup.pipeline import scan_media_files

    root = tmp_path / "r"
    (root / "_MediaDedup_Quarantine" / "p").mkdir(parents=True)
    shutil.copy(golden_dataset_dir / "00_reference.mp4", root / "keep.mp4")
    shutil.copy(golden_dataset_dir / "00_reference.mp4", root / "_MediaDedup_Quarantine" / "p" / "q.mp4")
    assert [p.name for p in scan_media_files(root)] == ["keep.mp4"]
