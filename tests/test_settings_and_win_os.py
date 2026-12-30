from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

from media_dedup.safety import (
    ReadOnlySourceError,
    assert_path_inside_roots,
    resolve_quarantine_dir_for_file,
)
from media_dedup.settings import (
    AppSettings,
    load_settings,
    save_settings,
    settings_to_dedup_config,
)
from media_dedup.win_os import (
    get_volume_serial,
    list_logical_drives,
    send_paths_to_recycle_bin,
)


def test_settings_roundtrip_and_presets(tmp_path: Path):
    s = load_settings(tmp_path)
    assert s.sensitivity_preset == "balanced"
    s.sensitivity_preset = "strict"
    s.min_duration_sec = 5.0
    save_settings(tmp_path, s)
    s2 = load_settings(tmp_path)
    assert s2 == s
    assert settings_to_dedup_config(s2).max_hamming == 6
    for preset, ham in (("balanced", 12), ("deep", 15)):
        s2.sensitivity_preset = preset
        assert settings_to_dedup_config(s2).max_hamming == ham


def test_settings_ignores_garbage_file(tmp_path: Path):
    (tmp_path / "settings.json").write_text("{not json", encoding="utf-8")
    assert load_settings(tmp_path) == AppSettings()


def test_settings_unknown_keys_and_bad_preset(tmp_path: Path):
    (tmp_path / "settings.json").write_text(
        '{"sensitivity_preset": "bogus", "zzz": 1, "workers": 3}', encoding="utf-8"
    )
    s = load_settings(tmp_path)
    assert s.sensitivity_preset == "balanced"
    assert s.workers == 3


def test_list_logical_drives_has_system_drive():
    drives = list_logical_drives()
    assert drives
    if sys.platform == "win32":
        sysdrive = os.environ.get("SystemDrive", "C:").upper()
        d = next(x for x in drives if x.root.upper().startswith(sysdrive))
    else:
        d = next(x for x in drives if x.is_system)
    assert d.volume_serial
    assert d.total_bytes > 0
    assert d.is_system is True


def test_get_volume_serial_matches_drive(tmp_path: Path):
    serial = get_volume_serial(tmp_path)
    assert serial
    assert serial == get_volume_serial(tmp_path / "nonexistent" / "child")


def test_assert_path_inside_roots(tmp_path: Path):
    a = tmp_path / "A"
    b = tmp_path / "B"
    (a / "skip").mkdir(parents=True)
    b.mkdir()
    fa = a / "x.mp4"
    fb = b / "y.mp4"
    fs = a / "skip" / "z.mp4"
    for f in (fa, fb, fs):
        f.write_bytes(b"1")
    assert assert_path_inside_roots(fa, [a, b]) == fa.resolve()
    assert assert_path_inside_roots(fb, [a, b]) == fb.resolve()
    with pytest.raises(ReadOnlySourceError):
        assert_path_inside_roots(tmp_path / "other.mp4", [a, b])
    with pytest.raises(ReadOnlySourceError):
        assert_path_inside_roots(fs, [a, b], excluded_paths=[a / "skip"])
    with pytest.raises(ReadOnlySourceError):
        assert_path_inside_roots(a, [a, b])  # the root itself


def test_assert_path_inside_roots_blocks_symlink(tmp_path: Path):
    a = tmp_path / "A"
    a.mkdir()
    real = tmp_path / "real.mp4"
    real.write_bytes(b"1")
    link = a / "l.mp4"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlink privilege unavailable")
    with pytest.raises(ReadOnlySourceError):
        assert_path_inside_roots(link, [a])


def test_resolve_quarantine_dir_on_own_drive(tmp_path: Path):
    a = tmp_path / "A"
    a.mkdir()
    f = a / "x.mp4"
    f.write_bytes(b"1")
    q = resolve_quarantine_dir_for_file(f, "proj1", [a])
    if sys.platform == "win32":
        anchor = Path(f.resolve().anchor)
        assert q == anchor / "_MediaDedup_Quarantine" / "proj1"
    else:
        assert q.name == "proj1" and q.parent.name == "_MediaDedup_Quarantine"
        assert os.stat(q.parent.parent).st_dev == os.stat(a).st_dev


def test_resolve_quarantine_dir_custom(tmp_path: Path):
    a = tmp_path / "A"
    a.mkdir()
    custom = tmp_path / "Q"
    f = a / "x.mp4"
    f.write_bytes(b"1")
    q = resolve_quarantine_dir_for_file(f, "p", [a], custom_quarantine_dir=str(custom))
    assert q == custom.resolve() / "p"


def test_recycle_bin_moves_temp_file(tmp_path: Path):
    f = tmp_path / "to_recycle.bin"
    f.write_bytes(b"synthetic")
    res = send_paths_to_recycle_bin([f])
    assert res["deleted_count"] == 1
    assert not f.exists()


def test_recycle_bin_missing_file_is_reported(tmp_path: Path):
    res = send_paths_to_recycle_bin([tmp_path / "nope.bin"])
    assert res["deleted_count"] == 0
    assert res["failed"]
