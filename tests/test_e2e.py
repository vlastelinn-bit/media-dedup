from pathlib import Path
import json
import shutil

from media_dedup.cli import main as cli_main
from media_dedup.models import MatchResult, MediaItem, MediaType
from media_dedup.pipeline import DedupConfig, DedupPipeline, cluster_matches


def test_golden_e2e_clusters_all_4_variations_without_false_positives(
    golden_dataset_dir: Path,
    tmp_path: Path,
) -> None:
    """
    ARCHITECTURE.md Section 6 Golden E2E Test:
    - 1 reference video (10s) + 4 variations (CRF35 360p, -ss 1.5s shift, 4s trim, letterbox)
    - 2 completely distinct videos
    - Plus verify dot-prefixed video and 0-byte corrupt file resilience in a copy dir.
    """
    work_media = tmp_path / "media_corpus"
    shutil.copytree(golden_dataset_dir, work_media)

    # Add a 0-byte corrupt file to ensure multiprocessing worker handles it cleanly
    (work_media / "99_corrupt_empty.mp4").write_bytes(b"")

    before_snapshot = sorted(
        (p.name, p.stat().st_size) for p in work_media.iterdir()
    )

    db_path = tmp_path / "out" / "dedup_cache.db"
    cfg = DedupConfig(
        target_fps=2.0,
        max_hamming=12,
        workers=2,
        use_stage2=True,
        stage2_mode="all",
    )
    pipeline = DedupPipeline(config=cfg)
    result = pipeline.run(source_dir=work_media, db_path=db_path)

    # Source directory must remain 100% untouched (strict read-only guarantee)
    after_snapshot = sorted(
        (p.name, p.stat().st_size) for p in work_media.iterdir()
    )
    assert before_snapshot == after_snapshot

    assert result.total_scanned == 8
    assert result.corrupt_count == 1
    assert len(result.clusters) == 1

    cluster = result.clusters[0]
    member_names = {Path(p).name for p in cluster.member_paths}
    expected_cluster = {
        "00_reference.mp4",
        "01_var_crf35_360p.mp4",
        "02_var_shift_1_5s.mp4",
        "03_var_trim_4s.mp4",
        "04_var_letterbox.mp4",
    }
    assert member_names == expected_cluster
    assert "10_distinct_mandelbrot.mp4" not in member_names
    assert "11_distinct_rgbtest.mp4" not in member_names

    # Second run must hit SQLite cache (0 newly extracted files)
    result_cached = pipeline.run(source_dir=work_media, db_path=db_path)
    assert result_cached.newly_extracted == 0
    assert result_cached.cached_count == 8
    assert len(result_cached.clusters) == 1


def test_cluster_matches_prevents_compilation_from_merging_disjoint_subclips() -> None:
    # 180s compilation + two unrelated 5s memes at t=10..15s and t=100..105s
    comp = MediaItem(
        item_id=1,
        path="/v/compilation.mp4",
        media_type=MediaType.VIDEO,
        size=30_000_000,
        mtime_ns=1,
        duration_sec=180.0,
    )
    meme_a = MediaItem(
        item_id=2,
        path="/v/meme_a.mp4",
        media_type=MediaType.VIDEO,
        size=1_000_000,
        mtime_ns=1,
        duration_sec=5.0,
    )
    meme_b = MediaItem(
        item_id=3,
        path="/v/meme_b.mp4",
        media_type=MediaType.VIDEO,
        size=1_000_000,
        mtime_ns=1,
        duration_sec=5.0,
    )
    matches = [
        MatchResult(
            item_a_id=1,
            item_b_id=2,
            path_a=comp.path,
            path_b=meme_a.path,
            offset_sec=10.0,
            stage1_score=0.95,
            matched_frames=10,
            overlap_frames=10,
            mean_hamming=2.0,
            final_confidence=0.95,
            is_subclip=True,
        ),
        MatchResult(
            item_a_id=1,
            item_b_id=3,
            path_a=comp.path,
            path_b=meme_b.path,
            offset_sec=100.0,
            stage1_score=0.95,
            matched_frames=10,
            overlap_frames=10,
            mean_hamming=2.0,
            final_confidence=0.95,
            is_subclip=True,
        ),
    ]
    clusters = cluster_matches({1: comp, 2: meme_a, 3: meme_b}, matches)
    # meme_a and meme_b must NEVER end up in the same cluster
    for c in clusters:
        assert not ({2, 3}.issubset(set(c.member_ids)))


def test_cli_dedup_writes_json_and_markdown_reports(
    golden_dataset_dir: Path,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cli_out" / "cache.db"
    json_report = tmp_path / "cli_out" / "report.json"
    md_report = tmp_path / "cli_out" / "report.md"

    rc = cli_main(
        [
            "dedup",
            str(golden_dataset_dir),
            "--db",
            str(db_path),
            "--report-json",
            str(json_report),
            "--report-md",
            str(md_report),
            "--workers",
            "1",
        ]
    )
    assert rc == 0
    assert json_report.exists()
    assert md_report.exists()

    payload = json.loads(json_report.read_text(encoding="utf-8"))
    assert payload["summary"]["clusters_count"] == 1
    assert len(payload["clusters"][0]["members"]) == 5
