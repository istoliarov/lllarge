"""Synthetic concurrent transfers, with no external network or user database."""

import asyncio
import time

import pytest

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.engine.progress import TransferProgress
from lllarge.engine.runner import TransferEngine
from lllarge.errors import ServiceUnavailableError
from lllarge.scanner.discovery import run_upload_dry_run


def test_rates_count_only_new_bytes_and_expire():
    progress = TransferProgress(0)
    progress.begin(10, "same.mov", 10000, 0)
    progress.begin(11, "same.mov", 20000, 0)
    assert progress.update(10, 5000, 10000, 4000, 1) == 1000
    assert progress.update(10, 5000, 10000, 4000, 1) == 0
    assert progress.update(11, 3000, 20000, 0, 1) == 3000
    sample = progress.snapshot(2)
    assert sample["speed_bps"] == sample["average_bps"] == 2000
    assert [f["speed_bps"] for f in sample["transfers"]] == [500, 1500]
    assert all(f["speed_bps"] == 0 for f in progress.snapshot(7)["transfers"])
    progress.finish(10)
    progress.begin(10, "same.mov", 10000, 8)
    assert progress.snapshot(8)["transfers"][1]["bytes_done"] == 0


def test_continuous_upload_rate_across_rolling_window_boundary():
    progress = TransferProgress(0)
    progress.begin(1, "stream.mov", 20 * 1024**2, 0)
    for chunk in range(1, 201):
        now = chunk / 16
        progress.update(1, chunk * 65536, 20 * 1024**2, 0, now)
        sample = progress.snapshot(now)
        assert sample["speed_bps"] == sample["average_bps"] == 1024**2
        assert sample["transfers"][0]["speed_bps"] == 1024**2


def test_job_speed_retains_finished_files_and_decays_during_confirmation():
    progress = TransferProgress(0)
    progress.begin(1, "still.heic", 512, 0)
    progress.update(1, 512, 512, 0, 0.5)
    progress.finish(1)
    sample = progress.snapshot(0.5)
    assert not sample["transfers"]
    assert sample["speed_bps"] == sample["average_bps"] == 1024
    # The already uploaded still is part of the visible pair but isn't sent twice.
    progress.begin(1, "pair", 2560, 1)
    progress.update(1, 512, 2560, 512, 1)
    progress.update(1, 2560, 2560, 512, 2)
    progress.update(1, 2560, 2560, 512, 2.1)
    progress.finish(1)
    assert progress.snapshot(5)["speed_bps"] == 512
    assert progress.snapshot(6)["speed_bps"] == 409.6
    assert progress.snapshot(8) == {"transfers": [], "speed_bps": 0, "average_bps": 320}


async def test_paused_outage_timer_survives_restart(tmp_path):
    source = tmp_path / "synthetic.mov"
    source.write_bytes(b"synthetic")
    settings = UserSettings(prevent_sleep=False)
    backend = MockFaultInjectionBackend()
    store = StateStore(tmp_path / "mock.sqlite")
    job, _ = run_upload_dry_run(store=store, sources=[source], settings=settings, service="mock")
    calls = []

    async def unavailable(path, **kw):
        calls.append(path)
        raise ServiceUnavailableError("synthetic", retry_after=600)

    backend.upload_file = unavailable
    try:
        engine = TransferEngine(store=store, backend=backend, settings=settings, events=EventBus())
        await engine.start_job(job.id)
        async with asyncio.timeout(3):
            while not calls:
                await asyncio.sleep(0)
            await engine.pause_all()
        assert store.get_job(job.id).status == "paused"
    finally:
        store.close()
    reopened = StateStore(tmp_path / "mock.sqlite")
    try:
        fresh = TransferEngine(
            store=reopened, backend=backend, settings=settings, events=EventBus(),
        )
        await fresh.start_job(job.id)
        stats = fresh.get_runtime_stats(job.id)
        assert stats["network_state"] == "server_wait" and stats["http_status"] == 503
        assert 590 < stats["retry_in_sec"] <= 600
        await asyncio.wait_for(fresh.pause_all(), 3)
        assert len(calls) == 1
    finally:
        reopened.close()


async def test_parallel_sse_files_have_distinct_ids_and_drain(tmp_path, store):
    paths = []
    for n in (1, 2):
        source = tmp_path / str(n) / "same.mov"
        source.parent.mkdir()
        source.write_bytes(bytes([n]) * 100)
        paths.append(source)
    settings = UserSettings(concurrency=2, prevent_sleep=False)
    job, _ = run_upload_dry_run(store=store, sources=paths, settings=settings, service="mock")
    backend = MockFaultInjectionBackend()
    send = backend.upload_file
    gates = {n: asyncio.Event() for n in (1, 2)}
    snapshots = asyncio.Queue()

    def observe(kind, data):
        if kind == "job_runtime":
            snapshots.put_nowait(data["runtime"])

    async def blocked(path, *, on_progress):
        key = int(path.parent.name)
        await asyncio.to_thread(on_progress, key * 30, 100)
        await gates[key].wait()
        return await send(path, on_progress=on_progress)

    backend.upload_file = blocked
    engine = TransferEngine(store=store, backend=backend, settings=settings,
                            events=EventBus(observer=observe))
    await engine.start_job(job.id)
    try:
        async with asyncio.timeout(6):
            while True:
                runtime = await snapshots.get()
                transfers = runtime["transfers"]
                if sorted(t["bytes_done"] for t in transfers) == [30, 60]:
                    break
            assert len({row["item_id"] for row in transfers}) == 2
            assert all(row["speed_bps"] > 0 for row in transfers)
            assert runtime["speed_bps"] > max(row["speed_bps"] for row in transfers)
            remaining = next(t for t in transfers if t["bytes_done"] == 60)
            gates[1].set()
            while len(active := (await snapshots.get())["transfers"]) != 1:
                pass
            assert active[0]["item_id"] == remaining["item_id"]
            assert active[0]["bytes_done"] == 60
    finally:
        for gate in gates.values():
            gate.set()
        await engine.wait_job(job.id, timeout=5)
    assert store.get_job(job.id).completed_items == 2
    assert not engine.get_runtime_stats(job.id).get("transfers")


@pytest.mark.parametrize("concurrency", [3, "auto"])
async def test_service_pause_then_single_probe_across_jobs(store, tmp_path, concurrency):
    backend = MockFaultInjectionBackend()
    send = backend.upload_file
    settings = UserSettings(concurrency=concurrency, prevent_sleep=False)
    engine = TransferEngine(store=store, backend=backend, settings=settings,
                            events=EventBus(), base_backoff_sec=0.005)
    jobs = []
    for group, count in (("first", 1), ("second", 4)):
        folder = tmp_path / group
        folder.mkdir()
        for i in range(count):
            (folder / f"{group}-{i}.jpg").write_bytes(bytes([i]))
        job, _ = run_upload_dry_run(
            store=store, sources=[folder], settings=settings, service="mock"
        )
        jobs.append(job.id)

    attempts = []
    release = asyncio.Event()
    probe = asyncio.Event()

    async def outage(path, **kw):
        attempts.append(time.monotonic())
        if len(attempts) == 1:
            raise ServiceUnavailableError("synthetic", retry_after=0.25)
        probe.set()
        await release.wait()
        return await send(path, **kw)

    backend.upload_file = outage
    await engine.start_job(jobs[0])
    try:
        async with asyncio.timeout(5):
            while not attempts:
                await asyncio.sleep(0)
            await engine.start_job(jobs[1])
            assert store.transfer_throttle("mock")[1] == 503
            for job_id in jobs:
                stats = engine.get_runtime_stats(job_id)
                assert stats["network_state"] == "server_wait"
                assert stats["retry_in_sec"] > 0 and stats["http_status"] == 503
            await probe.wait()
            await asyncio.sleep(0.03)
            assert len(attempts) == 2 and attempts[1] - attempts[0] >= 0.245
            assert engine.get_runtime_stats(jobs[1])["network_state"] == "recovering"
    finally:
        release.set()
        for job_id in jobs:
            await engine.wait_job(job_id, timeout=5)
    assert not engine._unavailable_streak
    assert len(backend.upload_calls) == len(set(backend.upload_calls)) == 5


async def test_repeated_outages_back_off_across_different_files(tmp_path, store, monkeypatch):
    backend = MockFaultInjectionBackend()
    settings = UserSettings(concurrency=1, prevent_sleep=False)
    engine = TransferEngine(store=store, backend=backend, settings=settings,
                            events=EventBus(), base_backoff_sec=0.01)
    send = backend.upload_file
    delays = []
    attempts = []

    async def outage(path, **kw):
        if len(attempts) < 3:
            attempts.append(path.name)
            raise ServiceUnavailableError("synthetic")
        return await send(path, **kw)

    def backoff(attempt):
        delays.append(attempt)
        return 0.01

    monkeypatch.setattr(engine, "_compute_backoff", backoff)
    backend.upload_file = outage
    paths = [tmp_path / f"{i}.jpg" for i in range(4)]
    for i, path in enumerate(paths):
        path.write_bytes(bytes([i]))
    job, _ = run_upload_dry_run(store=store, sources=paths, settings=settings, service="mock")
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    assert len(set(attempts)) == 3 and delays == [1, 2, 3]
    assert store.get_job(job.id).completed_items == 4
