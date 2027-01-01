"""Shared SQLite connection, migrations and transaction boundaries."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS transfer_throttles (
    service TEXT PRIMARY KEY,
    until_epoch REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id              TEXT PRIMARY KEY,
    direction       TEXT NOT NULL,
    service         TEXT NOT NULL,
    source_root     TEXT NOT NULL,
    target_root     TEXT NOT NULL,
    status          TEXT NOT NULL,
    config_json     TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_exclusions (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    reason TEXT NOT NULL,
    path TEXT NOT NULL,
    size_bytes INTEGER,
    PRIMARY KEY (job_id, reason, path)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS upload_baseline (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    remote_id TEXT NOT NULL,
    PRIMARY KEY(job_id, remote_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS items (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id                  TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    item_kind               TEXT NOT NULL,
    primary_path            TEXT NOT NULL,
    companion_path          TEXT,
    filename                TEXT NOT NULL,
    total_size_bytes        INTEGER NOT NULL,
    sha256                  TEXT,
    companion_sha256        TEXT,
    content_identifier      TEXT,
    captured_at             TEXT,
    status                  TEXT NOT NULL,
    skip_reason             TEXT,
    duplicate_of_path       TEXT,
    retry_count             INTEGER NOT NULL DEFAULT 0,
    next_retry_at           TEXT,
    remote_asset_id         TEXT,
    last_error_code         TEXT,
    last_error_user_message TEXT,
    last_error_message      TEXT,
    updated_at              TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_items_job_status ON items(job_id, status);
CREATE INDEX IF NOT EXISTS idx_items_job_sha256 ON items(job_id, sha256);
CREATE INDEX IF NOT EXISTS idx_items_retry ON items(job_id, status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_items_completed_sha ON items(status, sha256);

CREATE TABLE IF NOT EXISTS smart_plans (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    sources TEXT NOT NULL,
    options TEXT NOT NULL,
    revision TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS smart_collections (
    account TEXT NOT NULL, remote_id TEXT NOT NULL, backup_id TEXT NOT NULL,
    folder TEXT NOT NULL, filename TEXT NOT NULL, origin INTEGER NOT NULL,
    favorite INTEGER, date_status TEXT, album_status TEXT, favorite_status TEXT,
    linked_remote_id TEXT,
    PRIMARY KEY(account,remote_id,backup_id,folder,origin)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS smart_operations (
    account TEXT NOT NULL, op_key TEXT NOT NULL,
    status TEXT NOT NULL, remote_id TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(account,op_key)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS download_parts (
    item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    file_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS upload_review (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    mode TEXT NOT NULL DEFAULT 'auto',
    recovered INTEGER NOT NULL DEFAULT 0,
    started REAL,
    step INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS attempts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id             INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    attempt_no          INTEGER NOT NULL,
    started_at          TEXT NOT NULL,
    finished_at         TEXT,
    http_status         INTEGER,
    error_class         TEXT,
    bytes_transferred   INTEGER NOT NULL DEFAULT 0,
    detail              TEXT
);

CREATE INDEX IF NOT EXISTS idx_attempts_item ON attempts(item_id);

CREATE TABLE IF NOT EXISTS remote_index (
    service             TEXT NOT NULL,
    remote_asset_id     TEXT NOT NULL,
    filename            TEXT NOT NULL,
    size_bytes          INTEGER NOT NULL,
    checksum            TEXT,
    created_at          TEXT,
    media_type          TEXT NOT NULL DEFAULT 'photo',
    album               TEXT,
    is_live_photo       INTEGER NOT NULL DEFAULT 0,
    indexed_at          TEXT NOT NULL,
    PRIMARY KEY (service, remote_asset_id)
);

CREATE INDEX IF NOT EXISTS idx_remote_match ON remote_index(service, size_bytes, filename);
CREATE INDEX IF NOT EXISTS idx_remote_checksum ON remote_index(service, checksum);

CREATE TABLE IF NOT EXISTS catalog_state (
    service TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    checked_at TEXT NOT NULL
);

-- A quick check must not change the revision used by download selections.
CREATE TABLE IF NOT EXISTS catalog_checks (
    service TEXT PRIMARY KEY REFERENCES catalog_state(service) ON DELETE CASCADE,
    verified_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resource_hashes (
    service TEXT NOT NULL,
    account_key TEXT NOT NULL,
    remote_asset_id TEXT NOT NULL,
    variant TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY (service, account_key, remote_asset_id, variant)
);
CREATE INDEX IF NOT EXISTS idx_resource_hashes_digest
    ON resource_hashes(service, account_key, sha256);

CREATE TABLE IF NOT EXISTS file_hash_cache (
    normalized_path     TEXT PRIMARY KEY,
    size_bytes          INTEGER NOT NULL,
    mtime_ns            INTEGER NOT NULL,
    sha256              TEXT NOT NULL,
    cached_at           TEXT NOT NULL
);
"""


class Database:
    """Thread-safe SQLite WAL repository for all persistent lllarge state."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=10.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self._init_schema()

    def _configure(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA synchronous = NORMAL;")
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA_SQL)
            # Additive migrations also run on databases created by earlier binaries.
            additions = {
                "transfer_throttles": {
                    "http_status": "INTEGER",
                    "auto_hold_until": "REAL NOT NULL DEFAULT 0",
                    "last_503": "REAL NOT NULL DEFAULT 0",
                },
                "jobs": {"closed_at": "TEXT", "audit": "TEXT", "baseline_ready": "INTEGER"},
                "items": {
                    "smart_json": "TEXT",
                    "companion_remote_asset_id": "TEXT",
                    "remote_fingerprint": "TEXT",
                    "upload_uncertain": "INTEGER NOT NULL DEFAULT 0",
                    "audit_status": "TEXT",
                    "pending_master_id": "TEXT",
                    "pending_asset_id": "TEXT",
                },
                "remote_index": {
                    "live_video_size_bytes": "INTEGER",
                    "live_video_checksum": "TEXT",
                    "duration_seconds": "INTEGER",
                },
            }
            for table, columns in additions.items():
                present = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                for name, kind in columns.items():
                    if name not in present:
                        self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_uncertain_sha "
                "ON items(sha256) WHERE upload_uncertain = 1"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_saved_registrations "
                "ON items(job_id, next_retry_at) WHERE status='retry_wait' "
                "AND last_error_code='RegistrationDeferred'"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pending_confirmations "
                "ON items(job_id, status, next_retry_at) WHERE pending_asset_id IS NOT NULL"
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def trim_idle_wal(self) -> None:
        """Return checkpointed space to the filesystem without waiting for other readers."""
        with self._lock:
            timeout = self._conn.execute("PRAGMA busy_timeout").fetchone()[0]
            try:
                self._conn.execute("PRAGMA busy_timeout=0")
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            except sqlite3.OperationalError:
                # The catalog has already committed. Leave the WAL to SQLite if busy.
                pass
            finally:
                self._conn.execute(f"PRAGMA busy_timeout={int(timeout)}")

    @contextmanager
    def transaction(self):
        with self._lock:
            with self._conn:
                yield self._conn
