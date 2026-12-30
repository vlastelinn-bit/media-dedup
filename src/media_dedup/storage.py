from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
import numpy as np

from media_dedup.models import MediaItem, MediaStatus, MediaType
from media_dedup.safety import assert_path_outside_source


MDDP_APPLICATION_ID = 0x4D444450


@dataclass(slots=True)
class StoredStreamMeta:
    path: str
    size: int
    mtime_ns: int
    has_audio: bool
    audio_codec: str
    video_codec: str
    fps: float
    bitrate_kbps: int
    active_width: int
    active_height: int
    nlink: int
    fast_hash: str


class SQLiteStorage:
    """WAL-backed SQLite metadata, perceptual hash, whitelist & quarantine journal store."""

    def __init__(
        self,
        db_path: str | Path,
        protected_sources: Sequence[str | Path] | None = None,
    ) -> None:
        self.db_path = Path(db_path).resolve()
        if protected_sources:
            assert_path_outside_source(self.db_path, protected_sources)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        cur = self._conn.cursor()
        cur.execute("PRAGMA journal_mode = WAL;")
        cur.execute("PRAGMA synchronous = NORMAL;")
        cur.execute("PRAGMA temp_store = MEMORY;")
        cur.execute("PRAGMA busy_timeout = 5000;")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS media_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                media_type TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                duration_sec REAL NOT NULL DEFAULT 0.0,
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                error_msg TEXT NOT NULL DEFAULT '',
                timestamps_blob BLOB NOT NULL,
                hashes_blob BLOB NOT NULL
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS stage2_cache (
                path_a TEXT NOT NULL,
                mtime_a INTEGER NOT NULL,
                path_b TEXT NOT NULL,
                mtime_b INTEGER NOT NULL,
                offset_milli INTEGER NOT NULL,
                cosine REAL NOT NULL,
                PRIMARY KEY (path_a, mtime_a, path_b, mtime_b, offset_milli)
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS media_stream_meta (
                path TEXT PRIMARY KEY,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                has_audio INTEGER NOT NULL DEFAULT 0,
                audio_codec TEXT NOT NULL DEFAULT '',
                video_codec TEXT NOT NULL DEFAULT '',
                fps REAL NOT NULL DEFAULT 0.0,
                bitrate_kbps INTEGER NOT NULL DEFAULT 0,
                active_width INTEGER NOT NULL DEFAULT 0,
                active_height INTEGER NOT NULL DEFAULT 0,
                nlink INTEGER NOT NULL DEFAULT 1,
                fast_hash TEXT NOT NULL DEFAULT ''
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS ignored_pairs (
                pair_key TEXT PRIMARY KEY,
                group_id TEXT NOT NULL,
                path_a TEXT NOT NULL,
                path_b TEXT NOT NULL,
                created_at TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT ''
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS canonical_overrides (
                cluster_key TEXT PRIMARY KEY,
                canonical_path TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS quarantine_batches (
                batch_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                quarantine_dir TEXT NOT NULL,
                files_count INTEGER NOT NULL DEFAULT 0,
                total_bytes INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS quarantine_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL,
                cluster_key TEXT NOT NULL,
                item_id INTEGER NOT NULL,
                orig_path TEXT NOT NULL,
                quarantine_path TEXT NOT NULL,
                survivor_path TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                fast_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                error_msg TEXT NOT NULL DEFAULT ''
            );
            """
        )
        cur.execute(f"PRAGMA application_id = {MDDP_APPLICATION_ID};")
        cur.execute("CREATE TABLE IF NOT EXISTS project_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS project_roots (
                path TEXT PRIMARY KEY,
                volume_serial TEXT NOT NULL DEFAULT '',
                position INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        cur.execute("CREATE TABLE IF NOT EXISTS excluded_paths (path TEXT PRIMARY KEY);")
        cur.execute(
            "CREATE TABLE IF NOT EXISTS ui_draft (id INTEGER PRIMARY KEY CHECK (id = 1), draft_json TEXT NOT NULL);"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS action_history (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                action_type TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL DEFAULT '{}',
                undone INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._db_lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None  # type: ignore[assignment]

    def checkpoint_and_close(self) -> None:
        """Fold the WAL into the main file so the `.mddp` is a single portable file, then close."""
        with self._db_lock:
            if self._conn is None:
                return
            try:
                self._conn.commit()
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchall()
            finally:
                self.close()

    def clear_scan_cache(self) -> int:
        """Clear cached hashes, Stage 2 scores, and stream probes to allow a clean 0% rescan."""
        with self._db_lock:
            with self._conn:
                n = self._conn.execute("DELETE FROM media_items;").rowcount
                self._conn.execute("DELETE FROM stage2_cache;")
                self._conn.execute("DELETE FROM media_stream_meta;")
            return int(n)

    # --- .mddp project container: meta, roots, draft, history ---

    def get_project_meta(self) -> dict[str, str]:
        rows = self._conn.execute("SELECT key, value FROM project_meta;").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}

    def set_project_meta(self, **kv: str) -> None:
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO project_meta (key, value) VALUES (?, ?);",
                [(k, str(v)) for k, v in kv.items()],
            )

    def list_project_roots(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT path, volume_serial FROM project_roots ORDER BY position ASC;"
        ).fetchall()
        return [{"path": str(r["path"]), "volume_serial": str(r["volume_serial"])} for r in rows]

    def set_project_roots(self, roots: Sequence[tuple[str, str]]) -> None:
        """Replace roots with `(path, volume_serial)` tuples (order preserved)."""
        with self._conn:
            self._conn.execute("DELETE FROM project_roots;")
            self._conn.executemany(
                "INSERT OR REPLACE INTO project_roots (path, volume_serial, position) VALUES (?, ?, ?);",
                [(p, s, i) for i, (p, s) in enumerate(roots)],
            )

    def list_excluded_paths(self) -> list[str]:
        rows = self._conn.execute("SELECT path FROM excluded_paths ORDER BY path;").fetchall()
        return [str(r["path"]) for r in rows]

    def set_excluded_paths(self, paths: Sequence[str]) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM excluded_paths;")
            self._conn.executemany(
                "INSERT OR REPLACE INTO excluded_paths (path) VALUES (?);", [(p,) for p in paths]
            )

    def load_ui_draft(self) -> dict:
        with self._db_lock:
            row = self._conn.execute("SELECT draft_json FROM ui_draft WHERE id = 1;").fetchone()
        if row is None:
            return {}
        try:
            data = json.loads(row["draft_json"])
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def save_ui_draft(self, draft: dict) -> None:
        with self._db_lock:
            with self._conn:
                self._conn.execute(
                    "INSERT OR REPLACE INTO ui_draft (id, draft_json) VALUES (1, ?);",
                    (json.dumps(draft, ensure_ascii=False),),
                )

    def append_action_history(
        self, action_type: str, summary: str = "", payload: dict | None = None
    ) -> int:
        with self._db_lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO action_history (created_at, action_type, summary, payload_json)
                    VALUES (?, ?, ?, ?);
                    """,
                    (
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        action_type,
                        summary,
                        json.dumps(payload or {}, ensure_ascii=False),
                    ),
                )
                return int(cur.lastrowid)

    def list_action_history(self) -> list[dict]:
        with self._db_lock:
            rows = self._conn.execute("SELECT * FROM action_history ORDER BY seq_id ASC;").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d.pop("payload_json") or "{}")
            d["undone"] = bool(d["undone"])
            out.append(d)
        return out

    def mark_history_undone(self, seq_id: int) -> None:
        with self._db_lock:
            with self._conn:
                self._conn.execute("UPDATE action_history SET undone = 1 WHERE seq_id = ?;", (seq_id,))

    def count_media_items(self) -> int:
        with self._db_lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM media_items;").fetchone()[0])

    def count_active_quarantined(self) -> int:
        with self._db_lock:
            return int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM quarantine_items WHERE status = 'moved';"
                ).fetchone()[0]
            )

    def rebase_root_prefix(self, old_prefix: str, new_prefix: str, new_serial: str) -> int:
        """Atomically rewrite every stored path under `old_prefix` to `new_prefix` (drive letter shift).

        Returns number of rewritten `media_items` rows. Hashes/metadata are preserved.
        """
        old = old_prefix.rstrip("\\/")
        new = new_prefix.rstrip("\\/")
        old_n = os.path.normcase(old)

        def rebase(p: str | None) -> str | None:
            if p is None:
                return None
            pn = os.path.normcase(p)
            if pn == old_n or pn.startswith(old_n + "\\") or pn.startswith(old_n + "/"):
                return new + p[len(old):]
            return p

        conn = self._conn
        conn.create_function("mdd_rebase", 1, rebase, deterministic=True)
        try:
            with conn:
                conn.execute("UPDATE project_roots SET path = mdd_rebase(path), volume_serial = ? WHERE mdd_rebase(path) != path;", (new_serial,))
                n = conn.execute("UPDATE media_items SET path = mdd_rebase(path) WHERE mdd_rebase(path) != path;").rowcount
                conn.execute("UPDATE media_stream_meta SET path = mdd_rebase(path) WHERE mdd_rebase(path) != path;")
                conn.execute("UPDATE ignored_pairs SET path_a = mdd_rebase(path_a), path_b = mdd_rebase(path_b);")
                conn.execute("UPDATE canonical_overrides SET canonical_path = mdd_rebase(canonical_path);")
                conn.execute(
                    "UPDATE quarantine_items SET orig_path = mdd_rebase(orig_path), "
                    "quarantine_path = mdd_rebase(quarantine_path), survivor_path = mdd_rebase(survivor_path);"
                )
                conn.execute("UPDATE quarantine_batches SET quarantine_dir = mdd_rebase(quarantine_dir);")
                conn.execute("UPDATE excluded_paths SET path = mdd_rebase(path);")
                # stage2_cache has a canonical (path_a < path_b) key ordering: rewrite and re-canonicalise.
                rows = conn.execute("SELECT * FROM stage2_cache;").fetchall()
                changed = [
                    r for r in rows
                    if rebase(r["path_a"]) != r["path_a"] or rebase(r["path_b"]) != r["path_b"]
                ]
                for r in changed:
                    conn.execute(
                        "DELETE FROM stage2_cache WHERE path_a=? AND mtime_a=? AND path_b=? AND mtime_b=? AND offset_milli=?;",
                        (r["path_a"], r["mtime_a"], r["path_b"], r["mtime_b"], r["offset_milli"]),
                    )
                for r in changed:
                    pa, pb = rebase(r["path_a"]), rebase(r["path_b"])
                    ma, mb, off = r["mtime_a"], r["mtime_b"], r["offset_milli"]
                    if pa > pb:
                        pa, pb, ma, mb, off = pb, pa, mb, ma, -off
                    conn.execute(
                        "INSERT OR REPLACE INTO stage2_cache (path_a, mtime_a, path_b, mtime_b, offset_milli, cosine) VALUES (?,?,?,?,?,?);",
                        (pa, ma, pb, mb, off, r["cosine"]),
                    )
        finally:
            conn.create_function("mdd_rebase", 1, None)
        return int(n)

    def __enter__(self) -> SQLiteStorage:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> MediaItem:
        ts_blob: bytes = row["timestamps_blob"]
        h_blob: bytes = row["hashes_blob"]
        timestamps = (
            np.frombuffer(ts_blob, dtype="<f4").copy()
            if ts_blob
            else np.empty(0, dtype=np.float32)
        )
        hashes = (
            np.frombuffer(h_blob, dtype="<u8").copy()
            if h_blob
            else np.empty(0, dtype=np.uint64)
        )
        return MediaItem(
            item_id=int(row["id"]),
            path=str(row["path"]),
            media_type=MediaType(row["media_type"]),
            size=int(row["size"]),
            mtime_ns=int(row["mtime_ns"]),
            duration_sec=float(row["duration_sec"]),
            width=int(row["width"]),
            height=int(row["height"]),
            status=MediaStatus(row["status"]),
            error_msg=str(row["error_msg"]),
            timestamps=timestamps,
            hashes=hashes,
        )

    def load_all_map(self) -> dict[str, MediaItem]:
        """Load entire cached item index in a single sequential read."""
        with self._db_lock:
            rows = self._conn.execute("SELECT * FROM media_items;").fetchall()
        return {str(row["path"]): self._row_to_item(row) for row in rows}

    def get_if_fresh(self, file_path: str | Path) -> MediaItem | None:
        """Return cached MediaItem if `(path, size, mtime_ns)` matches disk stat, else None."""
        p = Path(file_path).resolve()
        try:
            st = p.stat()
        except OSError:
            return None
        with self._db_lock:
            row = self._conn.execute(
                "SELECT * FROM media_items WHERE path = ?;",
                (str(p),),
            ).fetchone()
        if row is None:
            return None
        if int(row["size"]) != st.st_size or int(row["mtime_ns"]) != st.st_mtime_ns:
            return None
        return self._row_to_item(row)

    @staticmethod
    def _is_transient_access_error(it: MediaItem) -> bool:
        if it.status != MediaStatus.CORRUPT or not it.error_msg:
            return False
        msg = it.error_msg.lower()
        return (
            "permission denied" in msg
            or "errno 13" in msg
            or "winerror 32" in msg
            or "winerror 5" in msg
            or "access is denied" in msg
            or "unable to allocate" in msg
            or "memoryerror" in msg
        )

    def upsert_items(self, items: Iterable[MediaItem]) -> list[MediaItem]:
        """Batch-upsert items inside a single SQLite transaction to minimize SSD writes."""
        item_list = [it for it in items if not self._is_transient_access_error(it)]
        if not item_list:
            return []

        sql = """
            INSERT INTO media_items (
                path, media_type, size, mtime_ns, duration_sec,
                width, height, status, error_msg, timestamps_blob, hashes_blob
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                media_type = excluded.media_type,
                size = excluded.size,
                mtime_ns = excluded.mtime_ns,
                duration_sec = excluded.duration_sec,
                width = excluded.width,
                height = excluded.height,
                status = excluded.status,
                error_msg = excluded.error_msg,
                timestamps_blob = excluded.timestamps_blob,
                hashes_blob = excluded.hashes_blob;
        """
        params = []
        for it in item_list:
            ts_arr = np.asarray(it.timestamps, dtype="<f4")
            h_arr = np.asarray(it.hashes, dtype="<u8")
            params.append(
                (
                    it.path,
                    str(it.media_type),
                    int(it.size),
                    int(it.mtime_ns),
                    float(it.duration_sec),
                    int(it.width),
                    int(it.height),
                    str(it.status),
                    it.error_msg,
                    ts_arr.tobytes(),
                    h_arr.tobytes(),
                )
            )

        with self._db_lock:
            with self._conn:
                self._conn.executemany(sql, params)
                paths = [it.path for it in item_list]
                placeholders = ",".join("?" for _ in paths)
                rows = self._conn.execute(
                    f"SELECT id, path FROM media_items WHERE path IN ({placeholders});",
                    paths,
                ).fetchall()
                id_map = {str(r["path"]): int(r["id"]) for r in rows}
                for it in item_list:
                    it.item_id = id_map.get(it.path)
        return item_list

    def get_stage2_cosine(
        self, path_a: str, mtime_a: int, path_b: str, mtime_b: int, offset_sec: float
    ) -> float | None:
        if path_a > path_b:
            path_a, path_b = path_b, path_a
            mtime_a, mtime_b = mtime_b, mtime_a
            offset_sec = -offset_sec
        offset_milli = int(round(offset_sec * 1000.0))
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT cosine FROM stage2_cache
                WHERE path_a = ? AND mtime_a = ? AND path_b = ? AND mtime_b = ? AND offset_milli = ?;
                """,
                (path_a, mtime_a, path_b, mtime_b, offset_milli),
            ).fetchone()
        return float(row["cosine"]) if row is not None else None

    def save_stage2_cosine(
        self,
        path_a: str,
        mtime_a: int,
        path_b: str,
        mtime_b: int,
        offset_sec: float,
        cosine: float,
    ) -> None:
        if path_a > path_b:
            path_a, path_b = path_b, path_a
            mtime_a, mtime_b = mtime_b, mtime_a
            offset_sec = -offset_sec
        offset_milli = int(round(offset_sec * 1000.0))
        with self._db_lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO stage2_cache (
                        path_a, mtime_a, path_b, mtime_b, offset_milli, cosine
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (path_a, mtime_a, path_b, mtime_b, offset_milli, float(cosine)),
                )

    def load_all_stage2_map(self) -> dict[tuple[str, int, str, int, int], float]:
        with self._db_lock:
            rows = self._conn.execute("SELECT * FROM stage2_cache;").fetchall()
        return {
            (
                str(r["path_a"]),
                int(r["mtime_a"]),
                str(r["path_b"]),
                int(r["mtime_b"]),
                int(r["offset_milli"]),
            ): float(r["cosine"])
            for r in rows
        }

    # --- Stream Probe Metadata Cache ---

    def load_stream_meta_map(self) -> dict[str, StoredStreamMeta]:
        with self._db_lock:
            rows = self._conn.execute("SELECT * FROM media_stream_meta;").fetchall()
        return {
            str(r["path"]): StoredStreamMeta(
                path=str(r["path"]),
                size=int(r["size"]),
                mtime_ns=int(r["mtime_ns"]),
                has_audio=bool(r["has_audio"]),
                audio_codec=str(r["audio_codec"]),
                video_codec=str(r["video_codec"]),
                fps=float(r["fps"]),
                bitrate_kbps=int(r["bitrate_kbps"]),
                active_width=int(r["active_width"]),
                active_height=int(r["active_height"]),
                nlink=int(r["nlink"]),
                fast_hash=str(r["fast_hash"]),
            )
            for r in rows
        }

    def upsert_stream_meta(self, metas: Iterable[StoredStreamMeta]) -> None:
        rows = [
            (
                m.path,
                m.size,
                m.mtime_ns,
                1 if m.has_audio else 0,
                m.audio_codec,
                m.video_codec,
                m.fps,
                m.bitrate_kbps,
                m.active_width,
                m.active_height,
                m.nlink,
                m.fast_hash,
            )
            for m in metas
        ]
        if not rows:
            return
        with self._db_lock:
            with self._conn:
                self._conn.executemany(
                    """
                    INSERT OR REPLACE INTO media_stream_meta (
                        path, size, mtime_ns, has_audio, audio_codec, video_codec,
                        fps, bitrate_kbps, active_width, active_height, nlink, fast_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    rows,
                )

    # --- Whitelist (`ignored_pairs`) & Canonical Overrides ---

    def add_ignored_pairs(
        self,
        entries: Sequence[tuple[str, str, str, str, str, str]],
    ) -> None:
        """Insert `(pair_key, group_id, path_a, path_b, created_at, reason)` tuples."""
        if not entries:
            return
        with self._conn:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO ignored_pairs (
                    pair_key, group_id, path_a, path_b, created_at, reason
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                entries,
            )

    def remove_ignored_group(self, group_id: str) -> int:
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM ignored_pairs WHERE group_id = ?;", (group_id,)
            )
            return int(cur.rowcount)

    def list_ignored_pairs(self) -> list[dict]:
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT * FROM ignored_pairs ORDER BY created_at DESC;"
            ).fetchall()
        return [dict(r) for r in rows]

    def load_ignored_pair_keys(self) -> set[str]:
        with self._db_lock:
            rows = self._conn.execute("SELECT pair_key FROM ignored_pairs;").fetchall()
        return {str(r["pair_key"]) for r in rows}

    def set_canonical_override(
        self, cluster_key: str, canonical_path: str, updated_at: str
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO canonical_overrides (
                    cluster_key, canonical_path, updated_at
                ) VALUES (?, ?, ?);
                """,
                (cluster_key, canonical_path, updated_at),
            )

    def delete_canonical_override(self, cluster_key: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM canonical_overrides WHERE cluster_key = ?;", (cluster_key,)
            )

    def load_canonical_overrides(self) -> dict[str, str]:
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT cluster_key, canonical_path FROM canonical_overrides;"
            ).fetchall()
        return {str(r["cluster_key"]): str(r["canonical_path"]) for r in rows}

    # --- Quarantine Two-Phase Write-Ahead Intent ---

    def create_pending_quarantine_batch(
        self,
        batch_id: str,
        created_at: str,
        quarantine_dir: str,
        items: Sequence[tuple[str, int, str, str, str, int, int, str]],
    ) -> None:
        """
        Phase 1 Write-Ahead Intent: commit batch + all pending item rows BEFORE moving any file on disk.
        Each item tuple: `(cluster_key, item_id, orig_path, quarantine_path, survivor_path, size, mtime_ns, fast_hash)`
        """
        total_bytes = sum(int(t[5]) for t in items)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO quarantine_batches (
                    batch_id, created_at, quarantine_dir, files_count, total_bytes, status
                ) VALUES (?, ?, ?, ?, ?, 'pending');
                """,
                (batch_id, created_at, quarantine_dir, len(items), total_bytes),
            )
            self._conn.executemany(
                """
                INSERT INTO quarantine_items (
                    batch_id, cluster_key, item_id, orig_path, quarantine_path,
                    survivor_path, size, mtime_ns, fast_hash, status, error_msg
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '');
                """,
                [(batch_id, *t) for t in items],
            )

    def update_quarantine_item_status(
        self, batch_id: str, item_id: int, status: str, error_msg: str = ""
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE quarantine_items
                SET status = ?, error_msg = ?
                WHERE batch_id = ? AND item_id = ?;
                """,
                (status, error_msg, batch_id, item_id),
            )

    def update_quarantine_batch_status(
        self, batch_id: str, status: str, files_count: int | None = None, total_bytes: int | None = None
    ) -> None:
        with self._conn:
            if files_count is not None and total_bytes is not None:
                self._conn.execute(
                    """
                    UPDATE quarantine_batches
                    SET status = ?, files_count = ?, total_bytes = ?
                    WHERE batch_id = ?;
                    """,
                    (status, files_count, total_bytes, batch_id),
                )
            else:
                self._conn.execute(
                    "UPDATE quarantine_batches SET status = ? WHERE batch_id = ?;",
                    (status, batch_id),
                )

    def get_quarantine_batch(self, batch_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM quarantine_batches WHERE batch_id = ?;", (batch_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def get_quarantine_batch_items(self, batch_id: str) -> list[dict]:
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT * FROM quarantine_items WHERE batch_id = ? ORDER BY id ASC;",
                (batch_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_quarantine_batches(self) -> list[dict]:
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT * FROM quarantine_batches ORDER BY created_at DESC;"
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["items"] = self.get_quarantine_batch_items(str(r["batch_id"]))
                out.append(d)
        return out

    def load_active_quarantined_paths(self) -> set[str]:
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT orig_path FROM quarantine_items WHERE status = 'moved';"
            ).fetchall()
        return {str(r["orig_path"]) for r in rows}

    def reconcile_pending_quarantine_items(self) -> None:
        """Recover crashed `pending` moves on startup by checking disk reality."""
        rows = self._conn.execute(
            "SELECT batch_id, item_id, orig_path, quarantine_path FROM quarantine_items WHERE status = 'pending';"
        ).fetchall()
        if not rows:
            return
        affected_batches: set[str] = set()
        for r in rows:
            bid = str(r["batch_id"])
            iid = int(r["item_id"])
            orig = Path(str(r["orig_path"]))
            qpath = Path(str(r["quarantine_path"]))
            affected_batches.add(bid)
            if qpath.is_file() and not orig.exists():
                self.update_quarantine_item_status(bid, iid, "moved")
            elif orig.is_file():
                self.update_quarantine_item_status(
                    bid, iid, "failed", "Aborted before move completed"
                )
            else:
                self.update_quarantine_item_status(
                    bid, iid, "failed", "Neither orig nor quarantine file found"
                )
        for bid in affected_batches:
            items = self.get_quarantine_batch_items(bid)
            moved = [x for x in items if x["status"] == "moved"]
            st = "active" if len(moved) == len(items) else ("partial" if moved else "failed")
            self.update_quarantine_batch_status(
                bid, st, len(moved), sum(int(x["size"]) for x in moved)
            )
