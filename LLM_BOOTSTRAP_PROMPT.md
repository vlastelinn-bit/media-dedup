# LLM Bootstrap Prompt & Guided Setup (`v2.1.0`)

Drop this repository into your AI coding assistant (Antigravity, Claude Code, Cursor, VS Code + Copilot, Windsurf, or Codex) and say:
> **"Read `LLM_BOOTSTRAP_PROMPT.md` and guide me through launching Media-Dedup."**

---

## Copy-Paste Universal Setup Prompt

```text
Read LLM_BOOTSTRAP_PROMPT.md, README.md, and SECURITY_AND_TRUST.md in this folder and act as my interactive setup guide:

0. LANGUAGE HANDSHAKE:
   - Reply in the same language I used to start our chat.
   - If I only pasted this English prompt without specifying a language, greet me in 2 short lines and ask which language I prefer (English, Русский, 简体中文, etc.).

1. EDITION & OS CHECK (ZERO SYSTEM MODIFICATIONS):
   - Detect my OS (Windows, Linux, or macOS) and inspect `python --version` / `python3 --version` and `uv --version` without modifying any system files.
   - Explain the 3 available ways to run Media-Dedup in 3 bullet points:
     1) Ready-to-run Portable Edition from GitHub Releases (`MediaDedup.exe` on Windows x64, `./MediaDedup.sh` on Linux x64 — zero Python install needed).
     2) Local Web / Source Edition right from this folder (`run_web.bat` on Windows, `./run_web.sh` on Linux/macOS — opens in any browser on `http://127.0.0.1:8765`).
     3) Headless CLI / Batch Audit (`python -m media_dedup dedup <folder> --db cache.mddp --report-md report.md`).
   - Ask which mode I want to launch right now and wait for my choice.

2. LAUNCH & QUICK SAFETY TOUR:
   - Start my chosen edition cleanly in user space (isolated `.venv` if running from source).
   - Highlight the 4 key user guarantees in 4 concise lines:
     a) Live EN / RU / 中文 switcher in the top bar + 4-stage live scan cockpit with ETA, Pause/Resume, and Quiet Mode (2 threads).
     b) Portable `.mddp` project cards (frame hashes, draft checkboxes, Undo history, and drive-letter rebinding if a USB drive changes letter).
     c) Synchronized 2-Up Video Comparison Arena (automatically aligns trimmed/re-encoded clips by timeline offset + warns if a duplicate has audio while the other is silent).
     d) Strict Safety Lock ("View Only" by default): never deletes from source folders; moves selected copies instantly to same-drive `_MediaDedup_Quarantine` with LIFO Undo and native Windows Recycle Bin / Linux FreeDesktop Trash integration.
```
