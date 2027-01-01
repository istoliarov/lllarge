"""Queue items, upload checkpoints and transfer attempts."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

from lllarge.db.database import Database, utc_now_iso
from lllarge.i18n import tr
from lllarge.models import (
    AttemptRecord,
    ItemRecord,
    ItemStatus,
    PaginatedItems,
    ServiceName,
)


class ItemStore(Database):
    def add_items_bulk(
        self,
        items: list[dict[str, Any]],
        *,
        exclusions: list[tuple[str, str, str, int | None]] | None = None,
    ) -> int:
        if not items and not exclusions:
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
            if exclusions:
                conn.executemany(
                    "INSERT INTO scan_exclusions(job_id,reason,path,size_bytes) VALUES (?,?,?,?)",
                    exclusions,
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
                """,
                changes,
            )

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
            "ConfirmationTimeout": "timeout",
            "UploadConflict": "conflict",
            "ServiceUnavailableError": "unavailable",
            "UploadUnconfirmed": "unconfirmed",
            "TransientNetworkError": "network",
            "RateLimitError": "rate_limit",
            "RegistrationCheck": "unavailable",
        }
        return {
            row["id"]: (row["phase"], reasons.get(row["last_error_code"], "unknown"))
            for row in rows
            if row["phase"]
        }

    def pending_upload_summary(
        self,
        service: ServiceName,
        previous: frozenset[int],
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
            "pending_uploads": totals,
            "pending_previous": carried,
            "pending_since_start": new,
            "verification_reasons": reasons,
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
                   ORDER BY next_retry_at, id LIMIT 1""",
                (job_id, now),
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
            return (
                self._conn.execute(
                    "SELECT 1 FROM download_parts WHERE item_id = ? AND file_id = ?",
                    (item_id, file_id),
                ).fetchone()
                is not None
            )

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
            sets.extend(
                ["upload_uncertain = 0", "pending_master_id = NULL", "pending_asset_id = NULL"]
            )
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
                    raise ValueError(tr("msg.confirm_single"))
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

    def list_exclusions(
        self, job_id: str, reason: str, search: str, limit: int, offset: int
    ) -> dict:
        with self._lock:
            query = "FROM scan_exclusions WHERE job_id=? AND reason=? AND path LIKE ?"
            params = (job_id, reason, f"%{search}%")
            count = self._conn.execute("SELECT COUNT(*) " + query, params).fetchone()[0]
            rows = self._conn.execute(
                "SELECT path,size_bytes " + query + " ORDER BY path LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )
            return {
                "total": count,
                "offset": offset,
                "limit": limit,
                "items": [dict(row) for row in rows],
            }

    def list_items(
        self,
        job_id: str,
        *,
        tab: str | None = None,
        reason: str | None = None,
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
        elif tab == "queue" and reason == "review":
            where.append("status='completed' AND audit_status IN ('missing','different','unknown')")
        elif tab == "queue":
            where.append("status IN ('queued','in_progress','verifying','retry_wait','completed')")
        elif tab == "skips":
            where.append("status = 'skipped'")
            if reason:
                where.append("COALESCE(skip_reason, 'other') = ?")
                params.append(reason)
        elif tab == "pending":
            where.append("status NOT IN ('completed','skipped','failed')")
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
        self,
        sha256: str,
        *,
        service: str | None = None,
        companion_sha256: str | None = None,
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
