"""Short, account-bound reads of the published photo catalog."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from typing import Any

from lllarge.db.catalog import CatalogStore
from lllarge.models import RemoteAsset

_MONTH = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")


def _seek(
    db: sqlite3.Connection,
    service: str,
    anchor: sqlite3.Row | None,
    count: int,
    *,
    reverse: bool,
) -> list[sqlite3.Row]:
    """Walk the index from an exclusive anchor. NULL dates form a separate range."""
    rows: list[sqlite3.Row] = []
    order, op = ("ASC", ">") if reverse else ("DESC", "<")

    def append(predicate: str = "", *args: str) -> None:
        rows.extend(
            db.execute(
                f"SELECT * FROM remote_index WHERE service=? {predicate} "
                f"ORDER BY created_at {order}, remote_asset_id {order} LIMIT ?",
                (service, *args, count - len(rows)),
            )
        )

    if anchor is None:
        append()
    elif anchor["created_at"] is None:
        append(f"AND created_at IS NULL AND remote_asset_id {op} ?", anchor["remote_asset_id"])
        if reverse and len(rows) < count:
            append("AND created_at IS NOT NULL")
    else:
        append(
            f"AND (created_at, remote_asset_id) {op} (?, ?)",
            anchor["created_at"],
            anchor["remote_asset_id"],
        )
        if not reverse and len(rows) < count:
            append("AND created_at IS NULL")
    return rows


class GalleryStore(CatalogStore):
    _gallery_index_ready = False

    @contextmanager
    def _gallery_reader(self) -> Iterator[sqlite3.Connection]:
        # Build once on the first gallery worker, never on application startup.
        if not self._gallery_index_ready:
            with self._lock:
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_remote_gallery "
                    "ON remote_index(service, created_at DESC, remote_asset_id DESC)"
                )
                self._gallery_index_ready = True
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as reader:
            reader.row_factory = sqlite3.Row
            reader.execute("BEGIN")
            yield reader

    def gallery_page(
        self,
        service: str,
        account: str,
        *,
        revision: str = "",
        month: str = "",
        keep_id: str = "",
        after: str = "",
        before: str = "",
        limit: int = 96,
    ) -> dict[str, Any] | None:
        """Show newest first. A month positions the view without filtering adjacent days."""
        if not 1 <= limit <= 96 or sum(map(bool, (month or keep_id, after, before))) > 1:
            raise ValueError("Invalid gallery window")
        if month and month != "undated" and not _MONTH.fullmatch(month):
            raise ValueError("Invalid gallery month")

        with self._gallery_reader() as db:
            state = db.execute(
                """SELECT s.checked_at, COALESCE(c.verified_at, s.checked_at)
                   FROM catalog_state s LEFT JOIN catalog_checks c ON c.service=s.service
                   WHERE s.service=? AND s.account_key=?""",
                (service, account),
            ).fetchone()
            if not state or (revision and state[0] != revision):
                return None

            anchor = None
            if after or before or keep_id:
                anchor = db.execute(
                    "SELECT created_at, remote_asset_id FROM remote_index "
                    "WHERE service=? AND remote_asset_id=?",
                    (service, after or before or keep_id),
                ).fetchone()
                if anchor is None and not keep_id:
                    return None
            if keep_id and anchor is not None:
                # The usual cursors are exclusive. Include the visible item after
                # a refresh by starting just below its immediate predecessor.
                newer = _seek(db, service, anchor, 1, reverse=True)
                anchor = newer[0] if newer else None
            elif month:
                # Find the oldest item newer than the target month. Month 13 is
                # an exclusive text bound after all dates in December of that year.
                upper = "" if month == "undated" else f"{month[:5]}{int(month[5:]) + 1:02}"
                anchor = db.execute(
                    "SELECT created_at, remote_asset_id FROM remote_index "
                    "WHERE service=? AND created_at>=? "
                    "ORDER BY created_at, remote_asset_id LIMIT 1",
                    (service, upper),
                ).fetchone()

            reverse = bool(before)
            rows = _seek(db, service, anchor, limit + 1, reverse=reverse)
            if month and not rows and anchor is not None:
                # The entire catalog is newer than the requested month.
                reverse = True
                anchor = None
                rows = _seek(db, service, anchor, limit + 1, reverse=True)

        more = len(rows) > limit
        rows = rows[:limit]
        if reverse:
            rows.reverse()
        return {
            "revision": state[0],
            "verified_at": state[1],
            "items": [self._row_to_remote(row) for row in rows],
            "has_before": more if reverse else anchor is not None,
            "has_after": anchor is not None if reverse else more,
        }

    def gallery_asset(
        self, service: str, account: str, revision: str, asset_id: str
    ) -> RemoteAsset | None:
        # Each thumbnail needs one indexed lookup. A single statement pins the
        # same snapshot for account, revision and asset without opening a reader.
        with self._lock:
            row = self._conn.execute(
                """SELECT r.* FROM remote_index r JOIN catalog_state s ON s.service=r.service
                   WHERE r.service=? AND r.remote_asset_id=? AND s.account_key=?
                     AND s.checked_at=?""",
                (service, asset_id, account, revision),
            ).fetchone()
        return self._row_to_remote(row) if row else None

    def gallery_months(self, service: str, account: str, revision: str) -> list[str] | None:
        """Jump between populated months in the date index instead of grouping all assets."""
        with self._gallery_reader() as db:
            if not db.execute(
                "SELECT 1 FROM catalog_state WHERE service=? AND account_key=? AND checked_at=?",
                (service, account, revision),
            ).fetchone():
                return None
            months = []
            latest = db.execute(
                "SELECT MAX(created_at) FROM remote_index WHERE service=?", (service,)
            ).fetchone()[0]
            while latest:
                month = latest[:7]
                if _MONTH.fullmatch(month):
                    months.append(month)
                latest = db.execute(
                    "SELECT MAX(created_at) FROM remote_index WHERE service=? AND created_at<?",
                    (service, month),
                ).fetchone()[0]
            if db.execute(
                "SELECT 1 FROM remote_index WHERE service=? AND created_at IS NULL LIMIT 1",
                (service,),
            ).fetchone():
                months.append("undated")
            return months
