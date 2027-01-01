"""Remote catalog, upload audits and file hash caches."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from lllarge.db.database import Database, utc_now_iso
from lllarge.i18n import tr
from lllarge.models import (
    ItemRecord,
    JobRecord,
    RemoteAsset,
)


class CatalogStore(Database):
    def begin_review(self, job_id: str, mode: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO upload_review(job_id,mode) VALUES (?,?)", (job_id, mode)
            )

    def review_state(self, job_id: str) -> sqlite3.Row:
        with self.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO upload_review(job_id) VALUES (?)", (job_id,))
            return conn.execute("SELECT * FROM upload_review WHERE job_id=?", (job_id,)).fetchone()

    def review_checkpoint(self, job_id: str, started: float, step: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE upload_review SET started=?, step=? WHERE job_id=?", (started, step, job_id)
            )

    def recovery_candidates(self, job_id: str) -> set[int]:
        """Only exhausted network failures with no evidence of a write qualify."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT i.id FROM items i
                JOIN attempts a ON a.id=(SELECT MAX(id) FROM attempts WHERE item_id=i.id)
                WHERE i.job_id=? AND i.status='failed' AND i.retry_count>0
                  AND i.upload_uncertain=0 AND i.pending_asset_id IS NULL
                  AND i.pending_master_id IS NULL AND i.remote_asset_id IS NULL
                  AND i.companion_remote_asset_id IS NULL AND i.sha256 IS NOT NULL
                  AND a.error_class IN ('transient_network','rate_limit')
                  AND NOT EXISTS (
                    SELECT 1 FROM attempts WHERE item_id=i.id
                      AND (bytes_transferred>0 OR http_status=409 OR error_class='none')
                  )
                """,
                (job_id,),
            )
            return {r[0] for r in rows}

    def recover_unsent(self, job_id: str, ids: list[int]) -> bool:
        """Spend the single recovery pass and requeue its items atomically."""
        with self.transaction() as conn:
            if not conn.execute(
                "UPDATE upload_review SET recovered=? "
                "WHERE job_id=? AND mode='auto' AND recovered=0",
                (len(ids), job_id),
            ).rowcount:
                return False
            conn.executemany(
                """UPDATE items SET status='queued', next_retry_at=NULL, last_error_code=NULL,
                   last_error_message=NULL,last_error_user_message=NULL,updated_at=?
                   WHERE job_id=? AND id=? AND status='failed' AND upload_uncertain=0""",
                [(utc_now_iso(), job_id, item_id) for item_id in ids],
            )
            return True

    def prepare_audit(self, job: JobRecord, account: str, *, capture: bool) -> None:
        """Keep only IDs, never a second copy of the catalog. Preserve them across pauses."""
        with self.transaction() as conn:
            if not self.catalog_stamp(job.service, account):
                raise ValueError(tr("msg.catalog_changed"))
            if (
                capture
                and conn.execute(
                    "UPDATE jobs SET baseline_ready=1 WHERE id=? AND baseline_ready IS NULL",
                    (job.id,),
                ).rowcount
            ):
                conn.execute(
                    "INSERT INTO upload_baseline SELECT ?, remote_asset_id FROM remote_index "
                    "WHERE service=?",
                    (job.id, job.service),
                )
            conn.execute("UPDATE jobs SET audit=NULL WHERE id=?", (job.id,))

    def baseline(self, job_id: str) -> set[str] | None:
        with self._lock:
            if not self._conn.execute(
                "SELECT baseline_ready FROM jobs WHERE id=?", (job_id,)
            ).fetchone()[0]:
                return None
            return {
                r[0]
                for r in self._conn.execute(
                    "SELECT remote_id FROM upload_baseline WHERE job_id=?", (job_id,)
                )
            }

    def save_audit(
        self,
        job_id: str,
        counts: dict[str, int],
        results: list[tuple[str, int]],
    ) -> None:
        with self.transaction() as conn:
            conn.executemany("UPDATE items SET audit_status=? WHERE id=?", results)
            conn.execute("UPDATE jobs SET audit=? WHERE id=?", (json.dumps(counts), job_id))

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
                a.duration_seconds,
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
                    live_video_checksum, duration_seconds, indexed_at FROM remote_index WHERE 0
            """)
            conn.execute("CREATE UNIQUE INDEX temp.by_asset ON incoming(remote_asset_id)")

    def stage_catalog(self, service: str, assets: list[RemoteAsset]) -> None:
        with self.transaction() as conn:
            conn.executemany(
                "INSERT INTO temp.incoming VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._catalog_rows(service, assets),
            )

    def publish_catalog(self, service: str, account: str) -> None:
        """Reconcile a complete listing atomically, retaining unchanged rows."""
        with self.transaction() as conn:
            conn.execute(
                """
                DELETE FROM remote_index WHERE service = ? AND NOT EXISTS (
                    SELECT 1 FROM temp.incoming i
                    WHERE i.remote_asset_id = remote_index.remote_asset_id
                )
            """,
                (service,),
            )
            conn.execute("""
                INSERT OR REPLACE INTO remote_index (
                    service, remote_asset_id, filename, size_bytes, checksum, created_at,
                    media_type, album, is_live_photo, live_video_size_bytes,
                    live_video_checksum, duration_seconds, indexed_at
                )
                SELECT i.* FROM temp.incoming i LEFT JOIN remote_index r
                    ON r.service=i.service AND r.remote_asset_id=i.remote_asset_id
                WHERE r.remote_asset_id IS NULL OR
                    (i.filename, i.size_bytes, i.checksum, i.created_at, i.media_type,
                     i.album, i.is_live_photo, i.live_video_size_bytes, i.live_video_checksum,
                     i.duration_seconds)
                    IS NOT
                    (r.filename, r.size_bytes, r.checksum, r.created_at, r.media_type,
                     r.album, r.is_live_photo, r.live_video_size_bytes, r.live_video_checksum,
                     r.duration_seconds)
            """)

            # Only prune learned hashes for this account after a complete listing.
            conn.execute(
                """
                DELETE FROM resource_hashes AS h
                WHERE h.service=? AND h.account_key=? AND NOT EXISTS (
                    SELECT 1 FROM remote_index r
                    WHERE r.service=h.service AND r.remote_asset_id=h.remote_asset_id
                      AND ((h.variant='file' AND h.fingerprint=r.checksum
                            AND h.size_bytes=r.size_bytes)
                        OR (h.variant='live_photo_video' AND h.fingerprint=r.live_video_checksum
                            AND h.size_bytes=r.live_video_size_bytes))
                )
            """,
                (service, account),
            )
            conn.execute(
                "INSERT OR REPLACE INTO catalog_state VALUES (?, ?, ?)",
                (service, account, datetime.now(UTC).isoformat()),
            )

    def confirm_catalog(self, service: str, account: str, stamp: str) -> bool:
        """Only certify the exact snapshot for which the server reported no changes."""
        with self.transaction() as conn:
            return (
                conn.execute(
                    """
                INSERT OR REPLACE INTO catalog_checks(service, verified_at)
                SELECT service, ? FROM catalog_state
                WHERE service=? AND account_key=? AND checked_at=?
            """,
                    (datetime.now(UTC).isoformat(), service, account, stamp),
                ).rowcount
                == 1
            )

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
                   WHERE s.service=? AND s.account_key=?""",
                (service, account),
            ).fetchone()
            return row[0] if row else None

    def has_paused_jobs(self, service: str) -> bool:
        with self._lock:
            return (
                self._conn.execute(
                    "SELECT 1 FROM jobs WHERE service=? "
                    "AND status IN ('paused', 'paused_auth') LIMIT 1",
                    (service,),
                ).fetchone()
                is not None
            )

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
            rows = self._conn.execute(
                """
                SELECT * FROM remote_index WHERE service=? AND remote_asset_id>?
                ORDER BY remote_asset_id LIMIT ?
            """,
                (service, after, limit),
            ).fetchall()
            return [self._row_to_remote(row) for row in rows]

    def catalog_storage(self, service: str) -> dict[str, Any]:
        """Report cloud metadata and its indexes separately from jobs and local file hashes."""
        with self._lock:
            count, checked, verified = self._conn.execute(
                """
                SELECT COUNT(*), (SELECT checked_at FROM catalog_state WHERE service=?1),
                       (SELECT verified_at FROM catalog_checks WHERE service=?1)
                FROM remote_index WHERE service=?1
            """,
                (service,),
            ).fetchone()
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
                        + CASE WHEN duration_seconds IS NULL THEN 1 ELSE 5 END
                        + CASE WHEN EXISTS (
                            SELECT 1 FROM sqlite_schema WHERE name='idx_remote_gallery'
                          ) THEN 12 + length(CAST(service || COALESCE(created_at,'') ||
                            remote_asset_id AS BLOB)) ELSE 0 END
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
            return {
                "catalog_bytes": size,
                "estimated": approximate,
                "objects": count,
                "checked_at": checked,
                "verified_at": verified or checked,
            }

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
                    live_video_checksum, duration_seconds, indexed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    duration_seconds = excluded.duration_seconds,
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
                (
                    item.remote_asset_id,
                    item.item_kind,
                    item.remote_fingerprint,
                    size,
                    digest,
                    item.job_id,
                ),
            )

    def cache_verified_hash(
        self, service: str, account_key: str, asset: RemoteAsset, variant: str, digest: str
    ) -> None:
        if not asset.checksum:
            return
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO resource_hashes
                (service, account_key, remote_asset_id, variant, fingerprint, size_bytes, sha256)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    service,
                    account_key,
                    asset.remote_asset_id,
                    variant,
                    asset.checksum,
                    asset.size_bytes,
                    digest,
                ),
            )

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
                (
                    service,
                    account_key or "",
                    asset.remote_asset_id,
                    variant,
                    asset.checksum,
                    asset.size_bytes,
                ),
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
            duration_seconds=row["duration_seconds"],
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
