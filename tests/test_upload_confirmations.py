"""Synthetic Photos registrations and typed, deliberately unordered CloudKit responses."""

import asyncio
import json
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
import requests

from lllarge.backends import confirmations
from lllarge.backends.base import UploadReceipt
from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.photos_api import PhotosAPI
from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.engine.runner import MAX_AUTO_INFLIGHT, TransferEngine
from lllarge.errors import (
    AuthExpiredError,
    ConfirmationTimeout,
    PermanentAssetError,
    ServiceUnavailableError,
    TransientNetworkError,
)
from lllarge.journal import Journal
from lllarge.scanner.discovery import run_upload_dry_run


def _record(name, *, size=100, ref=None, deleted=False):
    master = name.startswith("m-")
    fields = (
        {"resOriginalRes": {"type": "ASSETID", "value": {"size": size}}}
        if master
        else {
            "masterRef": {"type": "REFERENCE", "value": {"recordName": ref or "m-" + name[2:]}},
            "isDeleted": {"type": "INT64", "value": int(deleted)},
        }
    )
    return dict(recordName=name, recordType="CPLMaster" if master else "CPLAsset", fields=fields)


class _Client:
    def __init__(self):
        self.session = object()
        self.sent = []
        self.lookups = []
        self.fault = None

    def upload_file(self, path):
        key = Path(path).parent.name
        self.sent.append(key)
        return UploadReceipt("m-" + key, "a-" + key)

    def lookup(self, *, record_names):
        self.lookups.append(record_names)
        if self.fault:
            raise self.fault
        return [_record(k) for k in reversed(record_names)]


def _backend(tmp_path, client):
    backend = ICloudPhotosBackend(tmp_path / "fake")
    backend._api = SimpleNamespace(
        requires_2fa=False,
        is_trusted_session=True,
        photos=client,
    )
    return backend


def _job(store, tmp_path, count=1, concurrency="auto"):
    paths = []
    for n in range(count):
        path = tmp_path / str(n) / "same.mov"
        path.parent.mkdir()
        path.write_bytes(bytes([n]) * 100)
        paths.append(path)
    settings = UserSettings(prevent_sleep=False, concurrency=concurrency)
    job, _ = run_upload_dry_run(
        store=store,
        sources=paths,
        settings=settings,
        service="icloud_photos",
    )
    return job.id, settings


@pytest.fixture(autouse=True)
def fast_lookups(monkeypatch):
    monkeypatch.setattr(confirmations, "LOOKUP_WINDOW", 0.01)


@pytest.mark.parametrize("concurrency,claimed", [("auto", MAX_AUTO_INFLIGHT), (2, 2)])
async def test_auto_releases_only_registered_senders_and_limits_waiting(
    store,
    tmp_path,
    monkeypatch,
    concurrency,
    claimed,
):
    count = MAX_AUTO_INFLIGHT + 3
    job, settings = _job(store, tmp_path, count, concurrency)
    client = _Client()
    backend = _backend(tmp_path, client)
    engine = TransferEngine(store=store, backend=backend, settings=settings, events=EventBus())
    gate = asyncio.Event()
    ready = asyncio.Event()
    confirm = backend.confirm_upload
    waiting = 0

    async def hold(*args, **kwargs):
        nonlocal waiting
        waiting += 1
        if waiting == claimed:
            ready.set()
        await gate.wait()
        return await confirm(*args, **kwargs)

    monkeypatch.setattr(backend, "confirm_upload", hold)
    await engine.start_job(job)
    try:
        await asyncio.wait_for(ready.wait(), 5)
        stats = engine.get_runtime_stats(job)
        assert stats["awaiting_confirmation"] == len(client.sent) == claimed
        assert stats["active_transfers"] == 0 and not stats["transfers"]
        assert store.get_job(job).completed_items == 0
        assert all(
            i.pending_asset_id and i.upload_uncertain
            for i in store.list_items(job).items
            if i.status == "in_progress"
        )
    finally:
        gate.set()
        await engine.wait_job(job, timeout=8)
    assert store.get_job(job).completed_items == len(set(client.sent)) == len(client.sent) == count
    assert not engine._confirming and engine._inflight == 0
    assert all(len(group) <= confirmations.MAX_BATCH * 2 for group in client.lookups)
    for item in store.list_items(job).items:
        key = Path(item.primary_path).parent.name
        assert item.remote_asset_id == "a-" + key
        assert not item.pending_master_id and not item.pending_asset_id
        assert not item.upload_uncertain


@pytest.mark.parametrize("missing", [False, True])
async def test_confirmation_counts_once_per_receipt(
    store,
    app_paths,
    tmp_path,
    monkeypatch,
    missing,
):
    client = _Client()
    if missing:
        monkeypatch.setattr(confirmations, "UPLOAD_HYDRATION_TIMEOUT", 0)
        client.lookup = lambda **kwargs: []
    backend = _backend(tmp_path, client)
    job, settings = _job(store, tmp_path)
    journal = Journal(app_paths, store, demo=True, recovered=0)
    feedback = []
    monkeypatch.setattr(backend._pacer, "confirmed", lambda size, start: feedback.append(size))
    engine = TransferEngine(
        store=store,
        backend=backend,
        settings=settings,
        events=EventBus(observer=journal.observe),
    )
    try:
        await engine.start_job(job)
        await engine.wait_job(job, timeout=5)
        data = journal.snapshot()["confirmation_attempts"]
        assert data["confirmed"] == int(not missing)
        assert data["timeout"] == int(missing)
        assert feedback == ([] if missing else [100])
        assert not data["deferred"] and not data["failed"]
        assert len(client.sent) == 1
    finally:
        await engine.shutdown()
        await backend.close()


async def test_group_lookup_checks_pair_size_deletion_and_exact_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(confirmations, "UPLOAD_HYDRATION_TIMEOUT", 0)
    client = _Client()
    backend = _backend(tmp_path, client)

    def mixed(**kwargs):
        client.lookups.append(kwargs["record_names"])
        return [
            _record("a-2", ref="m-1"),
            _record("m-1"),
            _record("a-1"),
            _record("m-2"),
            _record("m-3", size=99),
            _record("a-3"),
            _record("m-4"),
            _record("m-5"),
            _record("a-5", deleted=True),
            _record("a-6"),
            _record("m-6"),
            _record("m-6"),
        ]

    client.lookup = mixed
    results = await asyncio.gather(
        *(
            backend.confirm_upload(UploadReceipt(f"m-{n}", f"a-{n}"), 100, can_poll=lambda: True)
            for n in range(1, 7)
        ),
        return_exceptions=True,
    )
    assert len(client.lookups) == 1
    assert results[0].remote_asset_id == "a-1"
    assert isinstance(results[3], ConfirmationTimeout)
    assert not isinstance(results[1], ConfirmationTimeout)
    assert all(isinstance(e, PermanentAssetError) and e.upload_uncertain for e in results[1:])


async def test_poll_only_missing_receipts_without_another_write(tmp_path, monkeypatch):
    client = _Client()
    backend = _backend(tmp_path, client)
    original = client.lookup

    def partial(**kwargs):
        response = original(**kwargs)
        if len(client.lookups) == 1:
            response = [r for r in response if r["recordName"] != "a-2"]
        return response

    client.lookup = partial
    monkeypatch.setattr(confirmations, "UPLOAD_HYDRATION_INTERVAL", 0.01)
    results = await asyncio.gather(
        *(
            backend.confirm_upload(UploadReceipt(f"m-{n}", f"a-{n}"), 100, can_poll=lambda: True)
            for n in (1, 2)
        )
    )
    assert [r.remote_asset_id for r in results] == ["a-1", "a-2"]
    assert len(client.lookups) == 2 and set(client.lookups[1]) == {"m-2", "a-2"}
    assert not client.sent


async def test_crash_reopens_receipt_before_new_upload(tmp_path):
    db = tmp_path / "synthetic.sqlite"
    store = StateStore(db)
    try:
        job, settings = _job(store, tmp_path, 2, concurrency=1)
        item = store.list_items(job).items[-1]
        store.update_job_status(job, "running")
        store.update_item_status(item.id, "in_progress")
        store.remember_upload_receipt(item.id, "m-existing", "a-existing")
    finally:
        store.close()
    reopened = StateStore(db)
    try:
        reopened.recover_interrupted_jobs()
        first = reopened.get_next_runnable_item(job)
        assert first.id == item.id and first.upload_uncertain
        assert "pending_master_id" not in first.model_dump()
        client = _Client()
        backend = _backend(tmp_path, client)
        feedback = []

        def broken_feedback(size, started_at):
            feedback.append(size)
            raise RuntimeError("synthetic feedback failure")

        backend._pacer.confirmed = broken_feedback
        engine = TransferEngine(
            store=reopened,
            backend=backend,
            settings=settings,
            events=EventBus(),
        )
        await engine.start_job(job)
        await engine.wait_job(job, timeout=5)
        assert reopened.get_job(job).completed_items == 2
        assert reopened.get_item(item.id).remote_asset_id == "a-existing"
        assert len(client.sent) == 1
        assert client.lookups[0] == ["m-existing", "a-existing"]
        assert feedback == [100]  # Only the new upload, not the old receipt.
    finally:
        reopened.close()


@pytest.mark.parametrize("fault", ["503", "auth", "pause"])
async def test_pause_or_fault_during_confirmation_never_reuploads(
    store,
    tmp_path,
    monkeypatch,
    fault,
):
    job, settings = _job(store, tmp_path)
    client = _Client()
    backend = _backend(tmp_path, client)
    engine = TransferEngine(store=store, backend=backend, settings=settings, events=EventBus())
    if fault == "auth":
        client.fault = AuthExpiredError("synthetic")
    elif fault == "503":
        client.fault = ServiceUnavailableError("synthetic")
        monkeypatch.setattr(engine, "_compute_backoff", lambda _: 0.05)
    else:
        monkeypatch.setattr(confirmations, "LOOKUP_WINDOW", 0.1)
    await engine.start_job(job)
    if fault == "pause":
        async with asyncio.timeout(3):
            while not engine.get_runtime_stats(job).get("awaiting_confirmation"):
                await asyncio.sleep(0)
        await engine.pause_job(job)
        assert not client.lookups
    elif fault == "503":
        async with asyncio.timeout(3):
            while engine.get_runtime_stats(job).get("network_state") != "server_wait":
                await asyncio.sleep(0)
        await engine.pause_job(job)
    else:
        await engine.wait_job(job, timeout=3)
        assert store.get_job(job).status == "paused_auth"
    item = store.list_items(job).items[0]
    assert item.pending_master_id == "m-0" and item.upload_uncertain
    client.fault = None
    await engine.start_job(job)
    await engine.wait_job(job, timeout=5)
    assert store.get_job(job).completed_items == 1
    assert client.sent == ["0"]
    assert len(client.lookups) == (1 if fault == "pause" else 2)


async def test_failed_registration_checkpoint_pauses_without_blind_resend(
    store,
    tmp_path,
    monkeypatch,
):
    job, settings = _job(store, tmp_path)
    client = _Client()
    engine = TransferEngine(
        store=store, backend=_backend(tmp_path, client), settings=settings, events=EventBus()
    )

    def fail(*args):
        raise sqlite3.OperationalError("synthetic checkpoint failure")

    monkeypatch.setattr(store, "remember_upload_receipt", fail)
    await engine.start_job(job)
    await engine.wait_job(job, timeout=3)
    assert store.get_job(job).status == "paused"
    assert engine.get_runtime_stats(job)["worker_failed"]
    assert store.get_next_runnable_item(job).upload_uncertain
    assert client.sent == ["0"] and not client.lookups


@pytest.mark.parametrize(
    "code,status",
    [
        ("TRY_AGAIN_LATER", 503),
        ("THROTTLED", 429),
        ("AUTHENTICATION_REQUIRED", 421),
    ],
)
async def test_per_record_server_delay(tmp_path, code, status):
    client = _Client()
    client.lookup = lambda **kwargs: [
        {"recordName": "m-0", "serverErrorCode": code, "retryAfter": 75},
    ]
    with pytest.raises(TransientNetworkError) as caught:
        await _backend(tmp_path, client).confirm_upload(
            UploadReceipt("m-0", "a-0"),
            100,
            can_poll=lambda: True,
        )
    assert caught.value.http_status == status and caught.value.retry_after == 75
    assert caught.value.upload_uncertain


async def test_explicit_resend_discards_only_its_own_receipt(store, tmp_path):
    job, _ = _job(store, tmp_path, 2)
    first, second = store.list_items(job).items
    for item in (first, second):
        store.remember_upload_receipt(item.id, "m-0", "a-0")
        store.update_item_status(item.id, "failed", error_code="UploadUnconfirmed")
    assert store.requeue_failed_items(job, [first.id], confirm_resend=True) == 1
    assert not store.get_item(first.id).pending_asset_id
    assert not store.get_item(first.id).pending_master_id
    assert store.requeue_failed_items(job) == 1
    assert store.get_item(second.id).pending_asset_id == "a-0"
    assert store.get_item(second.id).upload_uncertain


@pytest.mark.parametrize("status", [200, 409, 503])
async def test_photos_wire_flow_without_network(tmp_path, status):
    """Run the real serializer, streaming adapter and response parsers."""
    data = b"synthetic-video" * 10000
    source = tmp_path / "demo.mov"
    source.write_bytes(data)
    calls = []
    seen = []

    class Transport(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            route = urlparse(request.url).path
            calls.append(route)
            if route == "/photosupload/createUploadUrl":
                assets = json.loads(request.body)["assets"]
                assert list(assets.values()) == [len(data)]
                body = {"uploadUrls": {next(iter(assets)): "https://mock.icloud.com/bytes"}}
            elif route == "/bytes":
                assert b"".join(iter(lambda: request.body.read(65536), b"")) == data
                body = {"singleFile": {"size": len(data), "receipt": "example"}}
            elif route == "/photosupload/putAsset":
                assert len(json.loads(request.body)["files"]) == 1
                body = [{"cplMaster": "m-1", "cplAsset": "a-1", "response": {"status": status}}]
            else:
                prefix = "/database/1/com.apple.photos.cloud/production/private"
                assert route == prefix + "/records/lookup"
                payload = json.loads(request.body)
                assert payload["zoneID"]["zoneName"] == "PrimarySync"
                assert set(payload["desiredKeys"]) == {"masterRef", "isDeleted", "resOriginalRes"}
                names = {r["recordName"] for r in json.loads(request.body)["records"]}
                assert names == {"m-1", "a-1"}
                body = {"records": [_record(k, size=len(data)) for k in ("a-1", "m-1")]}
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(body).encode()
            return response

        def close(self):
            pass

    with requests.Session() as session:
        session.trust_env = False
        session.adapters.clear()
        session.mount("https://", Transport())
        endpoint = {"url": "https://mock.icloud.com"}
        client = PhotosAPI(
            session=session,
            params={},
            webservices={"photosupload": endpoint, "ckdatabasews": endpoint},
        )
        backend = _backend(tmp_path, client)
        backend._api.photos.session = session
        send = backend.upload_file(source, on_progress=lambda done, _: seen.append(done))
        if status == 503:
            with pytest.raises(TransientNetworkError) as caught:
                await send
            assert caught.value.http_status == 503 and caught.value.upload_uncertain
        else:
            result = await send
            assert result.remote_asset_id == "a-1" and result.remote_size_bytes == len(data)
    expected = ["/photosupload/createUploadUrl", "/bytes", "/photosupload/putAsset"]
    assert calls == (
        expected
        if status == 503
        else expected + ["/database/1/com.apple.photos.cloud/production/private/records/lookup"]
    )
    assert seen[0] == 0 and 0 < seen[1] < seen[-1] == len(data)
    assert source.read_bytes() == data


def test_upload_size_survives_full_transport_above_four_gib():
    """Virtual reader, no large allocation, temporary video or real HTTP."""
    total = (4 << 30) + 123
    block = b"x" * 65536

    class VirtualReader:
        position = 0

        def __len__(self):
            return total

        def tell(self):
            return self.position

        def read(self, size):
            assert 0 < size <= len(block)
            count = min(size, total - self.position)
            self.position += count
            return block[:count]

    reader = VirtualReader()

    def open_source(mode):
        assert mode == "rb"
        return nullcontext(reader)

    source = SimpleNamespace(
        name="virtual.mov",
        open=open_source,
        stat=lambda: SimpleNamespace(st_size=total, st_mtime_ns=0),
    )

    class Transport(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            route = urlparse(request.url).path
            if route == "/photosupload/createUploadUrl":
                assets = json.loads(request.body)["assets"]
                assert list(assets.values()) == [total]
                body = {"uploadUrls": {next(iter(assets)): "https://mock.icloud.com/bytes"}}
            elif route == "/bytes":
                assert int(request.headers["Content-Length"]) == total
                assert sum(map(len, iter(lambda: request.body.read(65536), b""))) == total
                body = {"singleFile": {"size": total}}
            else:
                assert route == "/photosupload/putAsset"
                item = json.loads(request.body)["files"][0]
                assert item["singleFileUploadRequest"]["size"] == total
                body = [{"cplMaster": "m-large", "cplAsset": "a-large"}]
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(body).encode()
            return response

        def close(self):
            pass

    with requests.Session() as session:
        session.trust_env = False
        session.mount("https://", Transport())
        endpoint = {"url": "https://mock.icloud.com"}
        client = PhotosAPI(
            session=session,
            params={},
            webservices={"photosupload": endpoint, "ckdatabasews": endpoint},
        )
        assert client.upload_file(source) == UploadReceipt("m-large", "a-large")
        assert reader.tell() == total
