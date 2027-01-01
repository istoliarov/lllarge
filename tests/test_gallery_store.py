"""Offline catalog snapshots, date jumps and bidirectional gallery navigation."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lllarge.db import gallery
from lllarge.db.store import SCHEMA_SQL, StateStore
from lllarge.models import RemoteAsset


def _asset(key: str, date: str | None = None) -> RemoteAsset:
    return RemoteAsset(
        remote_asset_id=key,
        filename=f"{key}.jpg",
        size_bytes=100,
        created_at=date,
    )


def _publish(store: StateStore, assets: list[RemoteAsset], account: str = "one") -> str:
    store.begin_catalog()
    store.stage_catalog("mock", assets)
    store.publish_catalog("mock", account)
    store.discard_catalog()
    return store.catalog_revision("mock")


def test_gallery_restore_position_or_fall_back_to_previous_month(store):
    rows = [
        _asset("new", "2027-01-01"),
        _asset("b", "2026-12-31"),
        _asset("a", "2026-12-31"),
        _asset("undated"),
    ]
    _publish(store, rows)
    for pos, item in enumerate(rows):
        page = store.gallery_page("mock", "one", month="2026-12", keep_id=item.remote_asset_id)
        assert page["items"] == rows[pos:]
        assert page["has_before"] == (pos > 0)
    page = store.gallery_page("mock", "one", month="2026-12", keep_id="removed")
    assert page["items"] == rows[1:]


@pytest.mark.parametrize("limit", [1, 2, 4, 8, 96])
def test_gallery_keysets_in_both_directions(store, limit):
    ordered = [
        _asset("a", "2027-01-01T00:00:00Z"),
        _asset("z", "2026-12-31T23:59:59Z"),
        _asset("y", "2026-12-31T23:59:59Z"),
        _asset("b", "2026-12-31T23:59:59Z"),
        _asset("h", "2026-03-01"),
        _asset("x"),
        _asset("c"),
        _asset("1"),
    ]
    rev = _publish(store, ordered[::-1])
    first = store.gallery_page("mock", "one", limit=limit)
    assert first["items"] == ordered[:limit]
    assert first["has_before"] is False
    assert first["has_after"] == (limit < len(ordered))
    for i, item in enumerate(ordered):
        older = store.gallery_page(
            "mock", "one", revision=rev, after=item.remote_asset_id, limit=limit
        )
        newer = store.gallery_page(
            "mock", "one", revision=rev, before=item.remote_asset_id, limit=limit
        )
        assert older["items"] == ordered[i + 1 : i + 1 + limit]
        assert older["has_before"] is True
        assert older["has_after"] == (i + 1 + limit < len(ordered))
        assert newer["items"] == ordered[max(0, i - limit) : i]
        assert newer["has_before"] == (i > limit)
        assert newer["has_after"] is True


def test_gallery_month_jump_and_older_fallback(store):
    rows = [
        _asset("a", "2027-01-01"),
        _asset("b", "2026-12-31"),
        _asset("c", "2026-12-15"),
        _asset("d", "2026-03-02"),
    ]
    rev = _publish(store, rows)
    months = ["2027-01", "2026-12", "2026-03"]
    assert store.gallery_months("mock", "one", rev) == months
    december = store.gallery_page("mock", "one", month="2026-12", limit=2)
    assert december["items"] == rows[1:3]
    assert december["has_before"] and december["has_after"]
    assert store.gallery_page("mock", "one", month="2026-05")["items"] == rows[3:]
    assert store.gallery_page("mock", "one", month="2028-05")["items"] == rows
    for month in ("2024-01", "undated"):
        oldest = store.gallery_page("mock", "one", month=month, limit=2)
        assert oldest["items"] == rows[-2:]
        assert oldest["has_before"] and not oldest["has_after"]

    rows.append(_asset("e"))
    rev = _publish(store, rows)
    assert store.gallery_months("mock", "one", rev) == [*months, "undated"]
    assert store.gallery_page("mock", "one", month="undated")["items"] == rows[-1:]
    rev = _publish(store, rows[-1:])
    assert store.gallery_months("mock", "one", rev) == ["undated"]
    assert store.gallery_page("mock", "one", month="2026-12")["items"] == rows[-1:]


def test_account_revision_and_check_are_bound_to_published_data(store):
    assert store.gallery_page("mock", "one") is None
    empty = _publish(store, [])
    assert store.gallery_months("mock", "one", empty) == []
    assert store.gallery_page("mock", "one")["items"] == []
    asset = _asset("asset", "2026-07-18")
    rev = _publish(store, [asset])
    store.begin_catalog()
    store.stage_catalog("mock", [_asset("pending")])
    assert store.confirm_catalog("mock", "one", rev)
    page = store.gallery_page("mock", "one")
    assert page["items"] == [asset] and page["revision"] == rev
    assert page["verified_at"] == store.last_catalog_check("mock", "one")
    assert store.gallery_asset("mock", "one", rev, "asset") == asset
    assert store.gallery_asset("mock", "one", rev, "pending") is None
    assert store.gallery_page("mock", "one", after="pending") is None
    for account, wrong_rev in (("two", rev), ("one", "stale")):
        assert store.gallery_page("mock", account, revision=wrong_rev) is None
        assert store.gallery_asset("mock", account, wrong_rev, "asset") is None
        assert store.gallery_months("mock", account, wrong_rev) is None
    store.discard_catalog()
    assert store.gallery_page("mock", "one")["items"] == [asset]
    store.clear_remote_index("mock")
    assert store.gallery_page("mock", "one") is None


def test_refresh_during_seek_keeps_a_single_read_snapshot(store, monkeypatch):
    original = _asset("same-id", "2026-01-01")
    rev = _publish(store, [original])
    seek = gallery._seek

    def replace_account(*args, **kwargs):
        _publish(store, [_asset("same-id", "2027-01-01")], "other")
        return seek(*args, **kwargs)

    monkeypatch.setattr(gallery, "_seek", replace_account)
    assert store.gallery_page("mock", "one", revision=rev)["items"] == [original]
    assert store.gallery_page("mock", "one") is None
    assert store.gallery_asset("mock", "one", rev, "same-id") is None


def test_upgrade_and_duration_changes(tmp_path: Path):
    path = tmp_path / "old.sqlite"
    with closing(sqlite3.connect(path)) as old, old:
        old.executescript(SCHEMA_SQL)
        old.executescript("""
            INSERT INTO remote_index
              (service, remote_asset_id, filename, size_bytes, media_type, indexed_at)
              VALUES ('mock', 'movie', 'clip.mov', 100, 'video', '2026-01-01');
            INSERT INTO catalog_state VALUES ('mock', 'one', 'old');
        """)
    with closing(StateStore(path)) as store:
        movie = store.gallery_asset("mock", "one", "old", "movie")
        assert movie.duration_seconds is None
        movie.duration_seconds = 766
        rev = _publish(store, [movie])
        assert store.gallery_asset("mock", "one", rev, "movie") == movie
    with closing(StateStore(path)) as store:
        assert store.gallery_page("mock", "one")["items"] == [movie]
        movie.duration_seconds = 60
        store.upsert_remote_assets("mock", [movie])
        assert store.gallery_page("mock", "one") is None
        assert store.browse_remote_index("mock")[1] == [movie]


def test_gallery_rejects_ambiguous_or_unbounded_windows(store):
    for params in (
        {"after": "a", "before": "b"},
        {"limit": 0},
        {"limit": 97},
        {"month": "2026-13"},
        {"month": "undated", "after": "a"},
    ):
        with pytest.raises(ValueError):
            store.gallery_page("mock", "one", **params)


def test_index_storage_counted_without_dbstat(store, monkeypatch):
    _publish(store, [_asset("a", "2026-07-18"), _asset("b")])
    db = store._conn

    class WithoutDbstat:
        def execute(self, sql, *args):
            if "FROM dbstat" in sql:
                raise sqlite3.OperationalError("no such table: dbstat")
            return db.execute(sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_conn", WithoutDbstat())
        before = store.catalog_storage("mock")
        store.gallery_page("mock", "one")
        after = store.catalog_storage("mock")
    assert before["estimated"] and after["estimated"]
    assert before["catalog_bytes"] < after["catalog_bytes"]
