"""Cloud metadata only. Every database, source and simulated library is isolated."""

import asyncio
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import AppPaths, UserSettings, load_settings, save_settings
from lllarge.engine.events import EventBus
from lllarge.errors import TransientNetworkError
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
        stale = client.post("/api/jobs/dry-run/download", headers=HEADERS, json={
            "catalog_revision": old, "target_dir": str(tmp_path / "copies"), "preview": True,
        })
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
        client.post("/api/auth/logout").raise_for_status()
        assert client.get("/api/storage").json()["checked_at"] is None
        assert client.get("/api/storage").json()["objects"] == 0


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
            client.put("/api/settings", json={"warm_cloud_catalog": False},
                       headers=HEADERS).raise_for_status()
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
                    remote_asset_id=f"asset-{i}", filename=f"sample-{i}.mov",
                    size_bytes=1000000000 + i, checksum=f"opaque-{i}",
                )
                if self.broken and i == 127:
                    raise TransientNetworkError("private-error")

    backend = LargeLibrary()
    cloud = catalog.CloudCatalog(
        store, backend, EventBus(), enabled=lambda: True, idle=lambda: True,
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
    backend.broken = True
    backend.version = "changed"
    with pytest.raises(TransientNetworkError):
        await cloud.refresh("account", background=True)
    assert cloud.failed and not cloud.running
    assert store.catalog_storage("mock") == first
    backend.broken = False
    await cloud.refresh("account", background=True)
    assert not cloud.failed
    assert store.catalog_storage("mock")["catalog_bytes"] == first["catalog_bytes"]
    assert not backend.hash_calls and not backend.download_calls and not backend.upload_calls
    assert not store.list_jobs()


async def test_account_scope_and_obsolete_hash_pruning(store):
    backend = Library()
    asset = backend.seed_remote_asset(asset_id="one", filename="a.mov", payload=b"one")
    asset.checksum = "version1"
    cloud = catalog.CloudCatalog(
        store, backend, EventBus(), enabled=lambda: True, idle=lambda: True,
    )
    await cloud.refresh("a", background=True)
    store.cache_verified_hash("mock", "a", asset, "file", "a" * 64)
    await cloud.refresh("b", background=True)
    assert backend.listings == 2 and backend.checks == 0
    assert store.resource_hash("mock", "a", asset, "file")
    backend.remote_assets.clear()
    await cloud.refresh("a", background=True)
    assert store.catalog_count("mock") == 0
    assert store.resource_hash("mock", "a", asset, "file") is None
