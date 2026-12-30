"""Task lifecycle, progress summaries and recovery."""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from lllarge.db.database import Database, utc_now_iso
from lllarge.i18n import tr
from lllarge.models import (
    Direction,
    JobRecord,
    JobStatus,
    ServiceName,
)


class JobStore(Database):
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
                raise ValueError(tr("msg.finish_task"))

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
            if (
                previous
                and row["status"] != "running"
                and previous.id == row["id"]
                and previous.status == row["status"]
                and previous.updated_at == row["updated_at"]
            ):
                return previous
            return self._hydrate_job(row, self._conn)

    def list_jobs(self, limit: int | None = None) -> list[JobRecord]:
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
                (-1 if limit is None else limit,),
            ).fetchall()
            return [self._hydrate_job(r, self._conn) for r in rows]

    def awaiting_auth(self, service: ServiceName, account_key: str | None) -> list[str]:
        """Authentication recovery is independent of the visible task history."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT id FROM jobs
                   WHERE status = 'paused_auth' AND closed_at IS NULL AND service = ?
                     AND json_extract(config_json, '$.account_key') IS ?
                   ORDER BY created_at DESC, rowid DESC""",
                (service, account_key),
            )
            return [row["id"] for row in rows]
