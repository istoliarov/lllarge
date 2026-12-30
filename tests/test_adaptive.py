"""Deterministic throughput samples and isolated concurrent mock transfers."""

import asyncio
import time

import pytest

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import UserSettings
from lllarge.engine import adaptive
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.errors import RateLimitError, RequestDeferred, ServiceUnavailableError
from lllarge.journal import Journal
from lllarge.scanner.discovery import run_upload_dry_run


@pytest.fixture
def control(monkeypatch):
    monkeypatch.setattr(adaptive, "memory_pressure", lambda: False)
    return adaptive.AdaptiveLimit(0)


def test_growth_plateau_and_reprobe(control):
    assert control.limit == 2
    for t, volume, expected in [
        (3, 30, 2),
        (9, 60, 2),
        (10, 10, 2),
        (20, 130, 2),
        (30, 150, 3),
        (40, 152, 3),
        (50, 150, 2),
        (60, 180, 2),
        (70, 200, 2),
        (80, 240, 2),
        (90, 280, 3),
    ]:
        control.confirmed(volume)
        control.sample(t)
        assert control.limit == expected
    for i in range(1, 8):
        control.confirmed(280 * 2**i)
        control.sample(90 + 10 * i)
    assert control.limit == adaptive.MAX_PARALLEL


def test_single_weak_window_does_not_cancel_probe_or_lower_limit(control):
    for t, volume, expected in [
        (10, 100, 2),
        (20, 120, 2),
        (30, 160, 3),
        (40, 50, 3),
        (50, 200, 3),
        (60, 250, 4),
        (70, 100, 4),
        (80, 300, 4),
        (90, 120, 4),
        (100, 125, 3),
    ]:
        control.confirmed(volume)
        control.sample(t)
        assert control.limit == expected


def test_healthy_floor_and_recovery_even_when_bandwidth_is_capped(control):
    for i, volume in enumerate([100, 90, 90, 40, 40, 10, 10, 0, 100, 90, 90], 1):
        control.confirmed(volume)
        control.sample(i * 10)
        assert control.limit >= 2
    assert control.limit == 2
    control.reduce(111, cooldown=12)
    control.record(20 * 1024**2)
    control.sample(122, 1)
    assert control.limit == 1
    control.sample(123, 1)
    assert control.limit == 2
    control.record(10 * 1024**2)
    control.sample(133, 1)
    assert control.limit == 2


def test_recovery_speed_cap_and_pressure(control, monkeypatch):
    control.record(10 * 1024**2)
    control.sample(10, speed_mib=1)
    assert control.limit == 2
    control.reduce(11, throttled=True, cooldown=15)
    for t in (14, 17, 21, 25):
        control.record(500)
        control.sample(t)
        assert control.limit == 1
    control.sample(26)
    assert control.limit == 2
    for i in range(1, 4):
        control.confirmed(500 * i)
        control.sample(26 + i * 10)
    assert control.limit == 3
    monkeypatch.setattr(adaptive, "memory_pressure", lambda: True)
    control.record(1500)
    control.sample(66)
    assert control.limit == 2


def test_503_recovery_limits_growth_for_five_minutes(control):
    control.reduce(0, http=503, throttled=True, cooldown=15)
    control.sample(15)
    assert control.limit == 2
    for now in range(25, 156, 10):
        control.confirmed(100 * 2 ** (now // 10))
        control.sample(now)
        assert control.limit == (2 if now < 75 else 3)
    control.reduce(160, http=503, throttled=True, cooldown=15)
    control.sample(175)
    control.record(1000)
    control.sample(220)
    assert control.limit == 2 and control.cautious_until == 460
    assert control.hold_until == 460


@pytest.mark.parametrize("rate,expected", [(100, 2), (107, 2), (108, 3), (120, 3)])
def test_flat_rate_probes_third_slot_and_compares_full_window(control, rate, expected):
    control.reduce(0, http=503, throttled=True, cooldown=15)
    control.sample(15)
    for t in range(25, 76, 10):
        control.confirmed(100)
        control.sample(t)
    assert control.limit == 3
    for t in (85, 95, 105):
        control.confirmed(rate, started_at=75)
        control.sample(t)
        assert control.limit == (3 if t < 105 else expected)


def test_trial_does_not_reward_old_receipts_or_capped_traffic(control):
    for now in range(10, 61, 10):
        control.confirmed(100)
        control.sample(now)
    assert control.limit == 3
    for now in (70, 80, 90):
        control.confirmed(200, started_at=59)
        control.sample(now)
    assert control.limit == 2
    for now in range(100, 261, 10):
        control.record(10 * 1024**2)
        control.confirmed(100)
        control.sample(now, speed_mib=1)
        assert control.limit == 2


def test_repeated_503_at_two_does_not_renew_failed_probe_for_five_minutes(control):
    control.limit = 3
    control.reduce(0, http=503, throttled=True, cooldown=15)
    assert control.hold_until == 300
    control.sample(15)
    control.reduce(90, http=503, throttled=True, cooldown=15)
    assert control.hold_until == 300
    control.sample(105)
    for now in range(115, 305, 10):
        control.confirmed(100)
        control.sample(now)
        assert control.limit == 2
    control.confirmed(100)
    control.sample(305)
    assert control.limit == 3


def test_raw_bytes_and_one_confirmation_spike_cannot_raise_limit(control):
    for i, volume in enumerate([0, 0, 0, 200, 800, 400, 450, 460, 470], 1):
        control.record(100 * 2**i)
        control.confirmed(volume)
        control.sample(i * 10)
        assert control.limit == 2


def test_503_during_first_probe_survives_mode_switch_and_restart(store):
    def build():
        return TransferEngine(
            store=store,
            backend=MockFaultInjectionBackend(),
            settings=UserSettings(),
            events=EventBus(),
        )

    engine = build()
    engine._adaptive.limit = 3
    engine.defer_requests(ServiceUnavailableError("test", retry_after=5))
    assert 295 < engine._adaptive.hold_until - time.monotonic() <= 300
    engine.update_settings(UserSettings(concurrency=3))
    engine.update_settings(UserSettings())
    assert 295 < engine._adaptive.hold_until - time.monotonic() <= 300
    assert 295 < build()._adaptive.hold_until - time.monotonic() <= 300


def test_overlapping_503_do_not_start_second_hold(store):
    engine = TransferEngine(
        store=store,
        backend=MockFaultInjectionBackend(),
        settings=UserSettings(),
        events=EventBus(),
    )
    for _ in range(2):
        engine.defer_requests(ServiceUnavailableError("test", retry_after=5))
    assert store.auto_recovery("mock")[1] == 0


def test_503_post_deadline_probe_is_required_but_needs_no_extra_timer(store, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    engine = TransferEngine(
        store=store,
        backend=MockFaultInjectionBackend(),
        settings=UserSettings(),
        events=EventBus(),
        base_backoff_sec=0,
    )
    engine.defer_requests(ServiceUnavailableError("test", retry_after=20))
    assert engine.service_wait() == 20
    now += 20
    assert engine._effective_limit() == 1
    assert engine._adaptive._probe_after == now
    engine._unavailable_streak = 0  # A successful post-deadline probe.
    engine._adaptive.sample(now)
    assert engine._effective_limit() == 2
    engine.defer_requests(ServiceUnavailableError("test", retry_after=5))
    assert engine._adaptive._probe_after == now + 15
    now += 6
    engine.defer_requests(ServiceUnavailableError("test", retry_after=12))
    assert engine._adaptive._probe_after == now + 22
    engine.defer_requests(RateLimitError("test", retry_after=40))
    assert engine._adaptive._probe_after == now + 50


def test_reduction_journal_reasons_and_no_duplicates(app_paths, store, monkeypatch):
    # A fractional uptime can make adjacent synthetic windows 9.999999999999943 s apart.
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0)
    journal = Journal(app_paths, store, demo=True, recovered=0)
    bus = EventBus(observer=journal.observe)
    engine = TransferEngine(
        store=store,
        backend=MockFaultInjectionBackend(),
        settings=UserSettings(),
        events=bus,
    )
    control = engine._adaptive
    monkeypatch.setattr(adaptive, "memory_pressure", lambda: False)
    start = time.monotonic()
    for i, n in enumerate([100, 130, 160, 200, 240, 240, 240, 90, 90, 130, 160], 1):
        control.confirmed(n)
        control.sample(start + i * 10)
    monkeypatch.setattr(adaptive, "memory_pressure", lambda: True)
    control.sample(start + 120)
    control.reduce(start + 121)
    control.reduce(start + 122)
    control.sample(start + 140)
    engine.defer_requests(RateLimitError("private", retry_after=60))
    control.sample(start + 200)
    engine.defer_requests(ServiceUnavailableError("private", retry_after=120))
    bus.publish("auto_reduced", {"reason": "private", "previous": 2, "limit": 1})
    reloaded = Journal(app_paths, store, demo=True, recovered=0)
    rows = [r for r in reloaded.snapshot()["items"] if r["category"] == "Авто"]
    assert len(rows) == 6
    assert "Код 503" in rows[0]["detail"] and "Код 429" in rows[1]["detail"]
    for row, reason, limits in zip(
        rows,
        [
            "недоступен",
            "частоту",
            "сети",
            "памяти",
            "30%",
            "8%",
        ],
        ["2 → 1", "2 → 1", "2 → 1", "3 → 2", "3 → 2", "4 → 3"],
        strict=True,
    ):
        assert reason in row["message"] and limits in row["detail"]
    assert "private" not in (app_paths.logs_dir / "journal-demo.jsonl").read_text()


async def test_engine_finishes_registration_before_starting_new_file(tmp_path, store, app_paths):
    backend = MockFaultInjectionBackend()
    settings = UserSettings(concurrency=1, prevent_sleep=False)
    journal = Journal(app_paths, store, demo=True, recovered=0)
    engine = TransferEngine(
        store=store,
        backend=backend,
        settings=settings,
        events=EventBus(observer=journal.observe),
        base_backoff_sec=0,
    )
    paths = [tmp_path / f"{n}.jpg" for n in range(4)]
    for i, path in enumerate(paths):
        path.write_bytes(bytes([i]))
    job, _ = run_upload_dry_run(store=store, sources=paths, service="mock", settings=settings)
    original = backend.upload_file
    calls = []

    async def defer_once(path, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            engine.defer_requests(ServiceUnavailableError("mock", retry_after=0.08))
            exc = RequestDeferred("registration")
            exc.registration_saved = True
            raise exc
        return await original(path, **kwargs)

    backend.upload_file = defer_once
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=3)
    assert calls[0] == calls[1] and len(calls) == 5
    assert store.get_job(job.id).completed_items == 4
    (stats,) = journal.snapshot()["upload_limits"]
    assert stats["mode"] == "manual" and stats["limit"] == 1
    assert stats["confirmed_items"] == stats["confirmed_bytes"] == 4
    assert stats["active_ms"] >= 75
    assert all(item.retry_count == 0 for item in store.list_items(job.id).items)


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
        job, _ = run_upload_dry_run(store=store, sources=[root], service="mock", settings=settings)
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
