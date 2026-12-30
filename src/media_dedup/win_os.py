from __future__ import annotations

from collections.abc import Sequence
import ctypes
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import shutil
import string
import subprocess
import sys
from urllib.parse import quote

DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3
DRIVE_REMOTE = 4
DRIVE_CDROM = 5


@dataclass(slots=True)
class DriveInfo:
    root: str
    drive_type: int
    volume_serial: str
    label: str
    is_system: bool
    is_removable: bool
    free_bytes: int
    total_bytes: int


# ======================================================================
# Windows (Win32 API) implementation
# ======================================================================
if sys.platform == "win32":
    from ctypes import wintypes

    def _kernel32():
        return ctypes.WinDLL("kernel32", use_last_error=True)

    def _volume_info(root: str) -> tuple[str, str]:
        """Return (label, serial_hex) for a drive root, '' on failure."""
        label_buf = ctypes.create_unicode_buffer(261)
        fs_buf = ctypes.create_unicode_buffer(261)
        serial = wintypes.DWORD(0)
        ok = _kernel32().GetVolumeInformationW(
            root, label_buf, 261, ctypes.byref(serial), None, None, fs_buf, 261
        )
        if not ok:
            return "", ""
        return label_buf.value, f"{serial.value:08X}"

    def list_logical_drives() -> list[DriveInfo]:
        k32 = _kernel32()
        mask = k32.GetLogicalDrives()
        sysdrive = os.environ.get("SystemDrive", "C:").upper()
        out: list[DriveInfo] = []
        for i, letter in enumerate(string.ascii_uppercase):
            if not mask & (1 << i):
                continue
            root = f"{letter}:\\"
            dtype = int(k32.GetDriveTypeW(root))
            if dtype not in (DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_REMOTE):
                continue
            label, serial = _volume_info(root)
            if not serial:
                continue  # not ready (empty card reader, offline share)
            free = ctypes.c_ulonglong(0)
            total = ctypes.c_ulonglong(0)
            k32.GetDiskFreeSpaceExW(root, None, ctypes.byref(total), ctypes.byref(free))
            out.append(
                DriveInfo(
                    root=root,
                    drive_type=dtype,
                    volume_serial=serial,
                    label=label,
                    is_system=f"{letter}:" == sysdrive,
                    is_removable=dtype == DRIVE_REMOVABLE,
                    free_bytes=int(free.value),
                    total_bytes=int(total.value),
                )
            )
        return out

    def get_volume_serial(path: str | Path) -> str:
        """Volume serial of the drive that holds `path` (path need not exist)."""
        anchor = Path(os.path.abspath(str(path))).anchor
        if not anchor:
            return ""
        if not anchor.endswith("\\"):
            anchor += "\\"
        return _volume_info(anchor)[1]

    class _SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 0x0003
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400

    def send_paths_to_recycle_bin(paths: Sequence[str | Path]) -> dict:
        """Move files to the Windows Recycle Bin (never permanent delete). Reports per-path result."""
        deleted: list[str] = []
        failed: list[dict] = []
        for p in paths:
            ap = os.path.abspath(str(p))
            if not os.path.exists(ap):
                failed.append({"path": ap, "error": "not found"})
                continue
            op = _SHFILEOPSTRUCTW()
            op.wFunc = FO_DELETE
            op.pFrom = ap + "\0\0"
            op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
            rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
            if rc == 0 and not op.fAnyOperationsAborted and not os.path.exists(ap):
                deleted.append(ap)
            else:
                failed.append(
                    {
                        "path": ap,
                        "error": f"SHFileOperationW rc={rc} aborted={bool(op.fAnyOperationsAborted)}",
                    }
                )
        return {"deleted_count": len(deleted), "deleted": deleted, "failed": failed}

# ======================================================================
# POSIX (Linux & macOS) implementation — stdlib only, FreeDesktop Trash
# ======================================================================
else:
    _REAL_FS_TYPES = frozenset(
        {
            "ext2",
            "ext3",
            "ext4",
            "btrfs",
            "xfs",
            "zfs",
            "f2fs",
            "ntfs",
            "ntfs3",
            "fuseblk",
            "vfat",
            "exfat",
            "apfs",
            "hfs",
            "nfs",
            "nfs4",
            "cifs",
            "smb3",
            "overlay",
        }
    )

    def _existing_ancestor(path: str | Path) -> Path:
        cur = Path(os.path.abspath(str(path)))
        while not cur.exists() and cur.parent != cur:
            cur = cur.parent
        return cur

    def get_volume_serial(path: str | Path) -> str:
        """Stable filesystem device identifier (`st_dev` hex) for `path` (path need not exist)."""
        try:
            st = os.stat(_existing_ancestor(path))
            return f"{int(st.st_dev) & 0xFFFFFFFF:08X}"
        except OSError:
            return ""

    def list_logical_drives() -> list[DriveInfo]:
        candidates: list[tuple[str, str]] = [("/", "rootfs")]
        mounts_file = Path("/proc/mounts")
        if mounts_file.is_file():
            try:
                for line in mounts_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    parts = line.split()
                    if len(parts) < 3:
                        continue
                    mp = parts[1].replace("\\040", " ")
                    fstype = parts[2].lower()
                    if fstype in _REAL_FS_TYPES or mp.startswith(("/mnt/", "/media/", "/run/media/")):
                        if not mp.startswith(("/proc", "/sys", "/dev", "/snap/", "/var/lib/docker")):
                            candidates.append((mp, fstype))
            except OSError:
                pass
        elif Path("/Volumes").is_dir():
            for vol in sorted(Path("/Volumes").iterdir()):
                if vol.is_dir():
                    candidates.append((str(vol), "apfs"))

        home_str = str(Path.home())
        candidates.append((home_str, "home"))

        seen_devs: set[int] = set()
        out: list[DriveInfo] = []
        for mp, fstype in candidates:
            p = Path(mp)
            if not p.is_dir():
                continue
            try:
                st = os.stat(p)
                vfs = os.statvfs(p)
            except OSError:
                continue
            dev_id = int(st.st_dev)
            if dev_id in seen_devs and mp != "/":
                continue
            total = int(vfs.f_frsize) * int(vfs.f_blocks)
            free = int(vfs.f_frsize) * int(vfs.f_bavail)
            if total <= 0:
                continue
            seen_devs.add(dev_id)
            is_rem = mp.startswith(("/media/", "/run/media/", "/Volumes/")) and mp != "/"
            is_net = fstype in ("nfs", "nfs4", "cifs", "smb3")
            dtype = DRIVE_REMOVABLE if is_rem else (DRIVE_REMOTE if is_net else DRIVE_FIXED)
            label = "System /" if mp == "/" else (p.name or mp)
            out.append(
                DriveInfo(
                    root=mp,
                    drive_type=dtype,
                    volume_serial=f"{dev_id & 0xFFFFFFFF:08X}",
                    label=label,
                    is_system=(mp == "/"),
                    is_removable=is_rem,
                    free_bytes=free,
                    total_bytes=total,
                )
            )
        return out

    def _posix_trash_dir() -> Path:
        if sys.platform == "darwin":
            d = Path.home() / ".Trash"
            d.mkdir(parents=True, exist_ok=True)
            return d
        xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
        base = Path(xdg_data) if xdg_data else (Path.home() / ".local" / "share")
        trash = base / "Trash"
        (trash / "files").mkdir(parents=True, mode=0o700, exist_ok=True)
        (trash / "info").mkdir(parents=True, mode=0o700, exist_ok=True)
        return trash

    def send_paths_to_recycle_bin(paths: Sequence[str | Path]) -> dict:
        """Move files to the FreeDesktop / macOS user Trash (never permanent delete)."""
        deleted: list[str] = []
        failed: list[dict] = []
        trash = _posix_trash_dir()

        for p in paths:
            ap = os.path.abspath(str(p))
            src = Path(ap)
            if not src.exists():
                failed.append({"path": ap, "error": "not found"})
                continue
            try:
                if sys.platform == "darwin":
                    cand = trash / src.name
                    idx = 1
                    while cand.exists():
                        cand = trash / f"{src.stem}_{idx}{src.suffix}"
                        idx += 1
                    shutil.move(str(src), str(cand))
                else:
                    files_dir = trash / "files"
                    info_dir = trash / "info"
                    base_name = src.name
                    target_name = base_name
                    idx = 1
                    while (files_dir / target_name).exists() or (info_dir / f"{target_name}.trashinfo").exists():
                        target_name = f"{src.stem}_{idx}{src.suffix}"
                        idx += 1
                    info_path = info_dir / f"{target_name}.trashinfo"
                    encoded_orig = quote(ap, safe="/")
                    del_date = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
                    info_body = f"[Trash Info]\nPath={encoded_orig}\nDeletionDate={del_date}\n"
                    info_path.write_text(info_body, encoding="utf-8")
                    try:
                        shutil.move(str(src), str(files_dir / target_name))
                    except Exception:
                        info_path.unlink(missing_ok=True)
                        raise
                deleted.append(ap)
            except OSError as exc:
                failed.append({"path": ap, "error": str(exc)})
        return {"deleted_count": len(deleted), "deleted": deleted, "failed": failed}


def pick_folder_dialog(title: str = "Select Folder") -> str | None:
    """Native OS folder picker via tkinter (with Linux zenity/kdialog fallback); None if cancelled."""
    try:
        import tkinter
        from tkinter import filedialog

        root = tkinter.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        try:
            chosen = filedialog.askdirectory(title=title, mustexist=True)
        finally:
            root.destroy()
        if not chosen:
            return None
        return chosen.replace("/", "\\") if sys.platform == "win32" else chosen
    except Exception:
        if sys.platform != "win32":
            for cmd in (
                ["zenity", "--file-selection", "--directory", f"--title={title}"],
                ["kdialog", "--getexistingdirectory", str(Path.home()), "--title", title],
            ):
                if shutil.which(cmd[0]):
                    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
                    if res.returncode == 0 and res.stdout.strip():
                        return res.stdout.strip()
        return None
