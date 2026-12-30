"""Synthetic transfer measurements. No network, personal data or wall-clock assertions."""

import pytest

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import UserSettings
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.errors import TransientNetworkError
from lllarge.journal import Journal
from lllarge.scanner.discovery import run_upload_dry_run


@pytest.mark.parametrize(("attempts", "repeated"), [([0], 0), ([300], 300), ([600, 0, 100], 700)])
async def test_only_retransmitted_bytes_count(store, app_paths, tmp_path, attempts, repeated):
    source = tmp_path / "synthetic.jpg"
    source.write_bytes(b"a" * 1024)
    settings = UserSettings(concurrency=1, prevent_sleep=False)
    job, _ = run_upload_dry_run(
        store=store,
        sources=[source],
        service="mock",
        settings=settings,
    )
    journal = Journal(app_paths, store, demo=True, recovered=0)
    backend = MockFaultInjectionBackend(authenticated=True)
    send = backend.upload_file
    engine = TransferEngine(
        store=store,
        backend=backend,
        settings=settings,
        events=EventBus(observer=journal.observe),
        base_backoff_sec=0.01,
        max_retries=5,
    )
    faults = iter(attempts)

    async def interrupt(path, *, on_progress):
        partial = next(faults, None)
        if partial is None:
            return await send(path, on_progress=on_progress)
        if partial:
            on_progress(partial, 1024)
        raise TransientNetworkError("synthetic")

    backend.upload_file = interrupt
    try:
        await engine.start_job(job.id)
        await engine.wait_job(job.id, timeout=5)
        assert store.get_job(job.id).completed_items == 1
        assert journal.snapshot()["retried_bytes"] == repeated
        assert not engine._sent_ranges[job.id]
    finally:
        await engine.shutdown()
        await backend.close()


def test_success_timings_exclude_timeout_and_deferred(store, app_paths):
    journal = Journal(app_paths, store, demo=True, recovered=0)
    for outcome, seconds in (
        ("confirmed", 1),
        ("confirmed", 2.5),
        ("timeout", 60),
        ("deferred", 45),
        ("failed", 3),
        ("private", 1),
        ("confirmed", -1),
    ):
        journal.observe("confirmation_result", {"outcome": outcome, "seconds": seconds})
    assert journal.snapshot()["confirmation_attempts"] == {
        "confirmed": 2,
        "failed": 1,
        "deferred": 1,
        "timeout": 1,
        "mean_ms": 1750,
        "max_ms": 2500,
    }
