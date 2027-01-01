"""Paged Smart Switch review and per-account local gallery links."""

from __future__ import annotations

import json
from pathlib import Path

from lllarge.db.database import Database


class SmartStore(Database):
    def smart_options(self, job_id: str) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT options FROM smart_plans WHERE job_id=?", (job_id,)
            ).fetchone()
        if not row:
            raise KeyError(job_id)
        return json.loads(row[0])

    def smart_sources(self, job_id: str) -> list[Path]:
        with self._lock:
            row = self._conn.execute(
                "SELECT sources FROM smart_plans WHERE job_id=?", (job_id,)
            ).fetchone()
        if not row:
            raise ValueError("Missing Smart Switch plan")
        return [Path(p) for p in json.loads(row[0])]

    def motion_items(self, job_id: str, file_id: int | None):
        after = 0
        while True:
            with self._lock:
                rows = self._conn.execute(
                    """SELECT id,primary_path,sha256,smart_json FROM items
                       WHERE job_id=? AND id>? AND (? IS NULL OR id=?)
                       AND item_kind IN ('file','motion_still')
                       AND json_extract(smart_json,'$.motion')=1 ORDER BY id LIMIT 100""",
                    (job_id, after, file_id, file_id),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                after = row["id"]
                info = json.loads(row["smart_json"])
                yield Path(row["primary_path"]), info, info.get("source_sha256", row["sha256"])

    def smart_page(self, job_id: str, category: str, search: str, offset: int, limit: int) -> dict:
        conditions = {
            "all": "1",
            "videos": "json_extract(smart_json,'$.video')=1",
            "photos": "json_extract(smart_json,'$.video')=0",
            "undated": "(captured_at IS NULL OR json_extract(smart_json,'$.date_source') "
            "IN ('modified','mtime','unknown'))",
            "origins": "json_extract(smart_json,'$.origin')=1",
            "favorites": "json_extract(smart_json,'$.favorite')=1",
            "dates": "(captured_at IS NULL OR json_extract(smart_json,'$.date_source') "
            "IN ('modified','mtime','unknown') OR smart_json LIKE '%date_conflict%')",
            "clips": "item_kind='motion_clip'",
            "motion": "json_extract(smart_json,'$.motion')=1",
            "conflicts": "(smart_json LIKE '%conflict%' OR smart_json LIKE '%ambiguous%')",
            "issues": "(status='failed' OR json_array_length(smart_json,'$.warnings')>0 "
            "OR json_extract(smart_json,'$.date_status') IN ('different','unknown') "
            "OR json_extract(smart_json,'$.album_status') IN ('failed','uncertain') "
            "OR json_extract(smart_json,'$.favorite_status') IN ('failed','uncertain'))",
        }
        where = " FROM items WHERE job_id=? AND smart_json IS NOT NULL AND " + conditions[category]
        if category not in ("all", "clips", "issues"):
            where += " AND item_kind NOT IN ('motion_clip','motion_movie')"
        params: list = [job_id]
        if search:
            where += " AND (primary_path LIKE ? OR filename LIKE ?)"
            params.extend([f"%{search}%"] * 2)
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*)" + where, params).fetchone()[0]
            rows = self._conn.execute(
                "SELECT id,primary_path,filename,status,remote_asset_id,total_size_bytes,"
                "smart_json,item_kind,skip_reason" + where + " ORDER BY id LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        result = []
        for r in rows:
            data = json.loads(r["smart_json"])
            result.append(
                {
                    **data,
                    "id": r["id"],
                    "filename": r["filename"],
                    "path": r["primary_path"],
                    "size_bytes": r["total_size_bytes"],
                    "status": r["status"],
                    "skip_reason": r["skip_reason"],
                    "item_kind": r["item_kind"],
                    "remote_id": data.get("remote_id") or r["remote_asset_id"],
                }
            )
        return {"items": result, "total": total}

    def smart_collections(
        self, account: str, category: str, search: str, offset: int, limit: int
    ) -> dict:
        filters = {
            "all": "1",
            "origins": "origin=1",
            "favorites": "favorite=1",
            "issues": "(date_status IN ('different','unknown') "
            "OR album_status IN ('failed','uncertain') "
            "OR favorite_status IN ('failed','uncertain'))",
        }
        where = (
            " FROM smart_collections WHERE account=? AND "
            + filters[category]
            + " AND (folder LIKE ? OR filename LIKE ?)"
        )
        params = (account, f"%{search}%", f"%{search}%")
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*)" + where, params).fetchone()[0]
            rows = self._conn.execute(
                "SELECT remote_id,backup_id,folder,filename,favorite,origin,date_status,"
                "album_status,favorite_status,linked_remote_id"
                + where
                + " ORDER BY folder,filename,remote_id LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return {"items": [dict(r) for r in rows], "total": total}

    def smart_snapshot(self, job_id: str):
        with self._lock:
            return self._conn.execute(
                """SELECT id,primary_path,filename,sha256,total_size_bytes,remote_asset_id,
                          status,skip_reason,smart_json,item_kind
                   FROM items WHERE job_id=? AND smart_json IS NOT NULL ORDER BY id""",
                (job_id,),
            ).fetchall()

    def save_smart_results(self, job_id: str, updates: list, links: list, totals: dict):
        with self.transaction() as conn:
            conn.executemany(
                "UPDATE items SET smart_json=? WHERE id=? AND job_id=?",
                ((info, i, job_id) for i, info in updates),
            )
            conn.executemany(
                """INSERT INTO smart_collections(
                      account,remote_id,backup_id,folder,filename,origin,favorite,date_status,
                      album_status,favorite_status,linked_remote_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(account,remote_id,backup_id,folder,origin) DO UPDATE SET
                      favorite=COALESCE(MAX(smart_collections.favorite,excluded.favorite),
                                        smart_collections.favorite,excluded.favorite),
                      filename=excluded.filename,date_status=excluded.date_status,
                      album_status=excluded.album_status,favorite_status=excluded.favorite_status,
                      linked_remote_id=coalesce(excluded.linked_remote_id,
                                                smart_collections.linked_remote_id)""",
                links,
            )
            conn.execute(
                """UPDATE jobs SET config_json=json_set(config_json,
                    '$.smart_switch.results',json(?)) WHERE id=?""",
                (json.dumps(totals), job_id),
            )

    def smart_operation(self, account: str, key: str):
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM smart_operations WHERE account=? AND op_key=?",
                (account, key),
            ).fetchone()

    def record_smart_operation(self, account: str, key: str, status: str, rid: str | None = None):
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO smart_operations(account,op_key,status,remote_id,attempts)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(account,op_key) DO UPDATE SET status=excluded.status,
                   remote_id=coalesce(excluded.remote_id,smart_operations.remote_id),
                   attempts=smart_operations.attempts+excluded.attempts""",
                (account, key, status, rid, int(status == "sending")),
            )
