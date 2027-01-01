"""Offline gallery query experiment. The candidate index exists only in the test DB."""

import os
import sqlite3
import statistics
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import batched

import pytest

from lllarge.db.store import StateStore
from lllarge.models import RemoteAsset

SERVICE = "icloud_photos"
COUNT = 100_000
PAGE = 96
DEEP = 90_001  # Split a group with identical capture times.
ORDER = "ORDER BY created_at DESC, remote_asset_id DESC"
FIELDS = "remote_asset_id, created_at, filename, media_type, size_bytes, live_video_size_bytes"


def _assets():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(COUNT):
        date = (start - timedelta(hours=i // 4)).isoformat() if i < COUNT - 1000 else None
        yield RemoteAsset(
            remote_asset_id=f"{COUNT - i:08x}-0000-4000-8000-{i:012x}",
            filename=f"IMG_{i:05}.JPG",
            size_bytes=1_000_000 + i,
            created_at=date,
        )


def _median_ms(read: Callable, *args: object) -> float:
    read(*args)
    samples = []
    for _ in range(11):
        start = time.perf_counter_ns()
        read(*args)
        samples.append((time.perf_counter_ns() - start) / 1_000_000)
    return statistics.median(samples)


@pytest.mark.skipif(os.getenv("LLLARGE_BENCHMARK") != "1", reason="Opt-in offline benchmark")
def test_gallery_queries(store: StateStore) -> None:
    store.begin_catalog()
    for batch in batched(_assets(), 256):
        store.stage_catalog(SERVICE, list(batch))
    store.publish_catalog(SERVICE, "synthetic")
    store.discard_catalog()

    def browser(offset):
        store.catalog_revision(SERVICE)
        _, items = store.browse_remote_index(SERVICE, limit=PAGE, offset=offset)
        store.get_remote_facets(SERVICE)
        return items

    print(f"\nSQLite {sqlite3.sqlite_version}, rows={COUNT}, page={PAGE}, median ms")
    for offset in (0, DEEP):
        assert browser(offset)[0].filename == f"IMG_{offset:05}.JPG"
        print("browser", offset, _median_ms(browser, offset))

    with store.transaction() as db:

        def pages():
            return db.execute("PRAGMA page_count").fetchone()[0]

        before = pages()
        start = time.perf_counter()
        db.execute(
            "CREATE INDEX gallery_trial ON remote_index(service, created_at DESC,"
            " remote_asset_id DESC)"
        )
        print("index creation ms", (time.perf_counter() - start) * 1000)
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        print("extra database bytes", (pages() - before) * page_size)
        base = f"SELECT {FIELDS} FROM remote_index WHERE service=?"
        first = f"{base} {ORDER} LIMIT ? OFFSET ?"
        dated = f"{base} AND (created_at, remote_asset_id) < (?, ?) {ORDER} LIMIT ?"
        undated = f"{base} AND created_at IS NULL AND remote_asset_id < ? {ORDER} LIMIT ?"

        def by_offset(offset):
            return db.execute(first, (SERVICE, PAGE + 1, offset)).fetchall()

        def by_cursor(prev):
            key = prev["remote_asset_id"]
            if prev["created_at"] is None:
                return db.execute(undated, (SERVICE, key, PAGE + 1)).fetchall()
            rows = db.execute(dated, (SERVICE, prev["created_at"], key, PAGE + 1)).fetchall()
            # Row comparisons against NULL do not match. Fill the last dated page explicitly.
            if len(rows) <= PAGE:
                rows.extend(
                    db.execute(
                        f"{base} AND created_at IS NULL {ORDER} LIMIT ?",
                        (SERVICE, PAGE + 1 - len(rows)),
                    )
                )
            return rows

        for offset in (0, DEEP, COUNT - 1050, COUNT - 500):
            expected = by_offset(offset)
            assert expected[0]["filename"] == f"IMG_{offset:05}.JPG"
            print("indexed offset", offset, _median_ms(by_offset, offset))
            if not offset:
                continue
            # Only sequential navigation has this cursor. Exclude its setup from the timing.
            prev = by_offset(offset - 1)[0]
            assert by_cursor(prev) == expected
            print("cursor", offset, _median_ms(by_cursor, prev))
