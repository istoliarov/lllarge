"""Deterministic throughput samples and isolated concurrent mock transfers."""

import asyncio
import time

import pytest

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import UserSettings
from lllarge.engine import adaptive
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.errors import RateLimitError
from lllarge.scanner.discovery import run_upload_dry_run


@pytest.fixture
def control(monkeypatch):
    monkeypatch.setattr(adaptive, "memory_pressure", lambda: False)
    return adaptive.AdaptiveLimit(0)


def test_growth_plateau_and_reprobe(control):
    assert control.limit == 2
    for t, volume, expected in [(3, 100, 3), (6, 130, 4), (9, 132, 3), (12, 130, 3)]:
        control.record(volume)
        control.sample(t)
        assert control.limit == expected
    control.record(1300)
    control.sample(42)
    assert control.limit == 4
    for i in range(1, 6):
        control.record(130 * 2**i)
        control.sample(42 + 3*i)
    assert control.limit == adaptive.MAX_PARALLEL


def test_recovery_speed_cap_and_pressure(control, monkeypatch):
    control.record(3 * 1024**2)
    control.sample(3, speed_mib=1)
    assert control.limit == 2
    control.reduce(4, throttled=True, cooldown=15)
    for t in (7, 10, 13, 16):
        control.record(500)
        control.sample(t)
        assert control.limit == 1
    control.record(500)
    control.sample(19)
    assert control.limit == 2
    monkeypatch.setattr(adaptive, "memory_pressure", lambda: True)
    control.record(1500)
    control.sample(22)
    assert control.limit == 1


async def test_global_auto_budget_and_live_manual_change(tmp_path, store):
    gate = asyncio.Event()
    calls = []
    backend = MockFaultInjectionBackend()
    original = backend.upload_file

    async def blocked(path, **kw):
        calls.append(path)
        await gate.wait()
        return await original(path, **kw)

    backend.upload_file = blocked
    settings = UserSettings(prevent_sleep=False)
    engine = TransferEngine(store=store, backend=backend, events=EventBus(), settings=settings)
    jobs = []
    for folder in ("a", "b"):
        root = tmp_path / folder
        root.mkdir()
        for i in range(5):
            (root / f"{i}.jpg").write_bytes(bytes([i]))
        job, _ = run_upload_dry_run(
            store=store, sources=[root], service="mock", settings=settings
        )
        jobs.append(job.id)
        await engine.start_job(job.id)
    try:
        async with asyncio.timeout(2):
            while len(calls) < 2:
                await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert len(calls) == 2
            engine.update_settings(UserSettings(concurrency=3, prevent_sleep=False))
            while len(calls) < 6:
                await asyncio.sleep(0)
            engine.update_settings(settings)
            assert engine.get_runtime_stats(jobs[0])["transfer_limit"] == 2
    finally:
        gate.set()
        for jid in jobs:
            await engine.wait_job(jid, timeout=5)
    assert len(set(calls)) == len(calls) == 10
    assert engine._inflight == 0


@pytest.mark.parametrize("status", [421, 429])
async def test_retry_after_blocks_new_work_even_on_last_attempt(store, tmp_path, status):
    backend = MockFaultInjectionBackend()
    settings = UserSettings(prevent_sleep=False)
    engine = TransferEngine(
        store=store, backend=backend, settings=settings, events=EventBus(), max_retries=1
    )
    original = backend.upload_file
    times = []

    async def throttled(path, **kw):
        times.append(time.monotonic())
        if len(times) == 1:
            raise RateLimitError("slow down", http_status=status, retry_after=0.05)
        return await original(path, **kw)

    backend.upload_file = throttled
    paths = [tmp_path / f"test{i}.jpg" for i in range(4)]
    for i, path in enumerate(paths):
        path.write_bytes(bytes([i]))
    job, _ = run_upload_dry_run(store=store, sources=paths, service="mock", settings=settings)
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    # The second transfer had already been admitted before the throttle.
    assert len(times) == 4 and times[2] - times[0] >= 0.05
    assert store.get_job(job.id).failed_items == 1
    assert engine._adaptive.limit == 1


async def test_throttle_survives_restart(tmp_path):
    from lllarge.db.store import StateStore

    db_path = tmp_path / "mock.sqlite"
    backend = MockFaultInjectionBackend()
    settings = UserSettings(prevent_sleep=False)

    async def throttled(*args, **kwargs):
        raise RateLimitError("wait", http_status=429, retry_after=300)

    backend.upload_file = throttled
    source = tmp_path / "demo.jpg"
    source.write_bytes(b"demo")
    store = StateStore(db_path)
    try:
        job, _ = run_upload_dry_run(
            store=store, sources=[source], service="mock", settings=settings
        )
        engine = TransferEngine(store=store, backend=backend, settings=settings, events=EventBus())
        await engine.start_job(job.id)
        async with asyncio.timeout(3):
            while engine._rate_limited_until == 0:
                await asyncio.sleep(0)
        await engine.pause_all()
    finally:
        store.close()
    reopened = StateStore(db_path)
    try:
        fresh = TransferEngine(
            store=reopened, backend=backend, settings=settings, events=EventBus()
        )
        assert 290 < fresh._rate_limited_until - time.monotonic() <= 300
        assert fresh._adaptive.limit == 1
    finally:
        reopened.close()


async def test_unexpected_worker_exit_does_not_complete_job(store, tmp_path, monkeypatch):
    source = tmp_path / "synthetic.jpg"
    source.write_bytes(b"synthetic")
    settings = UserSettings(prevent_sleep=False)
    job, _ = run_upload_dry_run(store=store, sources=[source], service="mock", settings=settings)
    engine = TransferEngine(
        store=store, backend=MockFaultInjectionBackend(), settings=settings, events=EventBus()
    )

    async def interrupted(*args):
        raise RuntimeError("synthetic checkpoint failure")

    monkeypatch.setattr(engine, "_transfer_single_item", interrupted)
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    assert store.get_job(job.id).status == "paused"
    assert store.get_next_runnable_item(job.id).upload_uncertain
    assert engine._inflight == 0
