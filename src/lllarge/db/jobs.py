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
    FileTotals,
    JobRecord,
    JobStatus,
    ServiceName,
    UploadBreakdown,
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
        # Aggregate once per state, never materialize the queue to refresh a card.
        groups = conn.execute(
            """
            SELECT status, skip_reason, (item_kind='motion_clip') AS derived,
                   (status='failed' AND (upload_uncertain=1 OR
                       COALESCE(last_error_code='UploadUnconfirmed',0))) AS uncertain,
                   COUNT(*) AS items, SUM(1 + (companion_path IS NOT NULL)) AS files,
                   SUM(total_size_bytes) AS size,
                   SUM(CASE item_kind WHEN 'motion_movie' THEN 0 WHEN 'motion_still'
                       THEN COALESCE(json_extract(smart_json,'$.source_size'),total_size_bytes)
                       ELSE total_size_bytes END) AS source_size,
                   SUM(CASE WHEN item_kind='motion_movie' THEN 0
                       ELSE 1 + (companion_path IS NOT NULL) END) AS source_files,
                   SUM(CASE WHEN pending_asset_id IS NULL OR
                         (item_kind='live_photo_pair' AND remote_asset_id IS NULL)
                       THEN total_size_bytes ELSE 0 END) AS remaining
            FROM items WHERE job_id=? GROUP BY status, skip_reason, uncertain, derived
        """,
            (row["id"],),
        )
        summary = None
        if row["direction"] == "upload":
            summary = UploadBreakdown(
                scan_recorded=bool(json.loads(row["config_json"]).get("scan_recorded"))
            )
        counts: dict[str, int] = {}
        total_bytes = skipped_bytes = completed_bytes = queued_bytes = 0
        for group in groups:
            status, size = group["status"], group["size"]
            counts[status] = counts.get(status, 0) + group["items"]
            total_bytes += size
            if status == "completed":
                completed_bytes += size
            elif status == "skipped":
                skipped_bytes += size
            elif status in ("queued", "in_progress", "verifying", "retry_wait"):
                # Pending registrations need confirmation, not another transfer.
                queued_bytes += group["remaining"]
            if summary is None:
                continue
            amount = FileTotals(files=group["files"], bytes=size)
            source = FileTotals(files=group["source_files"], bytes=group["source_size"])
            if group["derived"]:
                if status != "skipped":
                    summary.derived.add(amount)
                continue
            if status == "skipped":
                if source.files:
                    summary.exclude(group["skip_reason"] or "other", source)
                continue
            summary.source.add(source)
            summary.planned.add(amount)
            if status == "completed":
                summary.completed.add(amount)
            elif status == "failed":
                target = summary.unconfirmed if group["uncertain"] else summary.failed
                target.add(amount)
            else:
                summary.pending.add(amount)
        if summary and summary.scan_recorded:
            for reason, files, size, unknown in conn.execute(
                """
                SELECT reason, COUNT(*), COALESCE(SUM(size_bytes),0), COUNT(*)-COUNT(size_bytes)
                FROM scan_exclusions WHERE job_id=? GROUP BY reason
            """,
                (row["id"],),
            ):
                summary.exclude(reason, FileTotals(files=files, bytes=size, unknown_sizes=unknown))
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
            total_items=sum(counts.values()),
            queued_items=sum(
                counts.get(s, 0) for s in ("queued", "in_progress", "verifying", "retry_wait")
            ),
            completed_items=counts.get("completed", 0),
            skipped_items=counts.get("skipped", 0),
            failed_items=counts.get("failed", 0),
            total_bytes=total_bytes,
            transfer_bytes=total_bytes - skipped_bytes,
            transferred_bytes=completed_bytes,
            queued_bytes=queued_bytes,
            breakdown=summary,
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
                conn.execute("DELETE FROM scan_exclusions WHERE job_id=?", (job_id,))
                conn.execute("DELETE FROM smart_plans WHERE job_id=?", (job_id,))
                conn.execute(
                    "UPDATE items SET smart_json=NULL WHERE job_id=? AND smart_json IS NOT NULL",
                    (job_id,),
                )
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
