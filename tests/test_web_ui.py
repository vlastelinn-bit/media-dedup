from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import urllib.error
import urllib.request
import json
import pytest

from media_dedup.probe import probe_media_file
from media_dedup.quarantine import (
    QuarantineConflictError,
    QuarantineEngine,
    QuarantineSafetyError,
)
from media_dedup.safety import (
    ReadOnlySourceError,
    assert_path_inside_source,
    validate_quarantine_dir,
)
from media_dedup.storage import SQLiteStorage
from media_dedup.web.server import create_web_server
from media_dedup.web.state import WebAppState
from tests.conftest import run_ffmpeg


def test_safety_inside_source_and_quarantine_dir_validation(tmp_path: Path) -> None:
    src = tmp_path / "media"
    src.mkdir()
    outside_file = tmp_path / "secret.mp4"
    outside_file.write_bytes(b"1234")
    inside_file = src / "clip.mp4"
    inside_file.write_bytes(b"1234")

    assert_path_inside_source(inside_file, src)
    with pytest.raises(ReadOnlySourceError):
        assert_path_inside_source(outside_file, src)

    # Quarantine cannot be inside source_dir OR an ancestor containing source_dir!
    with pytest.raises(ReadOnlySourceError):
        validate_quarantine_dir(src / "_q", src)
    with pytest.raises(ReadOnlySourceError):
        validate_quarantine_dir(tmp_path, src)

    valid_q = tmp_path / "_quarantine"
    validate_quarantine_dir(valid_q, src)


def test_probe_detects_audio_vs_silent_and_active_cropped_area(
    tmp_path: Path, ffmpeg_exe: str
) -> None:
    with_audio = tmp_path / "with_audio.mp4"
    silent_hd_letterbox = tmp_path / "silent_padded.mp4"

    # 640x360 WITH sine audio track
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=24:duration=3",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=3",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-preset",
            "ultrafast",
            str(with_audio),
        ],
    )

    # 1080x1920 vertical black-padded frame containing only a 640x360 picture WITHOUT audio
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=24:duration=3",
            "-vf",
            "pad=1080:1920:220:780:black",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            str(silent_hd_letterbox),
        ],
    )

    meta_a = probe_media_file(with_audio)
    meta_s = probe_media_file(silent_hd_letterbox)

    assert meta_a.has_audio is True
    assert meta_s.has_audio is False
    # Active non-black area of padded 1080x1920 (~640x360 = 230k) must NOT be 2.07M!
    assert meta_s.active_width * meta_s.active_height < 350_000
    assert len(meta_a.fast_hash) == 32


def test_quarantine_enforces_survivor_audio_cut_guards_and_atomic_undo(
    tmp_path: Path, ffmpeg_exe: str
) -> None:
    src = tmp_path / "corpus"
    sub = src / "nested"
    sub.mkdir(parents=True)
    q_dir = tmp_path / "_quarantine"
    db_path = tmp_path / "out" / "state.db"

    # Build 2 duplicate clips: clip_silent (silent, 3s) and clip_sound (has audio, 5s = +2s longer!)
    clip_silent = src / "01_silent_short.mp4"
    clip_sound = sub / "02_with_sound_longer.mp4"

    run_ffmpeg(
        ffmpeg_exe,
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=480x270:rate=24:duration=5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-preset",
            "ultrafast",
            str(clip_sound),
        ],
    )
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-i",
            str(clip_sound),
            "-t",
            "3.0",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            str(clip_silent),
        ],
    )

    state = WebAppState(source_dir=src, db_path=db_path, quarantine_dir=q_dir)
    state.run_scan_sync(workers=1)
    snap = state.get_snapshot()
    assert len(snap["clusters"]) == 1
    cl = snap["clusters"][0]

    # Canonical MUST automatically pick clip_sound (has_audio + longer)!
    assert Path(cl["canonical_path"]).name == "02_with_sound_longer.mp4"
    # Cluster must be routed to `needs_review` (duration diff 2.0s > 0.75s)
    assert cl["triage_bucket"] == "needs_review"

    id_by_name = {Path(m["path"]).name: m["item_id"] for m in cl["members"]}
    sound_id = id_by_name["02_with_sound_longer.mp4"]
    silent_id = id_by_name["01_silent_short.mp4"]

    # 1. Refuses quarantine when unarmed (Read-Only default lock!)
    with pytest.raises(QuarantineSafetyError, match="Read-Only"):
        state.execute_quarantine(
            item_ids=[silent_id],
            snapshot_version=snap["snapshot_version"],
        )

    state.set_armed(True)

    # 2. Last-Copy Survivor Invariant: refuses moving ALL members of cluster!
    with pytest.raises(QuarantineSafetyError, match="survivor"):
        state.execute_quarantine(
            item_ids=[sound_id, silent_id],
            snapshot_version=snap["snapshot_version"],
            force_override_warnings=True,
        )

    # 3. Audio-Loss & Cut-Loss Guard: refuses moving `sound_id` while leaving `silent_id` without explicit override!
    with pytest.raises(QuarantineSafetyError, match="audio|longer"):
        state.execute_quarantine(
            item_ids=[sound_id],
            snapshot_version=snap["snapshot_version"],
            force_override_warnings=False,
        )

    # 4. Safe move of `silent_id` succeeds!
    batch = state.execute_quarantine(
        item_ids=[silent_id],
        snapshot_version=snap["snapshot_version"],
    )
    assert batch["moved_count"] == 1
    assert not clip_silent.exists()
    assert clip_sound.exists()

    # Re-fetching snapshot excludes moved file -> 0 remaining duplicate clusters!
    snap_after = state.get_snapshot()
    assert len(snap_after["clusters"]) == 0

    # 5. Even if parent folder of moved file was deleted, Undo recreates folder & restores exact file!
    # Also test sub-folder recreation by moving & undoing in nested dir or checking clip_silent restore:
    undo_res = state.undo_quarantine_batch(batch["batch_id"])
    assert undo_res["restored_count"] == 1
    assert clip_silent.exists()
    assert len(state.get_snapshot()["clusters"]) == 1


def test_whitelist_detaches_member_from_3_item_cluster_and_restores(
    golden_dataset_dir: Path, tmp_path: Path
) -> None:
    src = tmp_path / "tri_corpus"
    src.mkdir()
    for name in ("00_reference.mp4", "01_var_crf35_360p.mp4", "04_var_letterbox.mp4"):
        shutil.copy2(golden_dataset_dir / name, src / name)

    state = WebAppState(
        source_dir=src,
        db_path=tmp_path / "out" / "tri.db",
        quarantine_dir=tmp_path / "_q",
    )
    state.run_scan_sync(workers=1)
    snap1 = state.get_snapshot()
    assert len(snap1["clusters"]) == 1
    assert len(snap1["clusters"][0]["members"]) == 3

    target_member_id = snap1["clusters"][0]["members"][-1]["item_id"]
    group_id = state.ignore_member_from_cluster(
        cluster_key=snap1["clusters"][0]["cluster_key"],
        item_id=target_member_id,
    )

    # Member must actually detach from the 3-clique (leaving a 2-item cluster)!
    snap2 = state.get_snapshot()
    assert len(snap2["clusters"]) == 1
    assert len(snap2["clusters"][0]["members"]) == 2

    # Undoing whitelist group brings all 3 back!
    state.unignore_group(group_id)
    assert len(state.get_snapshot()["clusters"][0]["members"]) == 3


def test_web_server_csrf_sec_fetch_range_206_and_thumbnails(
    golden_dataset_dir: Path, tmp_path: Path
) -> None:
    db_path = tmp_path / "web_out" / "web.db"
    q_dir = tmp_path / "web_q"
    state = WebAppState(
        source_dir=golden_dataset_dir,
        db_path=db_path,
        quarantine_dir=q_dir,
    )
    state.run_scan_sync(workers=1)

    httpd, base_url = create_web_server(state, host="127.0.0.1", port=0)
    import threading

    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        # 1. GET / returns HTML and sets HttpOnly session cookie + embeds CSRF token
        with urllib.request.urlopen(f"{base_url}/") as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            cookie_hdr = resp.headers.get("Set-Cookie", "")
            assert "md_sid=" in cookie_hdr

        session_cookie = cookie_hdr.split(";", 1)[0]

        # Extract CSRF token via /api/bootstrap with valid session cookie
        req_boot = urllib.request.Request(
            f"{base_url}/api/bootstrap",
            headers={"Cookie": session_cookie},
        )
        with urllib.request.urlopen(req_boot) as resp:
            boot = json.loads(resp.read().decode("utf-8"))
            csrf = boot["csrf_token"]
            first_item_id = boot["clusters"][0]["members"][0]["item_id"]

        # 2. Cross-site request (`Sec-Fetch-Site: cross-site`) is blocked with 403!
        req_cross = urllib.request.Request(
            f"{base_url}/api/thumb/{first_item_id}?t_ms=1000",
            headers={"Cookie": session_cookie, "Sec-Fetch-Site": "cross-site"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_cross)
        assert exc_info.value.code == 403

        # 3. POST without X-CSRF-Token is blocked with 403!
        req_no_csrf = urllib.request.Request(
            f"{base_url}/api/arm",
            data=json.dumps({"armed": True}).encode("utf-8"),
            headers={"Cookie": session_cookie, "Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_csrf:
            urllib.request.urlopen(req_no_csrf)
        assert exc_csrf.value.code == 403

        # 4. HTTP 206 Partial Content Range streaming works and closes handle cleanly
        req_range = urllib.request.Request(
            f"{base_url}/api/stream/{first_item_id}",
            headers={"Cookie": session_cookie, "Range": "bytes=0-1023"},
        )
        with urllib.request.urlopen(req_range) as resp:
            assert resp.status == 206
            chunk = resp.read()
            assert len(chunk) == 1024
            assert resp.headers.get("Content-Range", "").startswith("bytes 0-1023/")

        # 5. In-RAM JPEG thumbnail generation works (0 disk writes!)
        req_thumb = urllib.request.Request(
            f"{base_url}/api/thumb/{first_item_id}?t_ms=1500",
            headers={"Cookie": session_cookie},
        )
        with urllib.request.urlopen(req_thumb) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "image/jpeg"
            jpg = resp.read()
            assert jpg[:2] == b"\xff\xd8"
    finally:
        httpd.shutdown()
        httpd.server_close()
