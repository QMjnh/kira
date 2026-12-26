"""Local SQLite state that is not part of the library folders themselves.

Shoot manifests on the library drive are the source of truth for photos and
versions. This database only holds what can be rebuilt or re-checked: cloud
replica status, import receipts, the iPad outbox, review items and caches.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS receipts (
    source_key TEXT PRIMARY KEY, sha256 TEXT NOT NULL, imported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS signatures (sha256 TEXT PRIMARY KEY, frequency TEXT NOT NULL, difference TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS edit_pixels (sha256 TEXT PRIMARY KEY, pixels TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS review (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL,
    payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY, shoot_id TEXT NOT NULL, photo_id TEXT NOT NULL, file_name TEXT NOT NULL,
    state TEXT NOT NULL, queued_at TEXT NOT NULL, sent_at TEXT
);
CREATE TABLE IF NOT EXISTS ipad_photo_saves (
    item_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ipad_replacements (
    item_id TEXT NOT NULL, edit_sha TEXT NOT NULL, status TEXT NOT NULL, saved INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (item_id, edit_sha)
);
CREATE TABLE IF NOT EXISTS trash (
    id TEXT PRIMARY KEY, shoot_id TEXT NOT NULL, relative_path TEXT NOT NULL, trash_path TEXT NOT NULL,
    sha256 TEXT NOT NULL, deleted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drive_files (
    relative_path TEXT PRIMARY KEY, file_id TEXT NOT NULL, sha256 TEXT NOT NULL, verified_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drive_folders (relative_path TEXT PRIMARY KEY, folder_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS drive_archives (
    shoot_id TEXT PRIMARY KEY, file_id TEXT NOT NULL, relative_path TEXT NOT NULL,
    fingerprint TEXT NOT NULL, sha256 TEXT NOT NULL, verified_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drive_members (
    shoot_id TEXT NOT NULL, member TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(shoot_id, member)
);
CREATE INDEX IF NOT EXISTS drive_members_sha ON drive_members(sha256);
CREATE VIEW IF NOT EXISTS drive_sources AS
    SELECT sha256, file_id, NULL AS member, NULL AS archive_sha FROM drive_files
    UNION ALL
    SELECT m.sha256, a.file_id, m.member, a.sha256 FROM drive_members m JOIN drive_archives a USING(shoot_id);
CREATE TABLE IF NOT EXISTS gphotos (
    sha256 TEXT PRIMARY KEY, state TEXT NOT NULL, media_key TEXT, dedup_key TEXT,
    archived INTEGER NOT NULL DEFAULT 0, via TEXT NOT NULL, checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gphotos_uploads (
    sha256 TEXT PRIMARY KEY, media_item_id TEXT NOT NULL, album_id TEXT, uploaded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ghash (sha256 TEXT PRIMARY KEY, google_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS source_hashes (
    path TEXT PRIMARY KEY, folder TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL, hashed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trash_reasons (trash_id TEXT PRIMARY KEY, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gp_downloads (
    media_key TEXT PRIMARY KEY, dedup_key TEXT NOT NULL, sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gp_items (
    media_key TEXT PRIMARY KEY, dedup_key TEXT NOT NULL, taken_ms INTEGER, local_time TEXT,
    thumbnail_url TEXT NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL, video INTEGER NOT NULL,
    archived INTEGER NOT NULL, owned INTEGER NOT NULL, file_name TEXT, size INTEGER, original_quality INTEGER,
    status TEXT NOT NULL DEFAULT 'unmatched', match TEXT, seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS gp_items_hash_size ON gp_items(dedup_key, size);
-- Google Photos items the user set aside as not for the library. Kept across rescans.
CREATE TABLE IF NOT EXISTS gp_skipped (media_key TEXT PRIMARY KEY, skipped_at TEXT NOT NULL);
-- Where the grid tiles lie in the files on the library drive, see preview_cache.py.
CREATE TABLE IF NOT EXISTS tiles (
    folder TEXT NOT NULL, key TEXT NOT NULL, pack TEXT NOT NULL, start INTEGER NOT NULL, length INTEGER NOT NULL,
    PRIMARY KEY (folder, key)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS tiles_in_order ON tiles(folder, pack, start);
CREATE INDEX IF NOT EXISTS drive_files_sha ON drive_files(sha256);
CREATE INDEX IF NOT EXISTS source_hashes_folder ON source_hashes(folder);
"""

# Run once on a database from Kira 1.0.0 or earlier. Receipts without a prefix could come from a partial
# byte sample, so they go, and so does every scanned hash that could have been copied from one.
UPGRADE = """
BEGIN;
DELETE FROM source_hashes WHERE EXISTS (
    SELECT 1 FROM receipts r
    WHERE r.source_key = source_hashes.path || '|' || source_hashes.size || '|' || source_hashes.mtime_ns
      AND r.imported_at <= source_hashes.hashed_at AND r.sha256 = source_hashes.sha256
);
DELETE FROM receipts WHERE source_key NOT LIKE 'sha256|%';
DROP TABLE IF EXISTS gphotos_albums;
PRAGMA user_version=1;
COMMIT;
"""


class StateDB:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.connection = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        with self.lock:
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute("PRAGMA synchronous=NORMAL")
            self.connection.execute("PRAGMA temp_store=MEMORY")
            self.connection.executescript(SCHEMA)
            if self.connection.execute("PRAGMA user_version").fetchone()[0] < 1:
                self.connection.executescript(UPGRADE)
            self.connection.commit()

    def execute(self, sql: str, parameters: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            rows = self.connection.execute(sql, parameters).fetchall()
            self.connection.commit()
            return rows

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        with self.lock:
            self.connection.executemany(sql, rows)
            self.connection.commit()

    @staticmethod
    def receipt_key(path: str | Path, size: int, mtime_ns: int) -> str:
        return f"sha256|{path}|{size}|{mtime_ns}"

    def import_receipts(self, root: Path) -> dict[str, str]:
        prefix = "sha256|" + os.path.join(str(root), "")
        return {
            row["source_key"]: row["sha256"]
            for row in self.execute(
                "SELECT source_key, sha256 FROM receipts WHERE source_key >= ? AND source_key < ?",
                (prefix, prefix + "\uffff"),
            )
        }

    def scanned_hashes(self, root: Path) -> dict[str, tuple[int, int, str]]:
        prefix = os.path.join(str(root), "")
        return {
            row["path"]: (row["size"], row["mtime_ns"], row["sha256"])
            for row in self.execute(
                "SELECT path, size, mtime_ns, sha256 FROM source_hashes WHERE path >= ? AND path < ?",
                (prefix, prefix + "\uffff"),
            )
        }

    def save_scans(self, rows: list[tuple]) -> None:
        self.executemany("INSERT OR REPLACE INTO source_hashes VALUES (?,?,?,?,?,?)", rows)

    def get(self, key: str, default: str = "") -> str:
        rows = self.execute("SELECT value FROM kv WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    def set(self, key: str, value: str) -> None:
        self.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, value))

    def close(self) -> None:
        with self.lock:
            self.connection.close()
