from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from media_dedup.models import MediaItem, MediaStatus, MediaType
from media_dedup.projects import ProjectManager, ProjectQuarantineNotEmptyError
from media_dedup.storage import SQLiteStorage


def _item(path: Path, h: int = 7) -> MediaItem:
    return MediaItem(
        path=str(path),
        media_type=MediaType.VIDEO,
        size=10,
        mtime_ns=5,
        duration_sec=4.0,
        status=MediaStatus.OK,
        timestamps=np.array([0.0, 0.5], dtype=np.float32),
        hashes=np.array([h, h + 1], dtype=np.uint64),
    )


def _mk(tmp_path: Path):
    a = tmp_path / "A"
    b = tmp_path / "B"
    a.mkdir()
    b.mkdir()
    pm = ProjectManager(tmp_path / "projects")
    return pm, a, b


def test_create_two_folder_project(tmp_path: Path):
    pm, a, b = _mk(tmp_path)
    s = pm.create_project("Две папки", [a, b])
    assert s.name == "Две папки"
    assert s.roots == [str(a.resolve()), str(b.resolve())]
    assert s.offline_roots == []
    assert Path(s.mddp_path).suffix == ".mddp"
    assert [p.project_id for p in pm.list_projects()] == [s.project_id]
    with pytest.raises(ValueError):
        pm.create_project("x", [])


def test_draft_roundtrip_and_single_file(tmp_path: Path):
    pm, a, _ = _mk(tmp_path)
    s = pm.create_project("p", [a])
    st = pm.open_storage(s.project_id)
    draft = {"stagedIds": [1, 2], "activeTab": "needs_review", "selectedClusterKey": "k1"}
    st.save_ui_draft(draft)
    st.upsert_items([_item(a / "x.mp4")])
    st.checkpoint_and_close()
    mddp = Path(s.mddp_path)
    assert not Path(str(mddp) + "-wal").exists() or Path(str(mddp) + "-wal").stat().st_size == 0
    st2 = pm.open_storage(s.project_id)
    assert st2.load_ui_draft() == draft
    assert st2.count_media_items() == 1
    st2.checkpoint_and_close()


def test_application_id_set(tmp_path: Path):
    import sqlite3

    pm, a, _ = _mk(tmp_path)
    s = pm.create_project("p", [a])
    con = sqlite3.connect(s.mddp_path)
    assert con.execute("PRAGMA application_id").fetchone()[0] == 0x4D444450
    con.close()


def test_offline_root_detected_and_rebind_keeps_hashes(tmp_path: Path):
    pm, a, b = _mk(tmp_path)
    s = pm.create_project("p", [a, b])
    st = pm.open_storage(s.project_id)
    old_file = a / "x.mp4"
    other = b / "y.mp4"
    st.upsert_items([_item(old_file, 100), _item(other, 200)])
    st.save_stage2_cosine(str(old_file), 5, str(other), 5, 0.5, 0.9)
    st.add_ignored_pairs([("k", "g", str(old_file), str(other), "t", "")])
    st.set_canonical_override("c", str(old_file), "t")
    st.checkpoint_and_close()

    moved = tmp_path / "A_moved"
    a.rename(moved)
    s2 = pm.get_summary(s.project_id)
    assert s2.offline_roots == [str(a.resolve())]
    assert s2.total_indexed == 2

    s3 = pm.rebind_project_root(s.project_id, str(a.resolve()), str(moved))
    assert s3.offline_roots == []
    st = pm.open_storage(s.project_id)
    m = st.load_all_map()
    new_file = str((moved / "x.mp4").resolve())
    assert new_file in m
    assert str(old_file.resolve()) not in m
    assert m[new_file].hashes.tolist() == [100, 101]
    assert str(other) in m  # untouched root
    keys = list(st.load_all_stage2_map())
    assert len(keys) == 1
    assert {keys[0][0], keys[0][2]} == {new_file, str(other)}
    assert keys[0][0] < keys[0][2]
    assert st.load_canonical_overrides() == {"c": new_file}
    assert st.list_ignored_pairs()[0]["path_a"] == new_file
    st.checkpoint_and_close()


def test_rebind_missing_new_root_rejected(tmp_path: Path):
    pm, a, _ = _mk(tmp_path)
    s = pm.create_project("p", [a])
    with pytest.raises(FileNotFoundError):
        pm.rebind_project_root(s.project_id, str(a), str(tmp_path / "nope"))


def test_delete_blocked_by_active_quarantine(tmp_path: Path):
    pm, a, _ = _mk(tmp_path)
    s = pm.create_project("p", [a])
    st = pm.open_storage(s.project_id)
    st.create_pending_quarantine_batch(
        "b1", "t", str(tmp_path / "q"), [("c", 1, str(a / "x"), str(tmp_path / "q" / "x"), "sv", 1, 1, "h")]
    )
    st.update_quarantine_item_status("b1", 1, "moved")
    st.checkpoint_and_close()
    with pytest.raises(ProjectQuarantineNotEmptyError) as ei:
        pm.delete_project(s.project_id)
    assert ei.value.remaining == 1
    assert Path(s.mddp_path).exists()
    pm.delete_project(s.project_id, force=True)
    assert not Path(s.mddp_path).exists()
    assert pm.list_projects() == []


def test_delete_plain_project(tmp_path: Path):
    pm, a, _ = _mk(tmp_path)
    s = pm.create_project("p", [a])
    pm.delete_project(s.project_id)
    assert not Path(s.mddp_path).exists()


def test_action_history_lifo(tmp_path: Path):
    pm, a, _ = _mk(tmp_path)
    s = pm.create_project("p", [a])
    st = pm.open_storage(s.project_id)
    ids = [st.append_action_history(t, t, {"n": i}) for i, t in enumerate(["quarantine_move", "whitelist_add", "set_canonical"])]
    assert ids == sorted(ids)
    st.mark_history_undone(ids[-1])
    h = st.list_action_history()
    assert [x["action_type"] for x in h] == ["quarantine_move", "whitelist_add", "set_canonical"]
    assert [x["undone"] for x in h] == [False, False, True]
    assert h[1]["payload"] == {"n": 1}
    st.checkpoint_and_close()


def test_import_legacy_sqlite(tmp_path: Path):
    pm, a, _ = _mk(tmp_path)
    legacy = tmp_path / "legacy.db"
    ls = SQLiteStorage(legacy)
    ls.upsert_items([_item(a / "x.mp4", 42)])
    ls.close()
    before = legacy.read_bytes()
    s = pm.import_legacy_sqlite(legacy, "Legacy", a)
    assert s.total_indexed == 1
    assert s.roots == [str(a.resolve())]
    assert legacy.read_bytes() == before
    st = pm.open_storage(s.project_id)
    assert next(iter(st.load_all_map().values())).hashes.tolist() == [42, 43]
    st.checkpoint_and_close()


def test_list_projects_skips_corrupt_file(tmp_path: Path):
    pm, a, _ = _mk(tmp_path)
    pm.create_project("ok", [a])
    (pm.projects_dir / "junk.mddp").write_bytes(b"not sqlite at all" * 10)
    assert len(pm.list_projects()) == 1
