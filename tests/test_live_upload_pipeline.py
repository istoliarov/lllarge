"""Synthetic HEIC + MOV pairs, with the actual registration and confirmation scheduler."""

import asyncio
import hashlib
import os
import sqlite3
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import pytest

from lllarge.backends import confirmations
from lllarge.backends.base import UploadReceipt
from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.config import UserSettings
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.errors import ServiceUnavailableError
from lllarge.scanner.discovery import run_upload_dry_run


class _Photos:
    """Only issue IDs for a MOV after seeing the still's successful lookup."""

    def __init__(self):
        self.session = object()
        self.sent = {}
        self.confirmed = set()
        self.lookups = []
        self.lock = Lock()

    def upload_file(self, path):
        data = path.read_bytes()
        name = path.name
        with self.lock:
            if path.suffix == ".mov":
                assert path.with_suffix(".heic").name in self.confirmed
            assert name not in self.sent
            self.sent[name] = data
        return UploadReceipt("m-" + name, "a-" + name)

    def lookup(self, *, record_names):
        records = []
        with self.lock:
            self.lookups.append(len(record_names) // 2)
            for key in reversed(record_names):
                name = key[2:]
                if key.startswith("m-"):
                    kind = "CPLMaster"
                    fields = {"resOriginalRes": {"value": {"size": len(self.sent[name])}}}
                else:
                    kind = "CPLAsset"
                    fields = {"masterRef": {"value": {"recordName": "m-" + name}}}
                records.append({"recordType": kind, "recordName": key, "fields": fields})
                self.confirmed.add(name)
        return records


def _setup(store, tmp_path, count=1):
    source = tmp_path / "synthetic"
    source.mkdir()
    for n in range(count):
        for ext, length in (("heic", 16), ("mov", 32)):
            (source / f"{n:05d}.{ext}").write_bytes(n.to_bytes(4, "little") * length)
    settings = UserSettings(prevent_sleep=False, concurrency="auto", live_photo_mode="pair")
    backend = ICloudPhotosBackend(tmp_path / "mock")
    photos = _Photos()
    backend._api = SimpleNamespace(photos=photos, requires_2fa=False, is_trusted_session=True)
    job, plan = run_upload_dry_run(
        store=store,
        sources=[source],
        settings=settings,
        service=backend.service_name,
    )
    assert plan.live_pairs_to_transfer == plan.to_transfer_count == count
    engine = TransferEngine(store=store, backend=backend, events=EventBus(), settings=settings)
    return engine, photos, job.id


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(confirmations, "LOOKUP_WINDOW", 0.01)


async def test_pair_receipts_release_senders_and_keep_one_job_entry(store, tmp_path, monkeypatch):
    count = 8
    engine, photos, job = _setup(store, tmp_path, count)
    confirm = engine.backend.confirm_upload
    ready, release = asyncio.Event(), asyncio.Event()
    waiting = 0

    async def barrier(receipt, size, **kwargs):
        nonlocal waiting
        if receipt.asset_id.endswith(".heic"):
            waiting += 1
            if waiting == count:
                ready.set()
            await release.wait()
        return await confirm(receipt, size, **kwargs)

    feedback = []
    monkeypatch.setattr(engine.backend._pacer, "confirmed", lambda size, t0: feedback.append(size))
    monkeypatch.setattr(engine.backend, "confirm_upload", barrier)
    await engine.start_job(job)
    try:
        await asyncio.wait_for(ready.wait(), 5)
        stats = engine.get_runtime_stats(job)
        assert stats["awaiting_confirmation"] == count > stats["transfer_limit"]
        assert not stats["active_transfers"] and not stats["transfers"]
        assert all(
            i.pending_asset_id == "a-" + i.filename and not i.remote_asset_id
            for i in store.list_items(job).items
        )
        assert not photos.confirmed and not store.get_job(job).completed_items
    finally:
        release.set()
        await engine.wait_job(job, timeout=10)
    assert len(photos.sent) == len(photos.confirmed) == 2 * count
    assert sorted(feedback) == [64] * count + [128] * count
    assert max(photos.lookups) > 1
    assert store.get_job(job).completed_items == count
    for item in store.list_items(job).items:
        assert item.remote_asset_id == "a-" + item.filename
        assert item.companion_remote_asset_id == "a-" + Path(item.companion_path).name
        assert not (item.pending_asset_id or item.pending_master_id or item.upload_uncertain)
        assert sum(a.bytes_transferred for a in store.list_attempts(item.id)) == 64 + 128


@pytest.mark.parametrize("video", [False, True])
async def test_pause_with_pending_component_only_confirms_on_resume(
    store,
    tmp_path,
    monkeypatch,
    video,
):
    engine, photos, job = _setup(store, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    confirm = engine.backend.confirm_upload

    async def hold(receipt, size, **kwargs):
        if receipt.asset_id.endswith(".mov") == video:
            entered.set()
            await release.wait()
        return await confirm(receipt, size, **kwargs)

    monkeypatch.setattr(engine.backend, "confirm_upload", hold)
    await engine.start_job(job)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        pause = asyncio.create_task(engine.pause_job(job))
        await engine._stop_flags[job].wait()
    finally:
        release.set()
    await asyncio.wait_for(pause, 5)
    item = store.get_next_runnable_item(job)
    assert item.upload_uncertain
    assert item.pending_asset_id.endswith(".mov" if video else ".heic")
    assert bool(item.remote_asset_id) == video
    assert len(photos.sent) == 1 + video and len(photos.lookups) == int(video)
    await engine.start_job(job)
    await engine.wait_job(job, timeout=5)
    assert store.get_job(job).completed_items == 1
    assert len(photos.sent) == len(photos.confirmed) == 2


@pytest.mark.parametrize("before_lookup", [False, True])
async def test_another_worker_503_suppresses_new_lookup_and_mov(
    store,
    tmp_path,
    monkeypatch,
    before_lookup,
):
    engine, photos, job = _setup(store, tmp_path)
    confirm = engine.backend.confirm_upload
    activated = asyncio.Event()
    source = store.get_next_runnable_item(job)
    store.update_item_status(source.id, "queued", retry_count=4)

    async def interrupt(receipt, size, **kwargs):
        if activated.is_set():
            return await confirm(receipt, size, **kwargs)
        if not before_lookup:
            result = await confirm(receipt, size, **kwargs)
        # Simulate a second worker receiving 503 while this one holds its receipt.
        engine.defer_requests(ServiceUnavailableError("mock", retry_after=60))
        activated.set()
        assert not kwargs["can_poll"]()
        if before_lookup:
            return await confirm(receipt, size, **kwargs)
        return result

    monkeypatch.setattr(engine.backend, "confirm_upload", interrupt)
    await engine.start_job(job)
    await asyncio.wait_for(activated.wait(), 5)
    await engine.pause_job(job)
    assert engine.service_wait() > 0
    assert len(photos.sent) == 1 and len(photos.lookups) == int(not before_lookup)
    item = store.get_next_runnable_item(job)
    assert bool(item.pending_asset_id) == item.upload_uncertain == before_lookup
    assert bool(item.remote_asset_id) != before_lookup
    assert item.retry_count == (4 if before_lookup else 0)
    engine._rate_limited_until = 0
    await engine.start_job(job)
    await engine.wait_job(job, timeout=5)
    assert store.get_job(job).completed_items == 1 and len(photos.sent) == 2
    assert not engine._unavailable_streak


async def test_crash_before_still_checkpoint_keeps_receipt(store, tmp_path, monkeypatch):
    engine, photos, job = _setup(store, tmp_path)

    def fail(*args):
        raise sqlite3.OperationalError("simulated failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(store, "queue_live_video", fail)
        await engine.start_job(job)
        await engine.wait_job(job, timeout=5)
    assert store.get_job(job).status == "paused"
    first = store.get_next_runnable_item(job)
    assert first.pending_asset_id and not first.remote_asset_id and first.upload_uncertain
    await engine.start_job(job)
    await engine.wait_job(job, timeout=5)
    assert store.get_job(job).completed_items == 1 and len(photos.sent) == 2
    assert len(photos.lookups) == 3


@pytest.mark.parametrize("video", [False, True])
async def test_lost_response_reconciles_only_missing_component(
    store,
    tmp_path,
    monkeypatch,
    video,
):
    engine, photos, job = _setup(store, tmp_path)
    item = store.get_next_runnable_item(job)
    photos.confirmed.add(item.filename)
    store.update_item_status(
        item.id,
        "in_progress",
        remote_asset_id="a-" + item.filename if video else None,
    )
    assert store.recover_interrupted_jobs() == 1

    async def find(name, size, sha256):
        assert name == (Path(item.companion_path).name if video else item.filename)
        assert size == (128 if video else 64)
        assert sha256 == hashlib.sha256(bytes(size)).hexdigest()
        return "a-" + name

    monkeypatch.setattr(engine.backend, "find_uploaded_file", find)
    await engine.start_job(job)
    await engine.wait_job(job, timeout=5)
    final = store.get_item(item.id)
    assert final.status == "completed" and final.remote_asset_id == "a-" + item.filename
    assert final.companion_remote_asset_id == "a-" + Path(item.companion_path).name
    assert list(photos.sent) == ([] if video else [Path(item.companion_path).name])


@pytest.mark.skipif(os.getenv("LLLARGE_STRESS") != "1", reason="Opt-in 7000 live pairs")
async def test_14k_live_components(store, tmp_path):
    engine, photos, job = _setup(store, tmp_path, 7000)
    source = tmp_path / "synthetic"
    original = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in source.iterdir()}
    try:
        await engine.start_job(job)
        await engine.wait_job(job, timeout=600)
        result = store.get_job(job)
        assert result.status == "completed" and result.completed_items == 7000
        assert not result.failed_items
        assert len(photos.sent) == len(photos.confirmed) == len(original) == 14000
        assert {name: data for name, (data, _) in original.items()} == photos.sent
        after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in source.iterdir()}
        assert after == original
        assert len(photos.lookups) < 14000 and sum(photos.lookups) == 14000
        assert max(photos.lookups) <= confirmations.MAX_BATCH
        print("7000 pairs, 14000 originals unchanged, zero repeats, lookups:", len(photos.lookups))
    finally:
        await engine.shutdown()
        await engine.backend.close()
