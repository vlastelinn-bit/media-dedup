from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request

import pytest

from media_dedup.projects import ProjectManager

REPO_ROOT = Path(__file__).resolve().parents[1]
CSC_EXE = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")


def _wait_for_file(path: Path, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("port") and data.get("token"):
                    return data
            except (OSError, ValueError):
                pass
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for {path}")


def test_desktop_main_lifecycle_runtime_lock_and_clean_wal_checkpoint(
    tmp_path: Path,
) -> None:
    # Ensure module exists (fails RED before implementation)
    import media_dedup.desktop_main as dm  # noqa: F401

    data_dir = tmp_path / "app_data"
    sample_media = tmp_path / "clips"
    sample_media.mkdir(parents=True)
    pm = ProjectManager(data_dir / "projects")
    proj = pm.create_project("Shutdown Checkpoint Project", [sample_media])

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "media_dedup.desktop_main",
            "--data-dir",
            str(data_dir),
            "--port",
            "0",
        ],
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lock_path = data_dir / "runtime_lock.json"
    try:
        lock = _wait_for_file(lock_path, timeout=15.0)
        port = int(lock["port"])
        token = str(lock["token"])
        backend_pid = int(lock["pid"])
        assert backend_pid > 0
        assert dm._is_win32_pid_alive(backend_pid) is True

        # Open the project over HTTP so a live SQLite WAL connection is active
        base = f"http://127.0.0.1:{port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        opener.open(f"{base}/", timeout=10).read()
        boot = json.loads(
            opener.open(f"{base}/api/app/bootstrap", timeout=10).read().decode("utf-8")
        )
        csrf = boot["csrf_token"]

        req_open = urllib.request.Request(
            f"{base}/api/hub/projects/open",
            data=json.dumps({"project_id": proj.project_id}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Origin": base,
            },
            method="POST",
        )
        opened = json.loads(opener.open(req_open, timeout=10).read().decode("utf-8"))
        assert opened["mode"] == "project"

        # Save a draft so WAL gets dirty pages
        req_draft = urllib.request.Request(
            f"{base}/api/project/draft",
            data=json.dumps({"draft": {"stagedIds": [777], "activeTab": "needs_review"}}).encode(
                "utf-8"
            ),
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Origin": base,
            },
            method="POST",
        )
        opener.open(req_draft, timeout=10).read()

        # Trigger launcher-authenticated `/api/app/shutdown` using `X-App-Token` from `runtime_lock.json`
        req_shut = urllib.request.Request(
            f"{base}/api/app/shutdown",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "X-App-Token": token,
            },
            method="POST",
        )
        shut_resp = json.loads(opener.open(req_shut, timeout=10).read().decode("utf-8"))
        assert shut_resp["ok"] is True

        rc = proc.wait(timeout=10.0)
        assert rc == 0
        assert not lock_path.exists(), "runtime_lock.json must be removed on clean exit"
        assert dm._is_win32_pid_alive(backend_pid) is False, "Zero zombie backend process"

        mddp_file = Path(proj.mddp_path)
        wal_file = Path(str(mddp_file) + "-wal")
        assert not wal_file.exists() or wal_file.stat().st_size == 0

        # Draft persisted inside the single checkpointed `.mddp` file
        st = pm.open_storage(proj.project_id)
        try:
            assert st.load_ui_draft()["stagedIds"] == [777]
        finally:
            st.checkpoint_and_close()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_desktop_main_exits_automatically_when_parent_pid_dies(tmp_path: Path) -> None:
    import media_dedup.desktop_main as dm  # noqa: F401

    # Spawn a short-lived dummy parent process that exits after 0.6s
    dummy_parent = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(0.6)"]
    )
    data_dir = tmp_path / "orphan_guard_data"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "media_dedup.desktop_main",
            "--data-dir",
            str(data_dir),
            "--port",
            "0",
            "--parent-pid",
            str(dummy_parent.pid),
        ],
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        dummy_parent.wait(timeout=5)
        rc = proc.wait(timeout=10)
        assert rc == 0
        assert not (data_dir / "runtime_lock.json").exists()
    finally:
        if dummy_parent.poll() is None:
            dummy_parent.kill()
        if proc.poll() is None:
            proc.kill()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 C# launcher test requires Windows csc.exe")
def test_compile_win32_launcher_cs_and_portable_builder_relocatability(
    tmp_path: Path,
) -> None:
    assert CSC_EXE.is_file(), f"System csc.exe not found at {CSC_EXE}"
    cs_src = REPO_ROOT / "launcher" / "MediaDedupLauncher.cs"
    assert cs_src.is_file(), "launcher/MediaDedupLauncher.cs missing"

    out_exe = tmp_path / "MediaDedup.exe"
    comp = subprocess.run(
        [
            str(CSC_EXE),
            "/nologo",
            "/target:winexe",
            "/optimize+",
            f"/out:{out_exe}",
            str(cs_src),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert comp.returncode == 0, f"csc.exe failed:\n{comp.stdout}\n{comp.stderr}"
    assert out_exe.is_file() and out_exe.stat().st_size > 4096

    # Verify build_portable.py dry/minimal layout builder produces zero pyvenv.cfg host paths
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import build_portable

    stage_dir = tmp_path / "MediaDedup-Portable-Stage"
    build_portable.assemble_portable_skeleton(
        out_dir=stage_dir,
        include_site_packages=False,  # fast unit test of skeleton + launcher + PTH + model; full dist built separately
    )
    assert (stage_dir / "MediaDedup.exe").is_file()
    assert (stage_dir / "app" / "src" / "media_dedup" / "desktop_main.py").is_file()
    assert (stage_dir / "app" / "models" / "mobilenetv2-12.onnx").is_file()
    assert not (stage_dir / "runtime" / "pyvenv.cfg").exists()
    pth_files = list((stage_dir / "runtime").glob("*._pth"))
    assert pth_files, "Relocatable ._pth file must exist in runtime/"
    pth_text = pth_files[0].read_text(encoding="utf-8")
    assert "..\\app\\src" in pth_text or "../app/src" in pth_text
    assert "Users" not in pth_text and "/home/" not in pth_text
    shutil.rmtree(stage_dir, ignore_errors=True)


def test_linux_portable_skeleton_builder_relocatability(tmp_path: Path) -> None:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import build_linux_portable

    stage_dir = tmp_path / "MediaDedup-Linux-x64-Portable"
    build_linux_portable.assemble_linux_portable(out_dir=stage_dir, skeleton_only=True)
    sh_file = stage_dir / "MediaDedup.sh"
    assert sh_file.is_file()
    assert b"\r\n" not in sh_file.read_bytes(), "MediaDedup.sh must use LF line endings"
    assert (stage_dir / "app" / "src" / "media_dedup" / "desktop_main.py").is_file()
    assert (stage_dir / "app" / "models" / "mobilenetv2-12.onnx").is_file()
    pth = stage_dir / "runtime" / "lib" / "python3.12" / "site-packages" / "mediadedup_relocatable.pth"
    assert pth.is_file()
    assert "../../../../app/src" in pth.read_text(encoding="utf-8")
    shutil.rmtree(stage_dir, ignore_errors=True)
