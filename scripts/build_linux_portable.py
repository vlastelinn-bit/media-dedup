"""Assemble a self-contained, zero-install Linux x86_64 portable bundle (`dist/MediaDedup-Linux-x64-Portable`)."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]

# Official relocatable CPython 3.12 x86_64 Linux build (astral-sh/python-build-standalone, Apache-2.0/Python)
STANDALONE_PYTHON_URL = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/"
    "20250212/cpython-3.12.9+20250212-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
)

RUNTIME_REQUIREMENTS = (
    "numpy>=1.26",
    "Pillow>=10.3",
    "opencv-python-headless>=4.9",
    "av>=12.0",
    "faiss-cpu>=1.8",
    "onnxruntime>=1.18",
)

SKIP_SITE_PREFIXES = (
    "pip",
    "setuptools",
    "wheel",
    "pkg_resources",
    "_distutils_hack",
    "pytest",
    "_pytest",
)


def _copy_tree_filtered(src: Path, dst: Path, skip_names: frozenset[str]) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in skip_names or item.suffix in (".pyc", ".pyo"):
            continue
        target = dst / item.name
        if item.is_dir():
            _copy_tree_filtered(item, target, skip_names)
        elif item.is_file():
            shutil.copy2(item, target)


def _make_executable(path: Path) -> None:
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    path.write_bytes(raw)
    mode = path.stat().st_mode
    path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def assemble_linux_portable(
    out_dir: Path,
    skeleton_only: bool = False,
    tar_out: Path | None = None,
) -> Path:
    out_dir = Path(out_dir).resolve()
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Copy POSIX launcher `MediaDedup.sh` with LF line endings and +x bit
    sh_src = REPO_ROOT / "launcher" / "MediaDedup.sh"
    sh_dst = out_dir / "MediaDedup.sh"
    shutil.copy2(sh_src, sh_dst)
    _make_executable(sh_dst)

    # 2. Copy application source, static Web UI, and offline ONNX model into `app/`
    app_dir = out_dir / "app"
    _copy_tree_filtered(
        REPO_ROOT / "src" / "media_dedup",
        app_dir / "src" / "media_dedup",
        frozenset({"__pycache__"}),
    )
    model_src = REPO_ROOT / "models" / "mobilenetv2-12.onnx"
    if model_src.is_file():
        (app_dir / "models").mkdir(parents=True, exist_ok=True)
        shutil.copy2(model_src, app_dir / "models" / "mobilenetv2-12.onnx")

    # 3. Initialize clean empty `data/projects/`
    (out_dir / "data" / "projects").mkdir(parents=True, exist_ok=True)

    # 4. Assemble relocatable Linux Python 3.12 runtime in `runtime/`
    runtime_dir = out_dir / "runtime"
    site_dir = runtime_dir / "lib" / "python3.12" / "site-packages"

    if skeleton_only:
        site_dir.mkdir(parents=True, exist_ok=True)
    else:
        if sys.platform == "win32":
            raise RuntimeError("Full Linux binary runtime assembly must run on a Linux x86_64 host.")
        archive_tmp = out_dir.parent / "_cpython_linux_standalone.tar.gz"
        print(f"Downloading standalone CPython 3.12 runtime: {STANDALONE_PYTHON_URL}")
        urllib.request.urlretrieve(STANDALONE_PYTHON_URL, archive_tmp)
        try:
            extract_tmp = out_dir.parent / "_cpython_extract"
            if extract_tmp.exists():
                shutil.rmtree(extract_tmp)
            with tarfile.open(archive_tmp, "r:gz") as tf:
                tf.extractall(extract_tmp)
            py_root = extract_tmp / "python"
            shutil.move(str(py_root), str(runtime_dir))
            shutil.rmtree(extract_tmp, ignore_errors=True)
        finally:
            archive_tmp.unlink(missing_ok=True)

        py_bin = runtime_dir / "bin" / "python3"
        if not py_bin.is_file():
            raise RuntimeError(f"Standalone python3 binary missing at {py_bin}")

        subprocess.run(
            [
                str(py_bin),
                "-m",
                "pip",
                "install",
                "--no-cache-dir",
                "--no-warn-script-location",
                *RUNTIME_REQUIREMENTS,
            ],
            check=True,
        )

        # Strip build/installer bloat and __pycache__ from site-packages
        if site_dir.is_dir():
            for child in list(site_dir.iterdir()):
                low = child.name.lower()
                if low == "__pycache__" or any(low.startswith(p) for p in SKIP_SITE_PREFIXES):
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
            for pyc in list(runtime_dir.rglob("__pycache__")):
                shutil.rmtree(pyc, ignore_errors=True)

        (runtime_dir / "pyvenv.cfg").unlink(missing_ok=True)

    # Relative `.pth` from `runtime/lib/python3.12/site-packages` -> `../../../../app/src`
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "mediadedup_relocatable.pth").write_text(
        "../../../../app/src\n", encoding="utf-8"
    )

    if tar_out is not None:
        tar_out = Path(tar_out).resolve()
        tar_out.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar_out, "w:gz") as tf:
            tf.add(out_dir, arcname=out_dir.name)
        print(f"LINUX_PORTABLE_TAR_READY: {tar_out}")

    return out_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Media-Dedup Linux x64 Portable Bundle")
    parser.add_argument(
        "--out",
        type=str,
        default=str(REPO_ROOT / "dist" / "MediaDedup-Linux-x64-Portable"),
        help="Target portable directory",
    )
    parser.add_argument(
        "--skeleton-only",
        action="store_true",
        help="Assemble launcher, app, model, and relocatable .pth without downloading Linux binary wheels",
    )
    parser.add_argument(
        "--tar-out",
        type=str,
        default="",
        help="Optional output .tar.gz archive path",
    )
    args = parser.parse_args(argv)
    out = assemble_linux_portable(
        out_dir=Path(args.out),
        skeleton_only=bool(args.skeleton_only),
        tar_out=Path(args.tar_out) if args.tar_out else None,
    )
    print(f"LINUX_PORTABLE_READY: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
