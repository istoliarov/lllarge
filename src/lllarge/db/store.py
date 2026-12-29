"""Crash-safe SQLite (WAL) StateStore for jobs, items, attempts, remote index, and hash cache."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lllarge.models import (
    AttemptRecord,
    Direction,
    ItemRecord,
    ItemStatus,
    JobRecord,
    JobStatus,
    PaginatedItems,
    RemoteAsset,
    ServiceName,
)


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

CREATE TABLE IF NOT EXISTS download_parts (
    item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    file_id TEXT NOT NULL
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


class StateStore:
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
                    "http_status": "INTEGER", "auto_hold_until": "REAL NOT NULL DEFAULT 0",
                    "last_503": "REAL NOT NULL DEFAULT 0",
                },
                "jobs": {"closed_at": "TEXT", "audit": "TEXT", "baseline_ready": "INTEGER"},
                "items": {
                    "companion_remote_asset_id": "TEXT",
                    "remote_fingerprint": "TEXT",
                    "upload_uncertain": "INTEGER NOT NULL DEFAULT 0",
                    "audit_status": "TEXT",
                    "pending_master_id": "TEXT",
                    "pending_asset_id": "TEXT",
                },
                "remote_index": {"live_video_size_bytes": "INTEGER", "live_video_checksum": "TEXT"},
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

    # ------------------------------------------------------------------
    # Crash recovery
    # ------------------------------------------------------------------
    def recover_interrupted_jobs(self, job_id: str | None = None) -> int:
        """Reset any in_progress/verifying items back to queued and running jobs to paused."""
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE items
                SET status = 'queued', updated_at = ?,
                    upload_uncertain = job_id IN (SELECT id FROM jobs WHERE direction='upload')
                WHERE status IN ('in_progress', 'verifying')
                  AND (? IS NULL OR job_id = ?)
                """,
                (now, job_id, job_id),
            )
            conn.execute(
                """
                UPDATE jobs
                SET status = 'paused', updated_at = ?
                WHERE status = 'running' AND (? IS NULL OR id = ?)
                """,
                (now, job_id, job_id),
            )
            return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    def create_job(
        self,
        *,
        direction: Direction,
        service: ServiceName,
        source_root: str,
        target_root: str,
        status: JobStatus = "draft",
        config: dict[str, Any] | None = None,
        job_id: str | None = None,
    ) -> JobRecord:
        jid = job_id or uuid.uuid4().hex[:8]
        now = utc_now_iso()
        cfg = json.dumps(config or {}, ensure_ascii=False)
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    id, direction, service, source_root, target_root,
                    status, config_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (jid, direction, service, source_root, target_root, status, cfg, now, now),
            )
        return self.get_job(jid)  # type: ignore[return-value]

    def update_job_status(self, job_id: str, status: JobStatus) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, updated_at = ? WHERE id = ?",
                (status, utc_now_iso(), job_id),
            )

    def _hydrate_job(self, row: sqlite3.Row, conn: sqlite3.Connection) -> JobRecord:
        stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_items,
                SUM(
                    CASE WHEN status IN ('queued','in_progress','verifying','retry_wait')
                    THEN 1 ELSE 0 END
                ) AS queued_items,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_items,
                SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped_items,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_items,
                COALESCE(SUM(total_size_bytes), 0) AS total_bytes,
                COALESCE(
                    SUM(CASE WHEN status != 'skipped' THEN total_size_bytes ELSE 0 END), 0
                ) AS transfer_bytes,
                COALESCE(
                    SUM(CASE WHEN status = 'completed' THEN total_size_bytes ELSE 0 END), 0
                ) AS transferred_bytes,
                -- A registered original needs confirmation only. A Live Photo
                -- still can also have a video that has yet to be sent.
                SUM(CASE WHEN status IN ('queued','in_progress','verifying','retry_wait')
                    AND (pending_asset_id IS NULL
                         OR (item_kind = 'live_photo_pair' AND remote_asset_id IS NULL))
                    THEN total_size_bytes ELSE 0 END) AS queued_bytes
            FROM items
            WHERE job_id = ?
            """,
            (row["id"],),
        ).fetchone()
        return JobRecord(
            id=row["id"],
            direction=row["direction"],
            service=row["service"],
            source_root=row["source_root"],
            target_root=row["target_root"],
            status=row["status"],
            config_json=row["config_json"],
            audit=json.loads(row["audit"]) if row["audit"] else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            total_items=int(stats["total_items"] or 0),
            queued_items=int(stats["queued_items"] or 0),
            completed_items=int(stats["completed_items"] or 0),
            skipped_items=int(stats["skipped_items"] or 0),
            failed_items=int(stats["failed_items"] or 0),
            total_bytes=int(stats["total_bytes"] or 0),
            transfer_bytes=int(stats["transfer_bytes"] or 0),
            transferred_bytes=int(stats["transferred_bytes"] or 0),
            queued_bytes=int(stats["queued_bytes"] or 0),
        )

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id = ? AND closed_at IS NULL", (job_id,)
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_job(row, self._conn)

    def close_job(self, job_id: str) -> None:
        """Hide a finished job, keeping prior uploads and unresolved writes for future scans."""
        with self.transaction() as conn:
            changed = conn.execute(
                """UPDATE jobs SET closed_at = ?
                   WHERE id = ? AND closed_at IS NULL AND status IN ('completed', 'cancelled')""",
                (utc_now_iso(), job_id),
            )
            if changed.rowcount:
                conn.execute("DELETE FROM upload_baseline WHERE job_id=?", (job_id,))
            if not changed.rowcount:
                if not conn.execute(
                    "SELECT 1 FROM jobs WHERE id = ? AND closed_at IS NULL", (job_id,)
                ).fetchone():
                    raise KeyError(job_id)
                raise ValueError("Сначала завершите или отмените задачу.")

    def latest_transfer(self, previous: JobRecord | None = None) -> JobRecord | None:
        """Prefer the running transfer, otherwise the last visible transfer."""
        with self._lock:
            row = self._conn.execute(
                """SELECT * FROM jobs WHERE closed_at IS NULL
                   AND status IN ('running', 'paused', 'paused_auth', 'completed', 'cancelled')
                   ORDER BY (status = 'running') DESC, updated_at DESC, rowid DESC LIMIT 1"""
            ).fetchone()
            if row is None:
                return None
            # An idle tray shouldn't recount a large, unchanged queue on every tick.
            if (previous and row["status"] != "running" and previous.id == row["id"]
                    and previous.status == row["status"]
                    and previous.updated_at == row["updated_at"]):
                return previous
            return self._hydrate_job(row, self._conn)

    def list_jobs(self, limit: int = 50) -> list[JobRecord]:
        """Keep unconfirmed UI previews out of the job list, except for scan errors."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM jobs
                WHERE closed_at IS NULL AND (
                    status NOT IN ('scanning', 'ready')
                    OR COALESCE(json_extract(config_json, '$.preview'), 0) = 0
                    OR EXISTS (SELECT 1 FROM items WHERE job_id = jobs.id AND status = 'failed')
                )
                ORDER BY created_at DESC, rowid DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._hydrate_job(r, self._conn) for r in rows]

    # ------------------------------------------------------------------
    # Items
    # ------------------------------------------------------------------
    def add_items_bulk(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now = utc_now_iso()
        rows = (
            (
                it["job_id"],
                it.get("item_kind", "file"),
                it["primary_path"],
                it.get("companion_path"),
                it["filename"],
                int(it["total_size_bytes"]),
                it.get("sha256"),
                it.get("companion_sha256"),
                it.get("content_identifier"),
                it.get("captured_at"),
                it.get("status", "queued"),
                it.get("skip_reason"),
                it.get("duplicate_of_path"),
                int(it.get("retry_count", 0)),
                it.get("next_retry_at"),
                it.get("remote_asset_id"),
                it.get("remote_fingerprint"),
                it.get("last_error_code"),
                it.get("last_error_user_message"),
                it.get("last_error_message"),
                now,
            )
            for it in items
        )
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO items (
                    job_id, item_kind, primary_path, companion_path, filename,
                    total_size_bytes, sha256, companion_sha256, content_identifier,
                    captured_at, status, skip_reason, duplicate_of_path,
                    retry_count, next_retry_at, remote_asset_id, remote_fingerprint,
                    last_error_code, last_error_user_message, last_error_message,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(items)

    def throttle_until(self, service: ServiceName) -> float:
        return self.transfer_throttle(service)[0]

    def transfer_throttle(self, service: ServiceName) -> tuple[float, int | None]:
        with self._lock:
            row = self._conn.execute(
                "SELECT until_epoch, http_status FROM transfer_throttles WHERE service = ?",
                (service,),
            ).fetchone()
            return (float(row[0]), row[1]) if row else (0.0, None)

    def remember_throttle(
        self, service: ServiceName, until_epoch: float, http_status: int | None = None
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO transfer_throttles(service, until_epoch, http_status) VALUES (?, ?, ?)
                ON CONFLICT(service) DO UPDATE
                SET until_epoch = excluded.until_epoch, http_status = excluded.http_status
                WHERE excluded.until_epoch > until_epoch
                """,
                (service, until_epoch, http_status),
            )

    def auto_recovery(self, service: ServiceName) -> tuple[float, float]:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_503, auto_hold_until FROM transfer_throttles WHERE service=?",
                (service,),
            ).fetchone()
            return (row[0], row[1]) if row else (0.0, 0.0)

    def remember_auto_recovery(self, service: ServiceName, now: float, until: float) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO transfer_throttles(service, until_epoch, last_503, auto_hold_until)
                   VALUES (?, 0, ?, ?) ON CONFLICT(service) DO UPDATE
                   SET last_503=excluded.last_503,
                       auto_hold_until=MAX(auto_hold_until, excluded.auto_hold_until)""",
                (service, now, until),
            )

    def remember_upload_receipt(self, item_id: int, master_id: str, asset_id: str) -> None:
        """Persist both IDs before releasing a sender, never as a completed asset."""
        with self.transaction() as conn:
            conn.execute(
                """UPDATE items SET upload_uncertain = 1, pending_master_id = ?,
                   pending_asset_id = ? WHERE id = ?""",
                (master_id, asset_id, item_id),
            )

    def update_plan_matches(self, changes: list[tuple[str, int]]) -> None:
        with self.transaction() as conn:
            conn.executemany(
                """UPDATE items SET remote_asset_id=?, status='skipped',
                   skip_reason='already_in_icloud', duplicate_of_path=NULL
                   WHERE id=? AND upload_uncertain=0 AND pending_asset_id IS NULL
                   AND status IN ('queued','retry_wait')
                """, changes,
            )

    def prepare_audit(self, job: JobRecord, account: str, *, capture: bool) -> None:
        """Keep only IDs, never a second copy of the catalog. Preserve them across pauses."""
        with self.transaction() as conn:
            if not self.catalog_stamp(job.service, account):
                raise ValueError("Каталог аккаунта изменился.")
            if capture and conn.execute(
                "UPDATE jobs SET baseline_ready=1 WHERE id=? AND baseline_ready IS NULL",
                (job.id,),
            ).rowcount:
                conn.execute(
                    "INSERT INTO upload_baseline SELECT ?, remote_asset_id FROM remote_index "
                    "WHERE service=?", (job.id, job.service),
                )
            conn.execute("UPDATE jobs SET audit=NULL WHERE id=?", (job.id,))

    def baseline(self, job_id: str) -> set[str] | None:
        with self._lock:
            if not self._conn.execute(
                "SELECT baseline_ready FROM jobs WHERE id=?", (job_id,)
            ).fetchone()[0]:
                return None
            return {r[0] for r in self._conn.execute(
                "SELECT remote_id FROM upload_baseline WHERE job_id=?", (job_id,)
            )}

    def save_audit(
        self, job_id: str, counts: dict[str, int], results: list[tuple[str, int]],
    ) -> None:
        with self.transaction() as conn:
            conn.executemany("UPDATE items SET audit_status=? WHERE id=?", results)
            conn.execute("UPDATE jobs SET audit=? WHERE id=?", (json.dumps(counts), job_id))

    def mark_upload_uncertain(self, item_id: int) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE items SET upload_uncertain = 1 WHERE id = ?", (item_id,))

    def queue_live_video(self, item_id: int, still_id: str) -> None:
        """Checkpoint the verified still and release the pair for its next component."""
        with self.transaction() as conn:
            updated = conn.execute(
                """UPDATE items SET status = 'queued', remote_asset_id = ?,
                   pending_master_id = NULL, pending_asset_id = NULL, upload_uncertain = 0,
                   retry_count = 0, next_retry_at = NULL, last_error_code = NULL,
                   last_error_user_message = NULL,
                   last_error_message = NULL, updated_at = ?
                   WHERE id = ? AND item_kind = 'live_photo_pair'
                   AND status IN ('in_progress', 'verifying')
                   AND remote_asset_id IS NULL
                   AND (pending_asset_id IS NULL OR pending_asset_id = ?)
                """,
                (still_id, utc_now_iso(), item_id, still_id),
            )
            if updated.rowcount != 1:
                raise sqlite3.IntegrityError("Live Photo still checkpoint changed")

    def inherit_upload_checks(self, job_id: str) -> None:
        """A fresh scan of the same content must not bypass an unresolved crash."""
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE items AS dest SET upload_uncertain = 1,
                    remote_asset_id = src.still_id
                FROM (
                    SELECT i.sha256, i.companion_sha256, MAX(i.remote_asset_id) AS still_id
                    FROM items i JOIN jobs old ON i.job_id = old.id
                    JOIN jobs current ON current.id = ? AND current.service = old.service
                    WHERE i.upload_uncertain = 1 AND i.job_id != current.id
                      AND old.direction = 'upload' AND current.direction = 'upload'
                      AND json_extract(old.config_json, '$.account_key')
                          IS json_extract(current.config_json, '$.account_key')
                    GROUP BY i.sha256, i.companion_sha256
                ) src
                WHERE dest.job_id = ? AND dest.status = 'queued'
                  AND dest.sha256 = src.sha256 AND dest.companion_sha256 IS src.companion_sha256
                """,
                (job_id, job_id),
            )

    def _row_to_item(self, row: sqlite3.Row) -> ItemRecord:
        return ItemRecord(**dict(row))

    def get_item(self, item_id: int) -> ItemRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            return self._row_to_item(row) if row else None

    def pending_upload_states(self, service: ServiceName) -> dict[int, tuple[str, str]]:
        """Local IDs are used only to distinguish pre-existing waits from new ones."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT i.id, i.last_error_code, CASE
                       WHEN i.status='verifying' THEN 'verification'
                       WHEN i.pending_asset_id IS NOT NULL THEN 'confirmation'
                       WHEN i.upload_uncertain=1 THEN 'verification'
                       WHEN i.status='retry_wait' AND i.last_error_code='RegistrationDeferred'
                           THEN 'registration'
                   END AS phase
                   FROM jobs j JOIN items i ON i.job_id=j.id
                   WHERE j.service=? AND j.direction='upload' AND j.closed_at IS NULL
                     AND j.status NOT IN ('completed','cancelled')
                     AND i.status IN ('queued','retry_wait','in_progress','verifying')
                     AND (i.status='verifying' OR i.pending_asset_id IS NOT NULL
                          OR i.upload_uncertain=1 OR i.last_error_code='RegistrationDeferred')""",
                (service,),
            ).fetchall()
        reasons = {
            "ConfirmationTimeout": "timeout", "UploadConflict": "conflict",
            "ServiceUnavailableError": "unavailable", "UploadUnconfirmed": "unconfirmed",
            "TransientNetworkError": "network", "RateLimitError": "rate_limit",
            "RegistrationCheck": "unavailable",
        }
        return {
            row["id"]: (row["phase"], reasons.get(row["last_error_code"], "unknown"))
            for row in rows if row["phase"]
        }

    def pending_upload_summary(
        self, service: ServiceName, previous: frozenset[int],
    ) -> dict[str, dict[str, int]]:
        """Count only items still pending, even if their phase has changed."""
        totals = {"registration": 0, "confirmation": 0, "verification": 0}
        carried, new = totals.copy(), totals.copy()
        reasons: dict[str, int] = {}
        for item_id, (phase, reason) in self.pending_upload_states(service).items():
            totals[phase] += 1
            group = carried if item_id in previous else new
            group[phase] += 1
            if phase == "verification":
                reasons[reason] = reasons.get(reason, 0) + 1
        return {
            "pending_uploads": totals, "pending_previous": carried,
            "pending_since_start": new, "verification_reasons": reasons,
        }

    def get_next_runnable_item(self, job_id: str, *, probing: bool = False) -> ItemRecord | None:
        """Pick next queued or due retry_wait item deterministically."""
        with self._lock:
            # Give due, short-lived registrations the first slot after cooldown.
            # The payload itself lives only in the transport's session memory.
            now = datetime.now(UTC).isoformat(timespec="milliseconds")
            row = self._conn.execute(
                """SELECT * FROM items INDEXED BY idx_saved_registrations
                   WHERE job_id=? AND status='retry_wait'
                   AND last_error_code='RegistrationDeferred' AND next_retry_at<=?
                   ORDER BY next_retry_at, id LIMIT 1""", (job_id, now),
            ).fetchone()
            if row:
                return self._row_to_item(row)
            # Then check existing registrations before adding more writes.
            row = self._conn.execute(
                """SELECT * FROM items INDEXED BY idx_pending_confirmations
                   WHERE job_id = ? AND pending_asset_id IS NOT NULL
                   AND (status = 'queued' OR (status = 'retry_wait'
                        AND (next_retry_at IS NULL OR next_retry_at <= ?)))
                   ORDER BY id LIMIT 1""",
                (job_id, now),
            ).fetchone()
            if row:
                return self._row_to_item(row)
            # Due retries must not sit behind a whole new batch.
            retry = self._conn.execute(
                """
                SELECT * FROM items
                WHERE job_id = ? AND status = 'retry_wait'
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY next_retry_at, id LIMIT 1
                """,
                (job_id, now),
            ).fetchone()
            # Don't exhaust a single file's retry budget probing a service outage.
            # A local deferral didn't hit the server and is safe to probe with.
            if retry and (not probing or retry["last_error_code"] != "ServiceUnavailableError"):
                return self._row_to_item(retry)
            # The (job_id, status) index returns queued rows in rowid order.
            # Sorting the entire remaining queue per file is quadratic on large archives.
            row = self._conn.execute(
                "SELECT * FROM items WHERE job_id = ? AND status = 'queued' ORDER BY id LIMIT 1",
                (job_id,),
            ).fetchone()
            chosen = row or retry
            return self._row_to_item(chosen) if chosen else None

    def remember_download_part(self, item_id: int, file_id: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO download_parts(item_id, file_id) VALUES (?, ?)",
                (item_id, file_id),
            )

    def owns_download_part(self, item_id: int, file_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM download_parts WHERE item_id = ? AND file_id = ?",
                (item_id, file_id),
            ).fetchone() is not None

    def get_soonest_retry_time(self, job_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT MIN(next_retry_at) AS soonest
                FROM items
                WHERE job_id = ? AND status = 'retry_wait' AND next_retry_at IS NOT NULL
                """,
                (job_id,),
            ).fetchone()
            return row["soonest"] if row and row["soonest"] else None

    def update_item_status(
        self,
        item_id: int,
        status: ItemStatus,
        *,
        retry_count: int | None = None,
        next_retry_at: str | None = None,
        remote_asset_id: str | None = None,
        companion_remote_asset_id: str | None = None,
        error_code: str | None = None,
        error_user_message: str | None = None,
        error_message: str | None = None,
        clear_error: bool = False,
    ) -> None:
        sets = ["status = ?", "updated_at = ?"]
        if status == "completed":
            sets.extend(["upload_uncertain = 0", "pending_master_id = NULL",
                         "pending_asset_id = NULL"])
        vals: list[Any] = [status, utc_now_iso()]
        if retry_count is not None:
            sets.append("retry_count = ?")
            vals.append(retry_count)
        if next_retry_at is not None or clear_error:
            sets.append("next_retry_at = ?")
            vals.append(None if clear_error else next_retry_at)
        if remote_asset_id is not None:
            sets.append("remote_asset_id = ?")
            vals.append(remote_asset_id)
        if companion_remote_asset_id is not None:
            sets.append("companion_remote_asset_id = ?")
            vals.append(companion_remote_asset_id)
        if clear_error:
            sets.extend(
                [
                    "last_error_code = NULL",
                    "last_error_user_message = NULL",
                    "last_error_message = NULL",
                ]
            )
        else:
            if error_code is not None:
                sets.append("last_error_code = ?")
                vals.append(error_code)
            if error_user_message is not None:
                sets.append("last_error_user_message = ?")
                vals.append(error_user_message)
            if error_message is not None:
                sets.append("last_error_message = ?")
                vals.append(error_message)
        vals.append(item_id)
        with self.transaction() as conn:
            conn.execute(f"UPDATE items SET {', '.join(sets)} WHERE id = ?", vals)
            if status == "completed":
                conn.execute("DELETE FROM download_parts WHERE item_id = ?", (item_id,))

    def requeue_failed_items(
        self, job_id: str, item_ids: list[int] | None = None, *, confirm_resend: bool = False
    ) -> int:
        now = utc_now_iso()
        with self.transaction() as conn:
            if confirm_resend:
                if not item_ids or len(item_ids) != 1:
                    raise ValueError("Подтвердите отправку одного файла.")
                cur = conn.execute(
                    """
                    UPDATE items SET status = 'queued', retry_count = 0, next_retry_at = NULL,
                        last_error_code = NULL, last_error_user_message = NULL,
                        last_error_message = NULL, updated_at = ?, upload_uncertain = 0,
                        pending_master_id = NULL, pending_asset_id = NULL
                    WHERE job_id = ? AND status = 'failed' AND id = ? AND upload_uncertain = 1
                        AND last_error_code = 'UploadUnconfirmed'
                    """,
                    (now, job_id, item_ids[0]),
                )
                return int(cur.rowcount)
            if item_ids:
                placeholders = ",".join("?" for _ in item_ids)
                cur = conn.execute(
                    f"""
                    UPDATE items
                    SET status = 'queued', retry_count = 0, next_retry_at = NULL,
                        last_error_code = NULL, last_error_user_message = NULL,
                        last_error_message = NULL, updated_at = ?
                    WHERE job_id = ? AND status = 'failed' AND id IN ({placeholders})
                    """,
                    [now, job_id, *item_ids],
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE items
                    SET status = 'queued', retry_count = 0, next_retry_at = NULL,
                        last_error_code = NULL, last_error_user_message = NULL,
                        last_error_message = NULL, updated_at = ?
                    WHERE job_id = ? AND status = 'failed'
                    """,
                    (now, job_id),
                )
            return int(cur.rowcount)

    def list_items(
        self,
        job_id: str,
        *,
        tab: str | None = None,
        status: ItemStatus | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> PaginatedItems:
        where = ["job_id = ?"]
        params: list[Any] = [job_id]

        if status:
            where.append("status = ?")
            params.append(status)
        elif tab == "queue":
            where.append("status IN ('queued','in_progress','verifying','retry_wait','completed')")
        elif tab == "skips":
            where.append("status = 'skipped'")
        elif tab == "quarantine":
            where.append("status = 'failed'")

        if search:
            where.append("(filename LIKE ? OR primary_path LIKE ?)")
            like = f"%{search}%"
            params.extend([like, like])

        where_sql = " AND ".join(where)
        with self._lock:
            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM items WHERE {where_sql}", params
            ).fetchone()
            rows = self._conn.execute(
                f"""
                SELECT * FROM items
                WHERE {where_sql}
                ORDER BY
                  CASE status
                    WHEN 'in_progress' THEN 0
                    WHEN 'verifying' THEN 1
                    WHEN 'retry_wait' THEN 2
                    WHEN 'failed' THEN 3
                    WHEN 'queued' THEN 4
                    ELSE 5
                  END,
                  id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
        return PaginatedItems(
            total=int(total_row["cnt"]),
            limit=limit,
            offset=offset,
            items=[self._row_to_item(r) for r in rows],
        )

    def has_completed_sha256(
        self, sha256: str, *, service: str | None = None, companion_sha256: str | None = None,
        account_key: str | None = None,
    ) -> str | None:
        """Return primary_path if this content hash was already uploaded in any completed item."""
        with self._lock:
            if service:
                row = self._conn.execute(
                    """
                    SELECT i.primary_path
                    FROM items i
                    JOIN jobs j ON j.id = i.job_id
                    WHERE i.status = 'completed'
                      AND i.sha256 = ?
                      AND (? IS NULL OR i.companion_sha256 = ?)
                      AND COALESCE(i.remote_asset_id, '') NOT LIKE 'uploaded:%'
                      AND j.direction = 'upload'
                      AND j.service = ?
                      AND json_extract(j.config_json, '$.account_key') IS ?
                    LIMIT 1
                    """,
                    (sha256, companion_sha256, companion_sha256, service, account_key),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT primary_path FROM items
                    WHERE status = 'completed' AND sha256 = ?
                    LIMIT 1
                    """,
                    (sha256,),
                ).fetchone()
            return str(row["primary_path"]) if row else None

    # ------------------------------------------------------------------
    # Attempts
    # ------------------------------------------------------------------
    def record_attempt(
        self,
        *,
        item_id: int,
        attempt_no: int,
        started_at: str,
        finished_at: str,
        http_status: int | None,
        error_class: str,
        bytes_transferred: int,
        detail: str | None = None,
    ) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO attempts (
                    item_id, attempt_no, started_at, finished_at,
                    http_status, error_class, bytes_transferred, detail
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    attempt_no,
                    started_at,
                    finished_at,
                    http_status,
                    error_class,
                    bytes_transferred,
                    detail,
                ),
            )
            return int(cur.lastrowid)

    def list_attempts(self, item_id: int) -> list[AttemptRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM attempts WHERE item_id = ? ORDER BY attempt_no ASC",
                (item_id,),
            ).fetchall()
            return [AttemptRecord(**dict(r)) for r in rows]

    # ------------------------------------------------------------------
    # Remote Index (Level 3 dedup + Download Browser)
    # ------------------------------------------------------------------
    @staticmethod
    def _catalog_rows(service: str, assets: list[RemoteAsset]):
        now = utc_now_iso()
        return (
            (
                service,
                a.remote_asset_id,
                a.filename,
                int(a.size_bytes),
                a.checksum,
                a.created_at,
                a.media_type,
                a.album,
                1 if a.is_live_photo else 0,
                a.live_video_size_bytes,
                a.live_video_checksum,
                now,
            )
            for a in assets
        )

    def begin_catalog(self) -> None:
        """One refresh at a time. Never hold a SQLite transaction across network I/O."""
        with self.transaction() as conn:
            conn.execute("DROP TABLE IF EXISTS temp.incoming")
            conn.execute("""
                CREATE TEMP TABLE incoming AS SELECT
                    service, remote_asset_id, filename, size_bytes, checksum, created_at,
                    media_type, album, is_live_photo, live_video_size_bytes,
                    live_video_checksum, indexed_at FROM remote_index WHERE 0
            """)
            conn.execute("CREATE UNIQUE INDEX temp.by_asset ON incoming(remote_asset_id)")

    def stage_catalog(self, service: str, assets: list[RemoteAsset]) -> None:
        with self.transaction() as conn:
            conn.executemany(
                "INSERT INTO temp.incoming VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._catalog_rows(service, assets),
            )

    def publish_catalog(self, service: str, account: str) -> None:
        """Reconcile a complete listing atomically, retaining unchanged rows."""
        with self.transaction() as conn:
            conn.execute("""
                DELETE FROM remote_index WHERE service = ? AND NOT EXISTS (
                    SELECT 1 FROM temp.incoming i
                    WHERE i.remote_asset_id = remote_index.remote_asset_id
                )
            """, (service,))
            conn.execute("""
                INSERT OR REPLACE INTO remote_index (
                    service, remote_asset_id, filename, size_bytes, checksum, created_at,
                    media_type, album, is_live_photo, live_video_size_bytes,
                    live_video_checksum, indexed_at
                )
                SELECT i.* FROM temp.incoming i LEFT JOIN remote_index r
                    ON r.service=i.service AND r.remote_asset_id=i.remote_asset_id
                WHERE r.remote_asset_id IS NULL OR
                    (i.filename, i.size_bytes, i.checksum, i.created_at, i.media_type,
                     i.album, i.is_live_photo, i.live_video_size_bytes, i.live_video_checksum)
                    IS NOT
                    (r.filename, r.size_bytes, r.checksum, r.created_at, r.media_type,
                     r.album, r.is_live_photo, r.live_video_size_bytes, r.live_video_checksum)
            """)

            # Only prune learned hashes for this account after a complete listing.
            conn.execute("""
                DELETE FROM resource_hashes AS h
                WHERE h.service=? AND h.account_key=? AND NOT EXISTS (
                    SELECT 1 FROM remote_index r
                    WHERE r.service=h.service AND r.remote_asset_id=h.remote_asset_id
                      AND ((h.variant='file' AND h.fingerprint=r.checksum
                            AND h.size_bytes=r.size_bytes)
                        OR (h.variant='live_photo_video' AND h.fingerprint=r.live_video_checksum
                            AND h.size_bytes=r.live_video_size_bytes))
                )
            """, (service, account))
            conn.execute(
                "INSERT OR REPLACE INTO catalog_state VALUES (?, ?, ?)",
                (service, account, datetime.now(UTC).isoformat()),
            )

    def confirm_catalog(self, service: str, account: str, stamp: str) -> bool:
        """Only certify the exact snapshot for which the server reported no changes."""
        with self.transaction() as conn:
            return conn.execute("""
                INSERT OR REPLACE INTO catalog_checks(service, verified_at)
                SELECT service, ? FROM catalog_state
                WHERE service=? AND account_key=? AND checked_at=?
            """, (datetime.now(UTC).isoformat(), service, account, stamp)).rowcount == 1

    def catalog_stamp(self, service: str, account: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT checked_at FROM catalog_state WHERE service=? AND account_key=?",
                (service, account),
            ).fetchone()
            return row[0] if row else None

    def last_catalog_check(self, service: str, account: str) -> str | None:
        """Read the last complete verification without scanning any catalog rows."""
        with self._lock:
            row = self._conn.execute(
                """SELECT COALESCE(c.verified_at, s.checked_at)
                   FROM catalog_state s LEFT JOIN catalog_checks c ON c.service=s.service
                   WHERE s.service=? AND s.account_key=?""", (service, account)
            ).fetchone()
            return row[0] if row else None

    def has_paused_jobs(self, service: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM jobs WHERE service=? "
                "AND status IN ('paused', 'paused_auth') LIMIT 1",
                (service,),
            ).fetchone() is not None

    def catalog_revision(self, service: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT checked_at FROM catalog_state WHERE service=?", (service,)
            ).fetchone()
            return row[0] if row else ""

    def catalog_count(self, service: str) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM remote_index WHERE service=?", (service,)
            ).fetchone()[0]

    def catalog_page(self, service: str, after: str, limit: int = 256) -> list[RemoteAsset]:
        with self._lock:
            rows = self._conn.execute("""
                SELECT * FROM remote_index WHERE service=? AND remote_asset_id>?
                ORDER BY remote_asset_id LIMIT ?
            """, (service, after, limit)).fetchall()
            return [self._row_to_remote(row) for row in rows]

    def catalog_storage(self, service: str) -> dict[str, Any]:
        """Report cloud metadata and its indexes separately from jobs and local file hashes."""
        with self._lock:
            count, checked, verified = self._conn.execute("""
                SELECT COUNT(*), (SELECT checked_at FROM catalog_state WHERE service=?1),
                       (SELECT verified_at FROM catalog_checks WHERE service=?1)
                FROM remote_index WHERE service=?1
            """, (service,)).fetchone()
            approximate = False
            try:
                size = self._conn.execute("""
                    SELECT COALESCE(SUM(pgsize), 0) FROM dbstat
                    WHERE name IN (SELECT name FROM sqlite_schema WHERE tbl_name IN
                        ('remote_index', 'resource_hashes', 'catalog_state', 'catalog_checks'))
                """).fetchone()[0]
            except sqlite3.OperationalError as exc:
                if "dbstat" not in str(exc):
                    raise
                # Some Windows runtimes omit dbstat. Include UTF-8 bytes repeated in
                # the PK and secondary indexes plus approximate record/key overhead.
                approximate = True
                size = self._conn.execute("""
                    SELECT COALESCE(SUM(96 + 4*length(CAST(service AS BLOB))
                        + 2*length(CAST(remote_asset_id AS BLOB))
                        + 2*length(CAST(filename AS BLOB))
                        + 2*length(CAST(COALESCE(checksum,'') AS BLOB))
                        + length(CAST(COALESCE(created_at,'') || media_type ||
                          COALESCE(album,'') || COALESCE(live_video_checksum,'') ||
                          indexed_at AS BLOB))), 0) FROM remote_index
                """).fetchone()[0]
                size += self._conn.execute("""
                    SELECT COALESCE(SUM(64 + length(CAST(
                        service || account_key || remote_asset_id || variant || fingerprint ||
                        sha256 || service || account_key || remote_asset_id || variant ||
                        service || account_key || sha256 AS BLOB))), 0) FROM resource_hashes
                """).fetchone()[0]
            return {"catalog_bytes": size, "estimated": approximate,
                    "objects": count, "checked_at": checked, "verified_at": verified or checked}

    def discard_catalog(self) -> None:
        with self.transaction() as conn:
            conn.execute("DROP TABLE IF EXISTS temp.incoming")

    def upsert_remote_assets(
        self, service: str, assets: list[RemoteAsset], *, replace: bool = False
    ) -> int:
        rows = self._catalog_rows(service, assets)
        with self.transaction() as conn:
            conn.execute("DELETE FROM catalog_state WHERE service=?", (service,))
            if replace:
                conn.execute("DELETE FROM remote_index WHERE service = ?", (service,))
            conn.executemany(
                """
                INSERT INTO remote_index (
                    service, remote_asset_id, filename, size_bytes, checksum,
                    created_at, media_type, album, is_live_photo, live_video_size_bytes,
                    live_video_checksum, indexed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(service, remote_asset_id) DO UPDATE SET
                    filename = excluded.filename,
                    size_bytes = excluded.size_bytes,
                    checksum = excluded.checksum,
                    created_at = excluded.created_at,
                    media_type = excluded.media_type,
                    album = excluded.album,
                    is_live_photo = excluded.is_live_photo,
                    live_video_size_bytes = excluded.live_video_size_bytes,
                    live_video_checksum = excluded.live_video_checksum,
                    indexed_at = excluded.indexed_at
                """,
                rows,
            )
        return len(assets)

    def clear_remote_index(self, service: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM catalog_state WHERE service=?", (service,))
            conn.execute("DELETE FROM remote_index WHERE service = ?", (service,))

    def remote_hash_coverage(self, service: str, account_key: str | None) -> tuple[int, int]:
        """Count catalog originals and those without a directly comparable or learned hash."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS total, SUM(CASE
                    WHEN (length(r.checksum)=64 AND r.checksum NOT GLOB '*[^0-9A-Fa-f]*')
                      OR h.sha256 IS NOT NULL THEN 0 ELSE 1 END) AS missing
                FROM remote_index r
                LEFT JOIN resource_hashes h
                  ON h.service=r.service AND h.account_key=? AND h.remote_asset_id=r.remote_asset_id
                  AND h.variant='file' AND h.fingerprint=r.checksum AND h.size_bytes=r.size_bytes
                WHERE r.service=?
                """,
                (account_key or "", service),
            ).fetchone()
            return row["total"], row["missing"] or 0

    def remember_resource_hash(self, item: ItemRecord, size: int, digest: str) -> None:
        """Bind locally measured bytes to one version of an original in one account."""
        if not item.remote_fingerprint or not item.remote_asset_id:
            return
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO resource_hashes
                (service, account_key, remote_asset_id, variant, fingerprint, size_bytes, sha256)
                SELECT service, COALESCE(json_extract(config_json, '$.account_key'), ''),
                       ?, ?, ?, ?, ?
                FROM jobs WHERE id = ? AND direction = 'download'
                """,
                (item.remote_asset_id, item.item_kind, item.remote_fingerprint, size,
                 digest, item.job_id),
            )

    def cache_verified_hash(
        self, service: str, account_key: str, asset: RemoteAsset, variant: str, digest: str
    ) -> None:
        if not asset.checksum:
            return
        with self.transaction() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO resource_hashes
                (service, account_key, remote_asset_id, variant, fingerprint, size_bytes, sha256)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (service, account_key, asset.remote_asset_id, variant, asset.checksum,
                  asset.size_bytes, digest))

    def resource_hash(
        self, service: str, account_key: str | None, asset: RemoteAsset, variant: str
    ) -> str | None:
        if not asset.checksum:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT sha256 FROM resource_hashes
                WHERE service = ? AND account_key = ? AND remote_asset_id = ?
                  AND variant = ? AND fingerprint = ? AND size_bytes = ?
                """,
                (service, account_key or "", asset.remote_asset_id, variant,
                 asset.checksum, asset.size_bytes),
            ).fetchone()
            return row["sha256"] if row else None

    def find_remote_match(
        self,
        service: str,
        *,
        filename: str,
        size_bytes: int,
        checksum: str | None = None,
        captured_at: str | None = None,
        account_key: str | None = None,
    ) -> RemoteAsset | None:
        """Safe Level-3 dedup match: exact checksum, or size + filename (+ date if present)."""
        with self._lock:
            if checksum:
                row = self._conn.execute(
                    """
                    SELECT * FROM remote_index
                    WHERE service = ? AND checksum IN (?, ?) AND size_bytes = ?
                    LIMIT 1
                    """,
                    (service, checksum, checksum.upper(), size_bytes),
                ).fetchone()
                if row:
                    return self._row_to_remote(row)
                row = self._conn.execute(
                    """
                    SELECT r.* FROM resource_hashes h
                    JOIN remote_index r ON r.service=h.service
                        AND r.remote_asset_id=h.remote_asset_id
                    WHERE h.service=? AND h.account_key=? AND h.sha256=? AND h.size_bytes=?
                      AND ((h.variant='file' AND h.fingerprint=r.checksum
                            AND h.size_bytes=r.size_bytes)
                        OR (h.variant='live_photo_video' AND h.fingerprint=r.live_video_checksum
                            AND h.size_bytes=r.live_video_size_bytes))
                    LIMIT 1
                    """,
                    (service, account_key or "", checksum, size_bytes),
                ).fetchone()
                return self._row_to_remote(row) if row else None

            rows = self._conn.execute(
                """
                SELECT * FROM remote_index
                WHERE service = ? AND size_bytes = ? AND LOWER(filename) = LOWER(?)
                """,
                (service, size_bytes, filename),
            ).fetchall()
            if not rows:
                return None
            if captured_at:
                target_day = captured_at[:10]
                for r in rows:
                    if r["created_at"] and str(r["created_at"])[:10] == target_day:
                        return self._row_to_remote(r)
                # If remote has a different date, do NOT silently skip
                if all(r["created_at"] for r in rows):
                    return None
            return self._row_to_remote(rows[0])

    def _row_to_remote(self, row: sqlite3.Row) -> RemoteAsset:
        return RemoteAsset(
            remote_asset_id=row["remote_asset_id"],
            filename=row["filename"],
            size_bytes=int(row["size_bytes"]),
            checksum=row["checksum"],
            created_at=row["created_at"],
            media_type=row["media_type"],
            album=row["album"],
            is_live_photo=bool(row["is_live_photo"]),
            live_video_size_bytes=row["live_video_size_bytes"],
            live_video_checksum=row["live_video_checksum"],
        )

    def browse_remote_index(
        self,
        service: str,
        *,
        album: str | None = None,
        year: str | None = None,
        media_type: str | None = None,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[RemoteAsset]]:
        where = ["service = ?"]
        params: list[Any] = [service]
        if album:
            where.append("album = ?")
            params.append(album)
        if year:
            where.append("created_at LIKE ?")
            params.append(f"{year}%")
        if media_type:
            where.append("media_type = ?")
            params.append(media_type)
        if search:
            where.append("instr(lower(filename), lower(?)) > 0")
            params.append(search)
        where_sql = " AND ".join(where)
        with self._lock:
            cnt = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM remote_index WHERE {where_sql}", params
            ).fetchone()["cnt"]
            rows = self._conn.execute(
                f"""
                SELECT * FROM remote_index
                WHERE {where_sql}
                ORDER BY created_at DESC, filename ASC, remote_asset_id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
        return int(cnt), [self._row_to_remote(r) for r in rows]

    def get_remote_facets(self, service: str) -> dict[str, Any]:
        """Return album, year, and media_type counts for the Download Browser sidebar."""
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) AS c FROM remote_index WHERE service = ?", (service,)
            ).fetchone()["c"]
            years = self._conn.execute(
                """
                SELECT SUBSTR(created_at, 1, 4) AS y, COUNT(*) AS c
                FROM remote_index
                WHERE service = ? AND created_at IS NOT NULL AND LENGTH(created_at) >= 4
                GROUP BY y ORDER BY y DESC
                """,
                (service,),
            ).fetchall()
            albums = self._conn.execute(
                """
                SELECT album, COUNT(*) AS c
                FROM remote_index
                WHERE service = ? AND album IS NOT NULL AND album != ''
                GROUP BY album ORDER BY c DESC
                """,
                (service,),
            ).fetchall()
            videos = self._conn.execute(
                "SELECT COUNT(*) AS c FROM remote_index WHERE service = ? AND media_type = 'video'",
                (service,),
            ).fetchone()["c"]
        return {
            "total": int(total),
            "videos": int(videos),
            "years": [{"year": r["y"], "count": int(r["c"])} for r in years],
            "albums": [{"album": r["album"], "count": int(r["c"])} for r in albums],
        }

    # ------------------------------------------------------------------
    # Local SHA-256 cache
    # ------------------------------------------------------------------
    def get_cached_hash(self, normalized_path: str, size_bytes: int, mtime_ns: int) -> str | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT sha256 FROM file_hash_cache
                WHERE normalized_path = ? AND size_bytes = ? AND mtime_ns = ?
                """,
                (normalized_path, size_bytes, mtime_ns),
            ).fetchone()
            return str(row["sha256"]) if row else None

    def put_cached_hash(
        self, normalized_path: str, size_bytes: int, mtime_ns: int, sha256: str
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO file_hash_cache (
                    normalized_path, size_bytes, mtime_ns, sha256, cached_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(normalized_path) DO UPDATE SET
                    size_bytes = excluded.size_bytes,
                    mtime_ns = excluded.mtime_ns,
                    sha256 = excluded.sha256,
                    cached_at = excluded.cached_at
                """,
                (normalized_path, size_bytes, mtime_ns, sha256, utc_now_iso()),
            )

    # ------------------------------------------------------------------
    # Report Export (CSV & JSON)
    # ------------------------------------------------------------------
    def export_job_report(self, job_id: str, fmt: str = "json") -> str:
        job = self.get_job(job_id)
        if job is None:
            raise KeyError(f"Job not found: {job_id}")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM items WHERE job_id = ? ORDER BY id ASC", (job_id,)
            ).fetchall()
        items = [self._row_to_item(r) for r in rows]

        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                [
                    "id",
                    "item_kind",
                    "filename",
                    "primary_path",
                    "companion_path",
                    "total_size_bytes",
                    "status",
                    "skip_reason",
                    "duplicate_of_path",
                    "remote_asset_id",
                    "companion_remote_asset_id",
                    "retry_count",
                    "error_user_message",
                    "error_detail",
                ]
            )
            for it in items:
                writer.writerow(
                    [
                        it.id,
                        it.item_kind,
                        it.filename,
                        it.primary_path,
                        it.companion_path or "",
                        it.total_size_bytes,
                        it.status,
                        it.skip_reason or "",
                        it.duplicate_of_path or "",
                        it.remote_asset_id or "",
                        it.companion_remote_asset_id or "",
                        it.retry_count,
                        it.last_error_user_message or "",
                        it.last_error_message or "",
                    ]
                )
            return buf.getvalue()

        payload = {
            "job": job.model_dump(),
            "items": [it.model_dump() for it in items],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)
