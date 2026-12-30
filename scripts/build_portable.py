"""Assemble a self-contained, zero-install Windows 10/11 portable bundle (`dist/MediaDedup-Portable`)."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
CSC_EXE = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")

# Skip bulky non-runtime stdlib trees to keep the portable bundle compact & SSD-friendly
STDLIB_SKIP_DIRS = frozenset(
    {
        "__pycache__",
        "test",
        "tests",
        "idlelib",
        "turtledemo",
        "ensurepip",
        "venv",
        "lib2to3",
        "site-packages",
    }
)

# Skip dev-only packages from `.venv/Lib/site-packages` in the production portable bundle
SITE_PACKAGES_SKIP_PREFIXES = (
    "pytest",
    "_pytest",
    "pluggy",
    "iniconfig",
    "pip",
    "setuptools",
    "wheel",
    "pkg_resources",
    "_distutils_hack",
    "imageio_ffmpeg",  # only used by synthetic pytest video generator
    "media_dedup",  # loaded directly from `app/src/media_dedup`
)


def compile_launcher(out_exe: Path) -> None:
    if not CSC_EXE.is_file():
        raise FileNotFoundError(f"System C# compiler not found at {CSC_EXE}")
    cs_src = REPO_ROOT / "launcher" / "MediaDedupLauncher.cs"
    out_exe.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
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
    if res.returncode != 0:
        raise RuntimeError(f"Failed compiling MediaDedup.exe:\n{res.stdout}\n{res.stderr}")


def _copy_tree_filtered(src: Path, dst: Path, skip_dir_names: frozenset[str]) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in skip_dir_names or item.suffix in (".pyc", ".pyo"):
            continue
        target = dst / item.name
        if item.is_dir():
            _copy_tree_filtered(item, target, skip_dir_names)
        elif item.is_file():
            shutil.copy2(item, target)


def _copy_site_packages(venv_site: Path, dst_site: Path) -> None:
    dst_site.mkdir(parents=True, exist_ok=True)
    for item in venv_site.iterdir():
        low = item.name.lower()
        if low == "__pycache__" or low.endswith(".pth") or "editable" in low:
            continue
        if any(low.startswith(pref) for pref in SITE_PACKAGES_SKIP_PREFIXES):
            continue
        target = dst_site / item.name
        if item.is_dir():
            _copy_tree_filtered(item, target, frozenset({"__pycache__", "tests", "test"}))
        elif item.is_file():
            shutil.copy2(item, target)


def _write_relocatable_pth(runtime_dir: Path, base_prefix: Path) -> None:
    dll_candidates = list(base_prefix.glob("python3*.dll"))
    ver_tag = "python312"
    for d in dll_candidates:
        if d.stem.lower() != "python3" and d.stem.lower().startswith("python3"):
            ver_tag = d.stem.lower()
            break
    pth_path = runtime_dir / f"{ver_tag}._pth"
    # Relative paths ONLY -> 100% relocatable across any drive letter or USB stick,
    # completely isolated from host PYTHONPATH / registry!
    pth_lines = [
        "Lib",
        "DLLs",
        "Lib\\site-packages",
        "..\\app\\src",
        ".",
        "import site",
    ]
    pth_path.write_text("\n".join(pth_lines) + "\n", encoding="utf-8")


def update_portable_app_only(out_dir: Path) -> Path:
    """Hot-update `app/` Python & Web UI files inside an existing portable bundle without touching `data/` or locked `.exe`/`.dll`."""
    out_dir = Path(out_dir).resolve()
    app_src_dst = out_dir / "app" / "src" / "media_dedup"
    if app_src_dst.exists():
        shutil.rmtree(app_src_dst)
    _copy_tree_filtered(
        REPO_ROOT / "src" / "media_dedup",
        app_src_dst,
        frozenset({"__pycache__"}),
    )
    return out_dir


def assemble_portable_skeleton(
    out_dir: Path,
    include_site_packages: bool = True,
    import_legacy_db: Path | None = None,
    legacy_project_name: str = "Imported Cache Project",
    legacy_root_dir: Path | None = None,
    preserve_data: bool = True,
) -> Path:
    out_dir = Path(out_dir).resolve()
    if out_dir.exists():
        for child in list(out_dir.iterdir()):
            if preserve_data and child.name.lower() == "data":
                continue
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Compile native Win32 GUI launcher `MediaDedup.exe`
    compile_launcher(out_dir / "MediaDedup.exe")

    # 2. Copy application source, Web UI static assets, and offline ONNX model into `app/`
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

    # 3. Assemble relocatable Python 3.12 runtime in `runtime/` (zero pyvenv.cfg!)
    base_prefix = Path(sys.base_prefix).resolve()
    runtime_dir = out_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)

    for pattern in ("python.exe", "pythonw.exe", "python3*.dll", "vcruntime*.dll", "LICENSE.txt"):
        for f in base_prefix.glob(pattern):
            if f.is_file():
                shutil.copy2(f, runtime_dir / f.name)

    if include_site_packages:
        _copy_tree_filtered(base_prefix / "DLLs", runtime_dir / "DLLs", frozenset({"__pycache__"}))
        _copy_tree_filtered(base_prefix / "Lib", runtime_dir / "Lib", STDLIB_SKIP_DIRS)
        if (base_prefix / "tcl").is_dir():
            _copy_tree_filtered(base_prefix / "tcl", runtime_dir / "tcl", frozenset())

        venv_site = Path(sys.prefix).resolve() / "Lib" / "site-packages"
        if not venv_site.is_dir():
            venv_site = REPO_ROOT / ".venv" / "Lib" / "site-packages"
        _copy_site_packages(venv_site, runtime_dir / "Lib" / "site-packages")

    # Never leave a pyvenv.cfg pointing to the build host!
    (runtime_dir / "pyvenv.cfg").unlink(missing_ok=True)
    _write_relocatable_pth(runtime_dir, base_prefix)

    # 4. Initialize `data/projects/` (and optionally pre-import legacy SQLite cache as `.mddp`)
    data_dir = out_dir / "data"
    (data_dir / "projects").mkdir(parents=True, exist_ok=True)

    if import_legacy_db and Path(import_legacy_db).is_file() and legacy_root_dir:
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from media_dedup.projects import ProjectManager

        pm = ProjectManager(data_dir / "projects")
        pm.import_legacy_sqlite(
            legacy_db=Path(import_legacy_db),
            name=legacy_project_name,
            root_dir=Path(legacy_root_dir),
        )

    return out_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Media-Dedup v2.0 Portable Bundle")
    parser.add_argument(
        "--out",
        type=str,
        default=str(REPO_ROOT / "dist" / "MediaDedup-Portable"),
        help="Target portable directory",
    )
    parser.add_argument(
        "--import-legacy-db",
        type=str,
        default="",
        help="Optional existing SQLite cache DB to pre-import into data/projects/",
    )
    parser.add_argument(
        "--legacy-root",
        type=str,
        default="",
        help="Source media root corresponding to --import-legacy-db",
    )
    parser.add_argument(
        "--legacy-name",
        type=str,
        default="Imported Cache Project",
        help="Display name for pre-imported project",
    )
    parser.add_argument(
        "--update-app-only",
        action="store_true",
        help="Fast hot-update of app/src/media_dedup preserving data/projects/ and open runtime binaries",
    )
    parser.add_argument(
        "--clean-data",
        action="store_true",
        help="Also wipe data/ directory when rebuilding",
    )
    args = parser.parse_args(argv)

    if args.update_app_only:
        out = update_portable_app_only(Path(args.out))
        print(f"PORTABLE_APP_UPDATED: {out}")
        return 0

    legacy_db = Path(args.import_legacy_db) if args.import_legacy_db else None
    legacy_root = Path(args.legacy_root) if args.legacy_root else None

    out = assemble_portable_skeleton(
        out_dir=Path(args.out),
        include_site_packages=True,
        import_legacy_db=legacy_db,
        legacy_project_name=args.legacy_name,
        legacy_root_dir=legacy_root,
        preserve_data=not args.clean_data,
    )
    print(f"PORTABLE_BUNDLE_READY: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
