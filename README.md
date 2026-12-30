# Media-Dedup — Offline Perceptual & Neural Video Deduplicator (`v2.1.0`)

[![CI, Linux Portable Build & Zero-PII Gate](https://github.com/vlastelinn-bit/media-dedup/actions/workflows/ci.yml/badge.svg)](https://github.com/vlastelinn-bit/media-dedup/actions/workflows/ci.yml)
[![Latest Release](https://img.shields.io/github/v/release/vlastelinn-bit/media-dedup?color=2ea043&label=release)](https://github.com/vlastelinn-bit/media-dedup/releases/latest)
[![Loopback Only](https://img.shields.io/badge/network-127.0.0.1%20loopback%20only-success)](SECURITY_AND_TRUST.md)
[![SSD Friendly](https://img.shields.io/badge/SSD%20TBW-0%20byte%20thumb%20writes-0ea5e9)](SECURITY_AND_TRUST.md)
[![OS](https://img.shields.io/badge/OS-Windows%20x64%20%7C%20Linux%20x64%20%7C%20Web-informational)](https://github.com/vlastelinn-bit/media-dedup/releases/latest)
[![UI Languages](https://img.shields.io/badge/i18n-EN%20%7C%20RU%20%7C%20%E4%B8%AD%E6%96%87-blue)](src/media_dedup/web/static/i18n.js)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Language:** **English** | [Русский (`README.ru.md`)](README.ru.md) | [简体中文 (`README.zh-CN.md`)](README.zh-CN.md)

Find re-encoded, trimmed, letterboxed, watermarked, and compilation-embedded duplicate videos across folders and external drives — **100% offline**, with **zero SSD thumbnail wear** and **zero risk of accidental permanent deletion**.

![Media-Dedup v2.1 — Synchronized 2-Up Video Triage & Live 4-Stage Scan Cockpit](docs/assets/hero-workspace.svg)

- **2-Stage Perceptual + Neural Engine:** auto-crops black letterbox/pillarbox bars, extracts 64-bit DCT perceptual hashes at 2 FPS, runs sub-second **FAISS** binary candidate search + quantized timeline offset alignment, and verifies borderline pairs with offline **`MobileNetV2` ONNX** (DirectML GPU on Windows / CPU everywhere).
- **Human-Friendly Live Scan Cockpit:** 4 transparent phases (zero "stuck at 99%" syndrome), real-time **ETA**, speed, active file indicator, **`⏸ Pause / ▶ Resume`**, **`🌙 Quiet Mode (2 threads)`** live throttle, taskbar progress title, and **progressive live clusters** that appear while the scan is still running.
- **Portable `.mddp` Single-File Projects & Live `EN / RU / 中文` UI:** frame hashes, draft selections, canonical overrides, quarantine batches, LIFO Undo history, and external USB drive-letter rebinding all live inside a single portable SQLite `.mddp` container.

---

## Choose Your Edition (3 Ways to Run)

| Edition | Best For | How to Launch |
| --- | --- | --- |
| **1. Windows x64 Portable** ([Download `.zip` from Releases](https://github.com/vlastelinn-bit/media-dedup/releases/latest)) | Everyday Windows 10/11 users (**zero Python install**) | Unzip anywhere → double-click **`MediaDedup.exe`**. Opens a native app window and exits cleanly with `0` background processes when closed. |
| **2. Linux x64 Portable** ([Download `.tar.gz` from Releases](https://github.com/vlastelinn-bit/media-dedup/releases/latest)) | Ubuntu / Debian / Fedora / Arch desktops (**zero system package bloat**) | `tar -xzf MediaDedup-*-Linux-x64-Portable.tar.gz && ./MediaDedup-Linux-x64-Portable/MediaDedup.sh` (tested end-to-end on Ubuntu CI, integrates with `~/.local/share/Trash`). |
| **3. Web / Source Edition** (this Git repository) | Developers, macOS, custom Python environments, or opening in any regular browser tab | Windows: **`run_web.bat`** · Linux / macOS: **`./run_web.sh`** → opens `http://127.0.0.1:8765` in your default browser. |

---

## Why Users Trust Media-Dedup (10-Second Safety & SSD Audit)

| Guarantee | How It Is Enforced |
| --- | --- |
| **Zero Direct Deletion From Source Folders** | Source folders are protected by `ReadOnlySourceError` (`src/media_dedup/safety.py`). Cleanup only moves selected copies into reversible `_MediaDedup_Quarantine` while enforcing **≥ 1 Canonical Survivor** per cluster. |
| **Audio & Quality Loss Protection** | Automatically ranks survivors by **audio track presence** (never loses sound to a silent rip!), clean filename, duration, active cropped resolution, and bitrate — flagging risky selections before quarantine. |
| **SSD TBW Preservation** | **0 bytes** of JPEG/PNG thumbnails are ever written to disk (all contact-sheet frames render on-the-fly in RAM). Same-volume quarantine moves files via metadata `os.replace` in `<1 ms` with **0 MB copied**. |
| **Native OS Trash & LIFO Undo** | Restore individual files or entire batches in 1 click from the **🕘 Action History** drawer (Photoshop-style LIFO Undo), or send reviewed quarantine batches to **Windows Recycle Bin** / **Linux FreeDesktop Trash**. |
| **Strict Loopback (`127.0.0.1`) & Zero Telemetry** | Never binds `0.0.0.0`; enforces `HttpOnly; SameSite=Strict` cookies, `X-CSRF-Token`, `Host`/`Origin` guards, and runs 100% offline (`SECURITY_AND_TRUST.md`). |

---

## Fastest Way to Start From Source

### Option A — Let Your AI Coding Agent Guide You
Open this folder in your AI coding assistant and say:
> **"Read `LLM_BOOTSTRAP_PROMPT.md` and guide me through launching Media-Dedup."**

### Option B — Manual 1-Command Web Edition

**Windows (PowerShell / CMD):**
```powershell
git clone https://github.com/vlastelinn-bit/media-dedup.git
cd media-dedup
.\run_web.bat
```

**Linux / macOS:**
```bash
git clone https://github.com/vlastelinn-bit/media-dedup.git
cd media-dedup
chmod +x run_web.sh && ./run_web.sh
```

### Option C — Headless CLI & Batch Markdown/JSON Reports
```bash
# Scan & generate duplicate + compilation subclip reports (100% read-only on source folder)
python -m media_dedup dedup "/path/to/videos" \
  --db "./projects/archive.mddp" \
  --report-md "./reports/duplicates.md" \
  --report-json "./reports/duplicates.json"

# Compare two specific videos directly
python -m media_dedup compare clip_a.mp4 clip_b.mp4
```

---

## Building Portable Bundles Yourself

```bash
# Windows x64 Portable (compiles Win32 MediaDedup.exe via built-in .NET csc.exe + relocatable Python 3.12)
python scripts/build_portable.py --out dist/MediaDedup-Portable --clean-data

# Linux x64 Portable (fetches standalone CPython 3.12 + manylinux wheels + MediaDedup.sh)
python3 scripts/build_linux_portable.py --tar-out dist/MediaDedup-Linux-x64-Portable.tar.gz
./dist/MediaDedup-Linux-x64-Portable/MediaDedup.sh --self-test
```

---

## Repository Structure

```text
.
├── LICENSE                      # MIT License
├── README.md                    # English landing page & documentation
├── README.ru.md                 # Russian documentation (Русский)
├── README.zh-CN.md              # Simplified Chinese documentation (简体中文)
├── SECURITY_AND_TRUST.md        # Loopback, CSRF, Read-Only source, and SSD TBW guarantees
├── LLM_BOOTSTRAP_PROMPT.md      # Interactive AI assistant setup prompt
├── run_web.bat / run_web.sh     # 1-command Web Edition launchers (Windows / Linux / macOS)
├── launcher/
│   ├── MediaDedupLauncher.cs    # Zero-dependency Win32 GUI launcher (Single-Instance + Job Object)
│   └── MediaDedup.sh            # POSIX Linux portable launcher + --self-test mode
├── models/
│   └── mobilenetv2-12.onnx      # Bundled offline Stage 2 visual neural verifier (~13.3 MB)
├── scripts/
│   ├── build_portable.py        # Windows x64 self-contained portable builder
│   └── build_linux_portable.py  # Linux x64 self-contained portable builder
├── src/media_dedup/             # Core engine, cross-OS services, quarantine, and EN/RU/ZH Web UI
└── tests/                       # 68 automated unit, lifecycle, security, and i18n parity tests
```

---

## Companion Open-Source Project

Looking for a zero-dependency local dashboard and token-economy plugin kit for AI coding workstations? Check out **[Harness Panel (`vlastelinn-bit/harness-panel`)](https://github.com/vlastelinn-bit/harness-panel)**.
