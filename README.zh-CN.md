# Media-Dedup — 本地离线感知哈希与神经网络视频去重工具 (`v2.1.0`)

[![CI, Linux Portable Build & Zero-PII Gate](https://github.com/vlastelinn-bit/media-dedup/actions/workflows/ci.yml/badge.svg)](https://github.com/vlastelinn-bit/media-dedup/actions/workflows/ci.yml)
[![Latest Release](https://img.shields.io/github/v/release/vlastelinn-bit/media-dedup?color=2ea043&label=release)](https://github.com/vlastelinn-bit/media-dedup/releases/latest)
[![Loopback Only](https://img.shields.io/badge/network-127.0.0.1%20loopback%20only-success)](SECURITY_AND_TRUST.md)
[![SSD Friendly](https://img.shields.io/badge/SSD%20TBW-0%20byte%20thumb%20writes-0ea5e9)](SECURITY_AND_TRUST.md)
[![OS](https://img.shields.io/badge/OS-Windows%20x64%20%7C%20Linux%20x64%20%7C%20Web-informational)](https://github.com/vlastelinn-bit/media-dedup/releases/latest)
[![UI Languages](https://img.shields.io/badge/i18n-EN%20%7C%20RU%20%7C%20%E4%B8%AD%E6%96%87-blue)](src/media_dedup/web/static/i18n.js)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**语言 / Language:** [English (`README.md`)](README.md) | [Русский (`README.ru.md`)](README.ru.md) | **简体中文**

精准跨盘查找二次压制、裁剪头尾、加黑边、加水印以及合集内嵌的重复视频——**100% 本地离线运行**，**缩略图 0 字节写入 SSD**，**彻底杜绝误删唯一原片的风险**。

![Media-Dedup v2.1 — 双画面时间轴同步对比与 4 阶段实时扫描驾驶舱](docs/assets/hero-workspace.svg)

- **双阶段感知哈希 + 神经网络复核引擎：** 自动裁除画面黑边，以 2 FPS 提取 64 位 DCT 感知哈希，通过 **FAISS** 二进制索引毫秒级检索并自动对齐时间轴偏移，再使用内置离线 **`MobileNetV2` ONNX** 模型（Windows DirectML GPU / 全平台 CPU）精准复核疑似片段。
- **人性化实时扫描驾驶舱（告别“卡在 99%”）：** 清晰的 4 阶段进度展示、实时**预计剩余时间 (ETA)**、处理速度、当前文件名、**`⏸ 暂停 / ▶ 继续`**、**`🌙 安静模式（限制 2 线程，保持电脑流畅）`**，并在扫描过程中**实时刷出首批已发现的重复视频供立即预览**。
- **单文件便携项目 `.mddp` 与实时 `EN / RU / 中文` 三语切换：** 帧哈希缓存、勾选草稿、保留原片、隔离区批次、LIFO 逐步撤销历史及移动硬盘盘符重绑定全部保存在单个 SQLite `.mddp` 文件中。

---

## 三种运行版本（按需选择）

| 版本类型 | 适用场景 | 启动方式 |
| --- | --- | --- |
| **1. Windows x64 便携版**（[前往 Releases 下载 `.zip`](https://github.com/vlastelinn-bit/media-dedup/releases/latest)） | Windows 10/11 开箱即用（**无需安装 Python**） | 解压至任意目录 → 双击 **`MediaDedup.exe`**。独立应用窗口运行，关闭窗口后自动归档数据库并确保 `0` 后台残留进程。 |
| **2. Linux x64 便携版**（[前往 Releases 下载 `.tar.gz`](https://github.com/vlastelinn-bit/media-dedup/releases/latest)） | Ubuntu / Debian / Fedora / Arch 桌面即开即用（**零系统依赖污染**） | `tar -xzf MediaDedup-*-Linux-x64-Portable.tar.gz && ./MediaDedup-Linux-x64-Portable/MediaDedup.sh`（已在 Ubuntu CI 虚拟机完成端到端自检，原生支持 `~/.local/share/Trash` 回收站）。 |
| **3. Web 浏览器版 / 源码版**（本 Git 仓库） | 在任意常规浏览器标签页中使用、开发者环境或 macOS | Windows 运行 **`run_web.bat`** · Linux / macOS 运行 **`./run_web.sh`** → 自动在默认浏览器打开 `http://127.0.0.1:8765`。 |

---

## 安全与 SSD 寿命保护机制（10 秒审计）

| 核心保障 | 技术实现 |
| --- | --- |
| **绝不直接在源目录删除文件** | 源媒体目录受 `ReadOnlySourceError` (`src/media_dedup/safety.py`) 严格保护。清理仅将选中副本移入可逆隔离区 `_MediaDedup_Quarantine`，并强制每组保留 **≥ 1 个最佳原片**。 |
| **音轨与画质防丢失保护** | 自动优选原片时优先保留**含音轨文件**（防止保留无声视频而误删有声版本！），并对时长更长或分辨率更高的副本给出醒目警告。 |
| **零额外 SSD 写入损耗 (TBW)** | 所有对比缩略图均在内存中 (`BytesIO`) 实时生成并传输，**0 字节落地磁盘**；同盘隔离通过文件系统元数据 `os.replace` 在 `<1 ms` 内完成，**0 MB 跨盘拷贝**。 |
| **系统回收站集成与 LIFO 逐步撤销** | 可在右侧 **“🕘 操作历史记录”** 抽屉中按顺序一键撤销任意操作，或将核对无误的隔离批次移入 **Windows 回收站 / Linux FreeDesktop 回收站**。 |
| **严格本地回环 (`127.0.0.1`) 与零遥测** | 仅绑定 `127.0.0.1`，内置 `CSRF` / `Host` / `Origin` 防护，100% 离线无任何网络请求（详见 `SECURITY_AND_TRUST.md`）。 |

---

## 源码 / Web 版一键启动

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

或者将本目录拖入您的 AI 编程助手（Antigravity、Claude Code、Cursor、VS Code + Copilot）并发送：
> **“请阅读 `LLM_BOOTSTRAP_PROMPT.md` 并引导我启动 Media-Dedup。”**

---

## 姐妹开源项目

如果您正在寻找零外部依赖的本地 AI 编程工作站控制台与 Token 节省插件套件，欢迎访问 **[Harness Panel (`vlastelinn-bit/harness-panel`)](https://github.com/vlastelinn-bit/harness-panel)**。
