"""Cloud metadata only. Every database, source and simulated library is isolated."""

import asyncio
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import AppPaths, UserSettings, load_settings, save_settings
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.errors import (
    AuthExpiredError,
    RateLimitError,
    ServiceUnavailableError,
    TransientNetworkError,
)
from lllarge.models import RemoteAsset
from lllarge.scanner.catalog import UploadCatalog
from lllarge.web import catalog
from lllarge.web.app import create_app

HEADERS = {"X-LLLarge-Token": "synthetic"}


class Library(MockFaultInjectionBackend):
    version = "initial"
    listings = 0
    checks = 0
    broken = False

    async def catalog_cursor(self):
        return self.version

    async def catalog_unchanged(self, cursor):
        self.checks += 1
        return cursor == self.version

    async def iter_remote_assets(self):
        self.listings += 1
        async for asset in super().iter_remote_assets():
            yield asset
        if self.broken:
            raise TransientNetworkError("private-error")


def wait_for_storage(client, ready):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get("/api/storage", headers=HEADERS)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        info = response.json()
        if not info["refreshing"] and ready(info):
            return info
        time.sleep(0.01)
    pytest.fail("Catalog was not published")


def test_warm_without_jobs_and_revalidate_before_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "START_DELAY", 0.01)
    paths = AppPaths(tmp_path / "app")
    backend = Library()
    asset = backend.seed_remote_asset(asset_id="private-id", filename="private.jpg", payload=b"a")
    app = create_app(paths=paths, backend=backend, session_token="synthetic")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/storage").status_code == 401
        result = wait_for_storage(client, lambda s: s["objects"] == 1)
        assert result["catalog_bytes"] > 0 and result["database_bytes"] >= result["catalog_bytes"]
        assert result["checked_at"] and not result["failed"]
        assert result["confirmed"] and result["automatic"] and not result["deferred"]
        assert result["verified_at"] == result["checked_at"]
        due = datetime.fromisoformat(result["next_check_at"])
        assert due > datetime.now(UTC) + timedelta(minutes=59)
        assert "private" not in str(result) and "initial" not in str(result)
        assert not app.state.ctx.store.list_jobs()
        assert not backend.upload_calls and not backend.download_calls and not backend.hash_calls

        # Begin a user preview only after warming. No second remote walk if unchanged.
        local = tmp_path / "copy.jpg"
        local.write_bytes(b"a")
        request = {"paths": [str(local)], "preview": True}
        endpoint = "/api/jobs/dry-run/upload"
        plan = client.post(endpoint, headers=HEADERS, json=request).json()
        assert plan["catalog_refreshed"] and plan["remote_duplicate_count"] == 1
        assert backend.listings == 1 and backend.checks == 1
        old = client.get("/api/remote/browse", headers=HEADERS).json()["catalog_revision"]
        backend.version = "new"
        asset.checksum = None
        plan = client.post(endpoint, headers=HEADERS, json=request).json()
        assert plan["unverified_upload_files"] == plan["to_transfer_count"] == 1
        assert backend.listings == backend.checks == 2
        assert not backend.hash_calls
        stale = client.post(
            "/api/jobs/dry-run/download",
            headers=HEADERS,
            json={
                "catalog_revision": old,
                "target_dir": str(tmp_path / "copies"),
                "preview": True,
            },
        )
        assert stale.status_code == 409 and not backend.download_calls


def test_preference_and_successful_login_trigger_warmup(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "START_DELAY", 0.01)
    paths = AppPaths(tmp_path / "app")
    save_settings(paths.ensure(), UserSettings(warm_cloud_catalog=False))
    backend = Library(authenticated=False)
    backend.seed_remote_asset(asset_id="a", filename="one.jpg", payload=b"one").checksum = None
    app = create_app(paths=paths, backend=backend, session_token="synthetic")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.headers.update(HEADERS)
        assert not client.get("/api/settings").json()["warm_cloud_catalog"]
        login = {"apple_id": "test@example.invalid", "password": "mock"}
        client.post("/api/auth/login", json=login).raise_for_status()
        client.put("/api/settings", json={"warm_cloud_catalog": True}).raise_for_status()
        assert load_settings(paths).warm_cloud_catalog
        assert not backend.listings
        client.post("/api/auth/2fa", json={"code": "123456"}).raise_for_status()
        wait_for_storage(client, lambda s: s["objects"] == 1)
        assert not backend.hash_calls and not backend.download_calls
        client.put("/api/settings", json={"warm_cloud_catalog": False}).raise_for_status()
        assert not load_settings(paths).warm_cloud_catalog
        assert client.get("/api/storage").json()["next_check_at"] is None
        client.post("/api/auth/logout").raise_for_status()
        assert client.get("/api/storage").json()["checked_at"] is None
        assert client.get("/api/storage").json()["verified_at"] is None
        assert client.get("/api/storage").json()["objects"] == 0


def test_background_timer_stays_local_while_upload_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "START_DELAY", 0.01)
    started, finish = threading.Event(), threading.Event()

    class UploadingLibrary(Library):
        auth_calls = 0

        async def get_auth_state(self, *, include_quota=True):
            self.auth_calls += 1
            return await super().get_auth_state(include_quota=include_quota)

        async def upload_file(self, source_path, *, on_progress=None):
            started.set()
            assert await asyncio.to_thread(finish.wait, 10)
            return await super().upload_file(source_path, on_progress=on_progress)

    backend = UploadingLibrary()
    paths = AppPaths(tmp_path / "app").ensure()
    save_settings(paths, UserSettings(warm_cloud_catalog=False, prevent_sleep=False))
    source = tmp_path / "synthetic.jpg"
    source.write_bytes(b"demo")
    app = create_app(paths=paths, backend=backend, session_token="synthetic")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.headers.update(HEADERS)
        plan = client.post(
            "/api/jobs/dry-run/upload",
            json={
                "paths": [str(source)],
                "check_remote": False,
            },
        ).json()
        job = "/api/jobs/" + plan["job_id"]
        client.post(job + "/start").raise_for_status()
        try:
            assert started.wait(5)
            before = backend.auth_calls
            client.put("/api/settings", json={"warm_cloud_catalog": True}).raise_for_status()
            wait_for_storage(client, lambda s: s["deferred"])
            assert backend.auth_calls == before and not backend.listings and not backend.checks
        finally:
            finish.set()
        client.post(job + "/pause").raise_for_status()


def test_switch_off_during_warmup_discards_incomplete_index(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "START_DELAY", 0.01)
    started, resume = threading.Event(), threading.Event()

    class SlowLibrary(Library):
        async def iter_remote_assets(self):
            async for asset in super().iter_remote_assets():
                yield asset
            started.set()
            assert await asyncio.to_thread(resume.wait, 5)

    backend = SlowLibrary()
    for i in range(64):
        backend.seed_remote_asset(asset_id=str(i), filename=f"{i}.jpg", payload=b"demo")
    app = create_app(paths=AppPaths(tmp_path), backend=backend, session_token="synthetic")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        try:
            assert started.wait(5)
            data = client.get("/api/storage", headers=HEADERS).json()
            assert data["refreshing"] and data["processed"] == 64 and not data["objects"]
            assert not data["next_check_at"] and not data["confirmed"]
            assert client.post("/api/remote/sync-index", headers=HEADERS).status_code == 409
            client.put(
                "/api/settings", json={"warm_cloud_catalog": False}, headers=HEADERS
            ).raise_for_status()
        finally:
            resume.set()
        result = wait_for_storage(client, lambda s: True)
        assert not result["objects"] and not result["failed"]
        assert not backend.upload_calls and not backend.hash_calls and not backend.download_calls


async def test_14k_metadata_only_and_recovery(store):
    class LargeLibrary(Library):
        async def iter_remote_assets(self):
            self.listings += 1
            for i in range(14000):
                yield RemoteAsset(
                    remote_asset_id=f"asset-{i}",
                    filename=f"sample-{i}.mov",
                    size_bytes=1000000000 + i,
                    checksum=f"opaque-{i}",
                )
                if self.broken and i == 127:
                    raise TransientNetworkError("private-error")

    backend = LargeLibrary()
    cloud = catalog.CloudCatalog(
        store,
        backend,
        EventBus(),
        enabled=lambda: True,
        idle=lambda: True,
    )
    assert await cloud.refresh("account", background=True) == 14000
    first = store.catalog_storage("mock")
    assert first["objects"] == 14000 and 0 < first["catalog_bytes"] < 16 * 1024**2
    wal = Path(f"{store.db_path}-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    assert store._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    print("14k metadata:", first)
    assert await cloud.refresh("account", background=True) == 14000
    plan = UploadCatalog({1000000200})
    await cloud.refresh("account", plan)
    assert plan.total == 14000 and plan.unknown == {1000000200}
    assert backend.listings == 1 and backend.checks == 2
    verified = store.catalog_storage("mock")
    assert verified["checked_at"] == first["checked_at"]
    assert verified["verified_at"] > first["verified_at"]
    backend.broken = True
    backend.version = "changed"
    with pytest.raises(TransientNetworkError):
        await cloud.refresh("account", background=True)
    assert cloud.failed and not cloud.running
    assert store.catalog_storage("mock") == verified
    backend.broken = False
    await cloud.refresh("account", background=True)
    assert not cloud.failed
    assert store.catalog_storage("mock")["catalog_bytes"] == first["catalog_bytes"]
    assert not backend.hash_calls and not backend.download_calls and not backend.upload_calls
    assert not store.list_jobs()


async def test_quick_check_persists_without_invalidating_selection(tmp_path):
    path = tmp_path / "synthetic.sqlite"
    store = StateStore(path)
    backend = Library()
    cloud = catalog.CloudCatalog(
        store,
        backend,
        EventBus(),
        enabled=lambda: True,
        idle=lambda: True,
    )
    await cloud.refresh("account", background=True)
    stamp = store.catalog_revision("mock")
    assert not store.confirm_catalog("mock", "other", stamp)
    assert not store.confirm_catalog("mock", "account", "stale")
    await cloud.refresh("account", background=True)
    verified = store.catalog_storage("mock")["verified_at"]
    store.close()
    store = StateStore(path)
    try:
        assert store.catalog_revision("mock") == stamp
        assert store.catalog_storage("mock")["verified_at"] == verified
        store.clear_remote_index("mock")
        assert store.catalog_storage("mock")["verified_at"] is None
    finally:
        store.close()


async def test_retry_and_login_state(store):
    class Unavailable(Library):
        error = RateLimitError("synthetic", retry_after=1800)

        async def catalog_cursor(self):
            raise self.error

    backend = Unavailable()
    cloud = catalog.CloudCatalog(
        store,
        backend,
        EventBus(),
        enabled=lambda: True,
        idle=lambda: True,
    )
    before = datetime.now(UTC)
    with pytest.raises(RateLimitError):
        await cloud.refresh("account", background=True)
    status = cloud.status(True)
    assert status["failed"] and not status["confirmed"]
    assert datetime.fromisoformat(status["next_check_at"]) >= before + timedelta(minutes=30)
    backend.error = AuthExpiredError("synthetic")
    with pytest.raises(AuthExpiredError):
        await cloud.refresh("account")
    assert cloud.status(True)["needs_login"] and cloud.status(True)["next_check_at"] is None


def test_previous_catalog_migration_and_account_replacement(tmp_path):
    path = tmp_path / "synthetic.sqlite"
    conn = sqlite3.connect(path)
    old = "2026-01-01T10:00:00+00:00"
    conn.execute(
        "CREATE TABLE catalog_state (service TEXT PRIMARY KEY, "
        "account_key TEXT NOT NULL, checked_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO catalog_state VALUES ('mock', 'first', ?)", (old,))
    conn.commit()
    conn.close()
    store = StateStore(path)
    try:
        assert store.catalog_storage("mock")["verified_at"] == old
        assert store.confirm_catalog("mock", "first", old)
        assert store.catalog_revision("mock") == old
        assert store.catalog_storage("mock")["verified_at"] != old
        store.begin_catalog()
        store.publish_catalog("mock", "second")
        store.discard_catalog()
        assert store.catalog_storage("mock")["verified_at"] == store.catalog_stamp("mock", "second")
        assert not store.confirm_catalog("mock", "first", old)
    finally:
        store.close()


def test_defers_until_window_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "START_DELAY", 0.01)
    monkeypatch.setattr(catalog, "BUSY_DELAY", 0.03)
    ready = threading.Event()
    backend = Library()
    app = create_app(
        paths=AppPaths(tmp_path), backend=backend, session_token="synthetic", window_ready=ready
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        status = wait_for_storage(client, lambda s: s["deferred"])
        assert not backend.listings and not status["next_check_at"]
        ready.set()
        result = wait_for_storage(client, lambda s: s["confirmed"])
        assert backend.listings == 1 and not result["deferred"] and result["next_check_at"]


def test_manual_metadata_refresh_with_automatic_disabled(tmp_path):
    paths = AppPaths(tmp_path / "app")
    save_settings(paths.ensure(), UserSettings(warm_cloud_catalog=False))
    backend = Library()
    app = create_app(paths=paths, backend=backend, session_token="synthetic")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.headers.update(HEADERS)
        client.post("/api/remote/sync-index").raise_for_status()
        data = client.get("/api/storage").json()
        assert not data["automatic"] and data["next_check_at"] is None
        assert data["confirmed"] and data["verified_at"] and data["objects"] == 0
        assert backend.listings == 1 and not backend.download_calls and not backend.hash_calls
        backend.broken = True
        assert client.post("/api/remote/sync-index").status_code == 503
        failed = client.get("/api/storage").json()
        assert failed["failed"] and not failed["confirmed"]
        assert failed["verified_at"] == data["verified_at"]


async def test_account_scope_and_obsolete_hash_pruning(store):
    backend = Library()
    asset = backend.seed_remote_asset(asset_id="one", filename="a.mov", payload=b"one")
    asset.checksum = "version1"
    cloud = catalog.CloudCatalog(
        store,
        backend,
        EventBus(),
        enabled=lambda: True,
        idle=lambda: True,
    )
    await cloud.refresh("a", background=True)
    store.cache_verified_hash("mock", "a", asset, "file", "a" * 64)
    await cloud.refresh("b", background=True)
    assert store.catalog_storage("mock")["verified_at"] == store.catalog_revision("mock")
    assert backend.listings == 2 and backend.checks == 0
    assert store.resource_hash("mock", "a", asset, "file")
    backend.remote_assets.clear()
    await cloud.refresh("a", background=True)
    assert store.catalog_count("mock") == 0
    assert store.resource_hash("mock", "a", asset, "file") is None


def test_busy_catalog_defers_user_requests_and_transfer_across_restart(tmp_path, monkeypatch):
    class BusyLibrary(Library):
        probes = auth_calls = 0

        async def get_auth_state(self, *, include_quota=True):
            self.auth_calls += 1
            return await super().get_auth_state(include_quota=include_quota)

        async def catalog_cursor(self):
            self.probes += 1
            raise ServiceUnavailableError("private", retry_after=1800)

    monkeypatch.setattr(catalog, "START_DELAY", 0.01)
    paths = AppPaths(tmp_path / "app").ensure()
    save_settings(paths, UserSettings(prevent_sleep=False))
    source = tmp_path / "synthetic.jpg"
    source.write_bytes(b"synthetic")
    endpoint = "/api/jobs/dry-run/upload"
    backend = BusyLibrary()
    with TestClient(
        create_app(paths=paths, backend=backend, session_token="synthetic"),
        base_url="http://127.0.0.1",
    ) as client:
        client.headers.update(HEADERS)
        result = wait_for_storage(client, lambda s: s["failed"])
        assert datetime.fromisoformat(result["next_check_at"]) > (
            datetime.now(UTC) + timedelta(seconds=1790)
        )
        assert backend.probes == 1 and not backend.listings
        entries = client.get("/api/journal").json()["items"]
        assert "в фоне" in entries[0]["message"] and "Код 503" in entries[0]["detail"]
        assert "private" not in str(entries)

    backend = BusyLibrary()
    with TestClient(
        create_app(paths=paths, backend=backend, session_token="synthetic"),
        base_url="http://127.0.0.1",
    ) as client:
        client.headers.update(HEADERS)
        info = client.get("/api/storage").json()
        assert datetime.fromisoformat(info["next_check_at"]) > (
            datetime.now(UTC) + timedelta(seconds=1790)
        )
        request = {"paths": [str(source)]}
        for r in (client.post("/api/remote/sync-index"), client.post(endpoint, json=request)):
            assert r.status_code == 503 and 1790 <= int(r.headers["Retry-After"]) <= 1800
        assert not backend.auth_calls and not backend.probes and not backend.listings
        plan = client.post(endpoint, json={**request, "check_remote": False}).json()
        url = "/api/jobs/" + plan["job_id"]
        client.post(url + "/start").raise_for_status()
        stats = client.get(url).json()["runtime"]
        assert stats["network_state"] == "server_wait" and stats["http_status"] == 503
        client.post(url + "/pause").raise_for_status()
        assert not backend.upload_calls


def test_restart_after_recent_warmup_skips_auto_listing_but_not_new_plan(tmp_path, monkeypatch):
    paths = AppPaths(tmp_path / "app").ensure()
    backend = Library()
    monkeypatch.setattr(catalog, "START_DELAY", 0.01)
    with TestClient(
        create_app(paths=paths, backend=backend, session_token="synthetic"),
        base_url="http://127.0.0.1",
    ) as client:
        first = wait_for_storage(client, lambda s: s["confirmed"])
        assert backend.listings == 1 and first["objects"] == 0

    backend = Library()
    backend.seed_remote_asset(asset_id="a", filename="added.jpg", payload=b"added")
    source = tmp_path / "new.jpg"
    source.write_bytes(b"added")
    with TestClient(
        create_app(paths=paths, backend=backend, session_token="synthetic"),
        base_url="http://127.0.0.1",
    ) as client:
        result = wait_for_storage(
            client,
            lambda s: (
                s["next_check_at"]
                and (
                    datetime.fromisoformat(s["next_check_at"])
                    > datetime.now(UTC) + timedelta(minutes=59)
                )
            ),
        )
        assert not backend.listings and result["verified_at"] == first["verified_at"]
        plan = client.post(
            "/api/jobs/dry-run/upload",
            headers=HEADERS,
            json={
                "paths": [str(source)],
                "preview": True,
            },
        ).json()
        assert backend.listings == 1 and plan["remote_duplicate_count"] == 1


async def test_no_full_listing_after_interruption_or_failed_change_probe(store):
    idle = True

    class BusyLibrary(Library):
        probes = 0
        error = True

        async def catalog_cursor(self):
            self.probes += 1
            return "cursor"

        async def catalog_unchanged(self, cursor):
            nonlocal idle
            if self.error:
                raise ServiceUnavailableError("private", retry_after=1900)
            idle = False  # A transfer started while the probe was in flight.
            return False

    backend = BusyLibrary()
    cloud = catalog.CloudCatalog(
        store,
        backend,
        EventBus(),
        enabled=lambda: idle,
        idle=lambda: True,
    )
    await cloud.refresh("a", background=True)
    stamp = store.last_catalog_check("mock", "a")
    with pytest.raises(ServiceUnavailableError):
        await cloud.refresh("a", background=True)
    assert cloud.due > datetime.now(UTC) + timedelta(seconds=1890)
    backend.error = False
    with pytest.raises(catalog.CatalogInterrupted):
        await cloud.refresh("a", background=True)
    assert backend.probes == backend.listings == 1
    assert store.last_catalog_check("mock", "a") == stamp
    assert store.last_catalog_check("mock", "other") is None


def test_paused_task_gets_resume_window_after_login_and_restart(tmp_path):
    paths = AppPaths(tmp_path / "app").ensure()
    source = tmp_path / "one.jpg"
    source.write_bytes(b"file")
    backend = Library()
    with TestClient(
        create_app(paths=paths, backend=backend, session_token="synthetic"),
        base_url="http://127.0.0.1",
    ) as client:
        client.headers.update(HEADERS)
        plan = client.post(
            "/api/jobs/dry-run/upload",
            json={
                "paths": [str(source)],
                "check_remote": False,
            },
        ).json()
        client.post("/api/jobs/" + plan["job_id"] + "/pause").raise_for_status()
        due = client.get("/api/storage").json()["next_check_at"]
        assert datetime.fromisoformat(due) > datetime.now(UTC) + timedelta(seconds=55)
    backend = Library(authenticated=False)
    with TestClient(
        create_app(paths=paths, backend=backend, session_token="synthetic"),
        base_url="http://127.0.0.1",
    ) as client:
        client.headers.update(HEADERS)
        due = client.get("/api/storage").json()["next_check_at"]
        assert datetime.fromisoformat(due) > datetime.now(UTC) + timedelta(seconds=55)
        login = {"apple_id": "synthetic@example.invalid", "password": "mock"}
        client.post("/api/auth/login", json=login).raise_for_status()
        client.post("/api/auth/2fa", json={"code": "123456"}).raise_for_status()
        due = client.get("/api/storage").json()["next_check_at"]
        assert datetime.fromisoformat(due) > datetime.now(UTC) + timedelta(seconds=55)
        assert not backend.listings and not backend.upload_calls
