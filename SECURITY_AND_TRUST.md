# Security, Privacy & SSD Longevity Specification (`v2.1.0`)

**Media-Dedup** is built as a **100% offline, human-auditable local media deduplicator** with strict guardrails protecting your original media folders, your privacy, and your SSD write endurance (TBW).

---

## Core Safety & Trust Guarantees

1. **Zero Direct Deletion From Source Folders (`ReadOnlySourceError`):**
   - Source media folders are **never deleted from directly**. Any attempt to point a database, report, or output inside a protected source root raises `ReadOnlySourceError` (`src/media_dedup/safety.py`).
   - Duplicate cleanup operates exclusively through a **Two-Phase Write-Ahead Reversible Quarantine** (`_MediaDedup_Quarantine/<project_id>/<batch_id>`) with `BLAKE2b` integrity verification and a strict **≥ 1 Canonical Survivor Rule** (the backend mathematically refuses any request that would remove every copy of a cluster).
   - Final disposal uses your OS's native reversible Trash (**Windows Recycle Bin** via `SHFileOperationW(FOF_ALLOWUNDO)` or **Linux FreeDesktop Trash** `~/.local/share/Trash` with RFC `.trashinfo` restore metadata).

2. **Strict Loopback Binding (`127.0.0.1` Only):**
   - Both Portable and Web editions bind strictly to `127.0.0.1` (`src/media_dedup/web/server.py`) — never `0.0.0.0`, never exposed to LAN or WAN.
   - Every mutating endpoint enforces `HttpOnly; SameSite=Strict` session cookies, `X-CSRF-Token` validation, `Host` header whitelist (`127.0.0.1` / `localhost`), `Origin` & `Sec-Fetch-Site` DNS-rebinding checks, and `X-Content-Type-Options: nosniff`.

3. **100% Offline AI & Zero Telemetry:**
   - Zero cloud APIs, zero analytics, zero telemetry, zero external CDNs.
   - Both Stage 1 (64-bit DCT perceptual hashing + FAISS binary search + quantized timeline alignment) and Stage 2 (`MobileNetV2` ONNX neural verification on DirectML GPU / CPU) execute **100% locally offline**.

4. **SSD TBW Friendly Architecture:**
   - **0 bytes of thumbnail files written to disk:** all contact-sheet and comparison frames are decoded on-the-fly in RAM (`BytesIO`) and streamed over loopback HTTP.
   - **Same-volume instant quarantine (`os.replace`):** in default `per_volume` mode, quarantined files move within the same drive metadata table in `<1 ms` with **0 MB of cross-drive data copying**.
   - **Single-file `.mddp` WAL folding:** on project close or window exit, `PRAGMA wal_checkpoint(TRUNCATE)` cleanly folds SQLite WAL journals into a single portable `.mddp` container and leaves `0` background zombie processes.

5. **Zero Unsafe Primitives & Sterile Public History:**
   - Automated CI on **Ubuntu Linux & Windows** verifies `0` occurrences of `eval(`, `exec(`, `pickle.loads`, `0.0.0.0`, or personal paths/PII across the entire repository.

---

## 10-Second Local Security Audit

**Linux / macOS:**
```bash
grep -RInE "0\.0\.0\.0|eval\(|exec\(|pickle\.loads" src/ scripts/ launcher/
```

**Windows (PowerShell):**
```powershell
Get-ChildItem src, scripts, launcher -Recurse -File | Select-String -Pattern "0\.0\.0\.0|eval\(|exec\(|pickle\.loads"
```
