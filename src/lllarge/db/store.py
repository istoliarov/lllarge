"""Public SQLite store. All repositories share one writer and transaction lock."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing

from lllarge.db.database import SCHEMA_SQL, utc_now_iso
from lllarge.db.gallery import GalleryStore
from lllarge.db.items import ItemStore
from lllarge.db.jobs import JobStore
from lllarge.db.reports import report_chunks
from lllarge.db.smart import SmartStore

__all__ = ["SCHEMA_SQL", "StateStore", "utc_now_iso"]


class StateStore(JobStore, ItemStore, GalleryStore, SmartStore):
    def iter_job_report(self, job_id: str, fmt: str = "json") -> Iterator[str]:
        # A streaming response may advance a single iterator on different worker threads.
        # Its read-only transaction pins both the counters and the rows to the same snapshot.
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, check_same_thread=False)) as reader:
            reader.row_factory = sqlite3.Row
            reader.execute("BEGIN")
            row = reader.execute(
                "SELECT * FROM jobs WHERE id = ? AND closed_at IS NULL", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            job = self._hydrate_job(row, reader)
            rows = reader.execute("SELECT * FROM items WHERE job_id = ? ORDER BY id", (job_id,))
            exclusions = reader.execute(
                "SELECT path,reason,size_bytes FROM scan_exclusions "
                "WHERE job_id=? ORDER BY reason,path",
                (job_id,),
            )
            yield from report_chunks(job, (self._row_to_item(r) for r in rows), fmt, exclusions)

    def export_job_report(self, job_id: str, fmt: str = "json") -> str:
        """Convenience for callers that explicitly need the whole document in memory."""
        return "".join(self.iter_job_report(job_id, fmt))
