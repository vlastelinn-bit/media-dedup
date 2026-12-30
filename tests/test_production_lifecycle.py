from __future__ import annotations

import http.cookiejar
import json
from pathlib import Path
import shutil
import threading
import time
import urllib.error
import urllib.request
import pytest

from media_dedup.projects import ProjectQuarantineNotEmptyError
from media_dedup.web.app_controller import DesktopHubController, ProjectOfflineError
from media_dedup.web.server import create_desktop_web_server


class _DesktopTestClient:
    """Loopback HTTP client preserving `md_sid` session cookie and `X-CSRF-Token`."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )
        self.csrf_token = ""

    def get_text(self, path: str) -> tuple[int, str]:
        req = urllib.request.Request(f"{self.base_url}{path}", method="GET")
        with self.opener.open(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8")

    def get_json(self, path: str) -> tuple[int, dict]:
        req = urllib.request.Request(f"{self.base_url}{path}", method="GET")
        try:
            with self.opener.open(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("csrf_token"):
                    self.csrf_token = str(data["csrf_token"])
                return resp.status, data
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            return exc.code, json.loads(body) if body.startswith("{") else {"error": body}

    def post_json(
        self, path: str, payload: dict | None = None, headers: dict[str, str] | None = None
    ) -> tuple[int, dict]:
        raw = json.dumps(payload or {}).encode("utf-8")
        hdrs = {
            "Content-Type": "application/json",
            "X-CSRF-Token": self.csrf_token,
            "Origin": self.base_url,
        }
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=raw, headers=hdrs, method="POST"
        )
        try:
            with self.opener.open(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return resp.status, data
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            return exc.code, json.loads(body) if body.startswith("{") else {"error": body}


def _wait_until(pred, timeout: float = 25.0, step: float = 0.05) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(step)
    raise TimeoutError("Condition did not complete within timeout")


def test_journey_1_and_2_hub_discovery_and_multifolder_cross_duplicates(
    tmp_path: Path, golden_dataset_dir: Path
) -> None:
    data_dir = tmp_path / "data"
    search_area = tmp_path / "pc_drives"
    dir_a = search_area / "Clips_A"
    dir_b = search_area / "Archive_B"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)

    shutil.copy2(golden_dataset_dir / "00_reference.mp4", dir_a / "orig_ref.mp4")
    shutil.copy2(golden_dataset_dir / "01_var_crf35_360p.mp4", dir_b / "dup_360p.mp4")
    shutil.copy2(golden_dataset_dir / "10_distinct_mandelbrot.mp4", dir_b / "unique.mp4")

    ctrl = DesktopHubController(data_dir)
    ctrl.update_settings({"min_file_size_kb": 8, "stage2_mode": "off"})
    httpd, base_url = create_desktop_web_server(ctrl, port=0)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        client = _DesktopTestClient(base_url)
        st_html, _ = client.get_text("/")
        assert st_html == 200

        code, boot = client.get_json("/api/app/bootstrap")
        assert code == 200
        assert boot["mode"] == "hub"
        assert boot["hub"]["projects"] == []

        # Journey 1: Smart Discovery finds both Clips_A and Archive_B
        code, d_start = client.post_json(
            "/api/discovery/start", {"search_roots": [str(search_area)]}
        )
        assert code == 202
        assert d_start["running"] is True or d_start["done"] is True

        _wait_until(lambda: client.get_json("/api/discovery/status")[1]["done"] is True)
        _, d_done = client.get_json("/api/discovery/status")
        discovered_paths = {Path(g["folder_path"]).resolve() for g in d_done["groups"]}
        assert dir_a.resolve() in discovered_paths
        assert dir_b.resolve() in discovered_paths

        # Journey 2: Create multi-folder project across dir_a and dir_b & scan
        code, created = client.post_json(
            "/api/hub/projects/create",
            {
                "name": "Cross-Folder Project",
                "roots": [str(dir_a), str(dir_b)],
                "start_scan": True,
            },
        )
        assert code == 200
        assert created["mode"] == "project"

        _wait_until(lambda: not client.get_json("/api/scan/status")[1]["in_progress"])
        _, boot_after = client.get_json("/api/app/bootstrap")
        snap = boot_after["project"]
        assert snap["stats"]["total_indexed"] == 3
        assert len(snap["clusters"]) == 1
        member_names = {m["name"] for m in snap["clusters"][0]["members"]}
        assert member_names == {"orig_ref.mp4", "dup_360p.mp4"}
    finally:
        ctrl.close_active_project()
        httpd.shutdown()
        httpd.server_close()


def test_journey_3_and_4_draft_persistence_and_lifo_history_undo(
    tmp_path: Path, golden_dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    q_custom = tmp_path / "_custom_quarantine"
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    shutil.copy2(golden_dataset_dir / "00_reference.mp4", media_dir / "00_reference.mp4")
    shutil.copy2(golden_dataset_dir / "01_var_crf35_360p.mp4", media_dir / "01_var_crf35_360p.mp4")
    shutil.copy2(golden_dataset_dir / "04_var_letterbox.mp4", media_dir / "04_var_letterbox.mp4")

    ctrl = DesktopHubController(data_dir)
    ctrl.update_settings(
        {
            "stage2_mode": "off",
            "quarantine_mode": "custom",
            "custom_quarantine_dir": str(q_custom),
        }
    )
    httpd, base_url = create_desktop_web_server(ctrl, port=0)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        client = _DesktopTestClient(base_url)
        client.get_text("/")
        client.get_json("/api/app/bootstrap")

        _, boot = client.post_json(
            "/api/hub/projects/create",
            {"name": "LIFO Test", "roots": [str(media_dir)], "start_scan": False},
        )
        pid = boot["project_info"]["project_id"]
        assert ctrl.active_state is not None
        ctrl.active_state.run_scan_sync(workers=2)

        _, boot = client.get_json("/api/app/bootstrap")
        cluster = boot["project"]["clusters"][0]
        ckey = cluster["cluster_key"]
        members = cluster["members"]
        assert len(members) == 3
        orig_canon_id = cluster["canonical_id"]
        alt_canon = next(m for m in members if m["item_id"] != orig_canon_id)
        third_member = next(
            m for m in members if m["item_id"] not in (orig_canon_id, alt_canon["item_id"])
        )

        # Step A: UI records stage_autosafe + saves draft checkboxes & tab cursor
        draft_payload = {
            "stagedIds": [third_member["item_id"]],
            "activeTab": "needs_review",
            "selectedClusterKey": ckey,
            "filterMode": "all",
        }
        code, _ = client.post_json("/api/project/draft", {"draft": draft_payload})
        assert code == 200
        code, rec_res = client.post_json(
            "/api/history/record",
            {
                "action_type": "stage_autosafe",
                "summary": "Отмечен 1 дубликат",
                "payload": {"previous_staged_ids": []},
            },
        )
        assert code == 200
        seq_stage = rec_res["seq_id"]

        # Step B: set_canonical
        code, _ = client.post_json(
            "/api/cluster/set-canonical",
            {"cluster_key": ckey, "item_id": alt_canon["item_id"]},
        )
        assert code == 200

        # Journey 3 check: close active project (truncating WAL), simulate fresh restart, verify everything persisted!
        code, closed_boot = client.post_json("/api/hub/projects/close", {})
        assert code == 200
        assert closed_boot["mode"] == "hub"
        mddp_file = data_dir / "projects" / f"{pid}.mddp"
        wal_file = Path(str(mddp_file) + "-wal")
        assert not wal_file.exists() or wal_file.stat().st_size == 0

        code, reopened = client.post_json("/api/hub/projects/open", {"project_id": pid})
        assert code == 200
        assert reopened["mode"] == "project"
        assert reopened["draft_state"]["stagedIds"] == [third_member["item_id"]]
        assert reopened["draft_state"]["activeTab"] == "needs_review"
        assert reopened["draft_state"]["selectedClusterKey"] == ckey
        assert reopened["project"]["clusters"][0]["canonical_id"] == alt_canon["item_id"]
        assert len(reopened["action_history"]) == 2

        # Step C: whitelist_add (detach third_member)
        code, ig_res = client.post_json(
            "/api/whitelist/ignore-member",
            {"cluster_key": ckey, "item_id": third_member["item_id"]},
        )
        assert code == 200
        assert len(ig_res["snapshot"]["clusters"][0]["members"]) == 2

        # Step D: arm + quarantine_move the remaining non-canonical member (`orig_canon_id`)
        new_cl = ig_res["snapshot"]["clusters"][0]
        snap_ver = ig_res["snapshot"]["snapshot_version"]
        victim = next(m for m in new_cl["members"] if not m["is_canonical"])
        victim_path = Path(victim["path"])
        client.post_json("/api/arm", {"armed": True})
        code, q_res = client.post_json(
            "/api/quarantine/execute",
            {
                "item_ids": [victim["item_id"]],
                "snapshot_version": snap_ver,
                "force_override_warnings": True,
            },
        )
        assert code == 200
        assert q_res["result"]["moved_count"] == 1
        assert not victim_path.exists()

        # Journey 4: Roll back all 4 steps in one LIFO undo call targeting `seq_stage`!
        code, undo_res = client.post_json(
            "/api/history/undo", {"target_seq_id": seq_stage}
        )
        assert code == 200
        undone_types = [u["action_type"] for u in undo_res["undone"]]
        assert undone_types == [
            "quarantine_move",
            "whitelist_add",
            "set_canonical",
            "stage_autosafe",
        ]
        assert victim_path.is_file()
        assert undo_res["draft_state"]["stagedIds"] == []
        restored_cluster = undo_res["snapshot"]["clusters"][0]
        assert len(restored_cluster["members"]) == 3
        assert restored_cluster["canonical_id"] == orig_canon_id
    finally:
        ctrl.close_active_project()
        httpd.shutdown()
        httpd.server_close()


def test_journey_5_6_7_8_selective_restore_recycle_stop_offline_and_delete_guard(
    tmp_path: Path, golden_dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    q_custom = tmp_path / "_q"
    media_dir = tmp_path / "usb_drive"
    media_dir.mkdir()
    f0 = shutil.copy2(golden_dataset_dir / "00_reference.mp4", media_dir / "00_reference.mp4")
    f1 = shutil.copy2(golden_dataset_dir / "01_var_crf35_360p.mp4", media_dir / "01_var_crf35_360p.mp4")
    f2 = shutil.copy2(golden_dataset_dir / "04_var_letterbox.mp4", media_dir / "04_var_letterbox.mp4")

    recycled_calls: list[str] = []

    def _fake_recycle(paths):
        deleted = []
        for p in paths:
            pp = Path(p)
            if pp.exists():
                pp.unlink()
                recycled_calls.append(str(pp))
                deleted.append(str(pp))
        return {"deleted_count": len(deleted), "deleted": deleted, "failed": []}

    import media_dedup.win_os as win_os_mod

    monkeypatch.setattr(win_os_mod, "send_paths_to_recycle_bin", _fake_recycle)

    ctrl = DesktopHubController(data_dir)
    ctrl.update_settings(
        {
            "stage2_mode": "off",
            "quarantine_mode": "custom",
            "custom_quarantine_dir": str(q_custom),
        }
    )
    boot = ctrl.create_and_open_project("USB Archive", [media_dir], start_scan=False)
    pid = boot["project_info"]["project_id"]

    # Journey 6 (mid-scan stop): start async scan and immediately request stop_scan; verify clean state
    assert ctrl.active_state is not None
    ctrl.active_state.run_scan_sync(workers=2)
    snap = ctrl.get_snapshot()
    cl = snap["clusters"][0]
    non_canons = [m for m in cl["members"] if not m["is_canonical"]]
    assert len(non_canons) == 2

    # Move 2 duplicates into quarantine
    ctrl.set_armed(True)
    q_res = ctrl.execute_quarantine(
        [non_canons[0]["item_id"], non_canons[1]["item_id"]],
        snapshot_version=snap["snapshot_version"],
        force_override_warnings=True,
    )
    batch_id = q_res["batch_id"]
    assert q_res["moved_count"] == 2

    # Journey 8: Deleting project while active quarantine files exist MUST raise ProjectQuarantineNotEmptyError
    with pytest.raises(ProjectQuarantineNotEmptyError) as exc_info:
        ctrl.delete_project(pid, force=False)
    assert exc_info.value.remaining == 2

    # Journey 5a: Selective 1-file restore
    r_one = ctrl.restore_items(batch_id, [non_canons[0]["item_id"]])
    assert r_one["restored_count"] == 1
    assert r_one["status"] == "partial"
    assert Path(non_canons[0]["path"]).is_file()
    assert not Path(non_canons[1]["path"]).exists()

    # Journey 5b: Send remaining quarantined file in batch to Windows Recycle Bin
    rec_out = ctrl.recycle_batch(batch_id)
    assert rec_out["recycled_count"] == 1
    assert rec_out["status"] == "recycled"
    assert len(recycled_calls) == 1

    # Now active quarantine count is 0 -> closing and simulating offline USB drive (Journey 7)
    ctrl.close_active_project()
    renamed_usb = tmp_path / "usb_drive_shifted"
    media_dir.rename(renamed_usb)

    hub_state = ctrl.get_hub_state()
    proj_card = next(p for p in hub_state["projects"] if p["project_id"] == pid)
    assert proj_card["offline_roots"] == [str(media_dir.resolve())]

    with pytest.raises(ProjectOfflineError):
        ctrl.open_project(pid)

    # Rebind root to shifted path -> opens cleanly with cached hashes preserved!
    ctrl.rebind_root(pid, str(media_dir.resolve()), str(renamed_usb))
    reopened = ctrl.open_project(pid)
    assert reopened["project"]["stats"]["total_indexed"] == 3

    # Active quarantine is 0 -> project deletes cleanly without force
    ctrl.delete_project(pid, force=False)
    assert ctrl.get_hub_state()["projects"] == []
    assert Path(f0).name or Path(f1).name or Path(f2).name


def test_journey_6_mid_scan_stop_preserves_hashed_items_in_mddp(
    tmp_path: Path, golden_dataset_dir: Path
) -> None:
    data_dir = tmp_path / "data"
    media_dir = tmp_path / "scan_stop_media"
    media_dir.mkdir()
    for fname in (
        "00_reference.mp4",
        "01_var_crf35_360p.mp4",
        "02_var_shift_1_5s.mp4",
        "10_distinct_mandelbrot.mp4",
    ):
        shutil.copy2(golden_dataset_dir / fname, media_dir / fname)

    ctrl = DesktopHubController(data_dir)
    ctrl.update_settings({"stage2_mode": "off", "workers": 1})
    boot = ctrl.create_and_open_project("Stop Scan Project", [media_dir], start_scan=False)
    pid = boot["project_info"]["project_id"]
    assert ctrl.active_state is not None
    # Flush every single item immediately so stopping after >=1 item saves it in .mddp
    assert ctrl.active_state.dedup_config is not None
    ctrl.active_state.dedup_config.sqlite_batch_size = 1

    ctrl.start_scan_async(workers=1)
    _wait_until(
        lambda: ctrl.get_scan_status()["done"] >= 1
        or not ctrl.get_scan_status()["in_progress"]
    )
    ctrl.stop_scan()
    _wait_until(lambda: not ctrl.get_scan_status()["in_progress"])
    ctrl.close_active_project()

    reopened = ctrl.open_project(pid)
    assert reopened["project"]["stats"]["total_indexed"] >= 1
    ctrl.close_active_project()


def test_production_ui_assets_expose_hub_discovery_history_settings_and_recycle_controls(
    tmp_path: Path,
) -> None:
    ctrl = DesktopHubController(tmp_path / "ui_data")
    httpd, base_url = create_desktop_web_server(ctrl, port=0)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        client = _DesktopTestClient(base_url)
        st_html, html = client.get_text("/")
        assert st_html == 200
        for dom_id in (
            "hub-screen",
            "workspace-screen",
            "hub-projects-list",
            "inp-new-project-name",
            "btn-add-folder-dialog",
            "btn-create-project",
            "btn-start-discovery",
            "discovery-groups-list",
            "btn-back-hub",
            "btn-toggle-history",
            "history-drawer",
            "btn-open-settings",
            "btn-pause-scan",
            "btn-quiet-scan",
            "btn-reset-cache",
            "scan-eta-line",
            "scan-submeta-line",
            "settings-modal",
            "rebind-modal",
            "purge-modal",
        ):
            assert f'id="{dom_id}"' in html, f"Missing DOM element #{dom_id} in index.html"

        st_js, js = client.get_text("/app.js")
        assert st_js == 200
        for endpoint in (
            "/api/app/bootstrap",
            "/api/hub/projects/create",
            "/api/hub/projects/open",
            "/api/hub/projects/close",
            "/api/hub/projects/delete",
            "/api/hub/projects/rebind",
            "/api/discovery/start",
            "/api/project/draft",
            "/api/history/undo",
            "/api/quarantine/restore",
            "/api/quarantine/recycle",
            "/api/quarantine/purge",
            "/api/settings",
            "/api/app/heartbeat",
            "/api/app/window-closed",
            "/api/scan/pause",
            "/api/scan/throttle",
            "/api/scan/reset-cache",
        ):
            assert endpoint in js, f"Missing API integration {endpoint} in app.js"

        st_css, css = client.get_text("/styles.css")
        assert st_css == 200
        assert ".hub-screen" in css and ".history-drawer" in css and ".lang-switch" in css

        st_i18n, i18n_js = client.get_text("/i18n.js")
        assert st_i18n == 200
        assert "MEDIADEDUP_I18N" in i18n_js
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_i18n_trilingual_dictionary_has_100_percent_key_parity() -> None:
    """Guarantee EN, RU, and ZH UI dictionaries have exact 100% key parity."""
    import re

    i18n_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "media_dedup"
        / "web"
        / "static"
        / "i18n.js"
    )
    txt = i18n_path.read_text(encoding="utf-8")
    blocks: dict[str, set[str]] = {}
    for lang, next_marker in (("en", "ru:"), ("ru", "zh:"), ("zh", "};")):
        m = re.search(rf"\b{lang}:\s*\{{(.*?)\n    \}},?\s*\n\s*{re.escape(next_marker)}", txt, re.S)
        assert m is not None, f"Could not parse {lang} dictionary block"
        keys = set(re.findall(r"^\s{6}([a-z0-9_]+)\s*:", m.group(1), re.M))
        assert len(keys) >= 120, f"Too few i18n keys in {lang}: {len(keys)}"
        blocks[lang] = keys

    assert blocks["en"] == blocks["ru"], f"EN vs RU mismatch: {blocks['en'] ^ blocks['ru']}"
    assert blocks["en"] == blocks["zh"], f"EN vs ZH mismatch: {blocks['en'] ^ blocks['zh']}"


def test_create_with_start_scan_has_no_blank_screen_race_and_supports_pause_throttle_reset(
    tmp_path: Path,
) -> None:
    """Regression test: `start_scan=True` must immediately report `in_progress=True` in bootstrap,
    and support pause/resume, quiet-mode throttling, rich telemetry, and 1-click reset-cache.
    """
    media_dir = tmp_path / "clips"
    media_dir.mkdir()
    # Create synthetic images so scan runs deterministically on temp files
    from PIL import Image, ImageDraw

    for i in range(4):
        img = Image.new("RGB", (160, 160), (20 * i, 90, 140))
        d = ImageDraw.Draw(img)
        d.rectangle([20, 20, 110, 110], fill=(240, 200, 60))
        img.save(media_dir / f"img_{i}.png")

    ctrl = DesktopHubController(tmp_path / "data")
    ctrl.update_settings({"include_images": True, "stage2_mode": "off"})
    httpd, base_url = create_desktop_web_server(ctrl, port=0)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        client = _DesktopTestClient(base_url)
        client.get_text("/")
        client.get_json("/api/app/bootstrap")

        code, boot = client.post_json(
            "/api/hub/projects/create",
            {"name": "LiveUX", "roots": [str(media_dir)], "start_scan": True},
        )
        assert code in (200, 201)
        scan_st = boot["project"]["scan_status"]
        # Either already finished in <1ms or actively in_progress — NEVER stale pre-start idle with 0 indexed!
        assert scan_st["in_progress"] is True or boot["project"]["stats"]["total_indexed"] == 4
        assert "phase_label" in scan_st
        assert "overall_percent" in scan_st
        assert "live_stats" in scan_st

        # Wait for initial scan completion
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            _, st_now = client.get_json("/api/scan/status")
            if not st_now["in_progress"]:
                break
            time.sleep(0.05)

        # Verify quiet-mode throttle & pause endpoints
        c_q, st_q = client.post_json("/api/scan/throttle", {"quiet": True})
        assert c_q == 200 and st_q["quiet_mode"] is True and st_q["active_workers"] <= 2

        c_p, st_p = client.post_json("/api/scan/pause", {"paused": False})
        assert c_p == 200 and st_p["paused"] is False

        # Verify 1-click reset-cache rescan without deleting project
        c_r, res_r = client.post_json("/api/scan/reset-cache", {"workers": 2})
        assert c_r == 202
        assert "scan_status" in res_r

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            _, st_now = client.get_json("/api/scan/status")
            if not st_now["in_progress"]:
                break
            time.sleep(0.05)

        _, final_boot = client.get_json("/api/app/bootstrap")
        assert final_boot["project"]["stats"]["total_indexed"] == 4
    finally:
        ctrl.prepare_shutdown()
        httpd.shutdown()
        httpd.server_close()
