"""Resilience tests for TransferEngine: retries, backoff, 2FA pause, quarantine, Range resume."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lllarge.backends.mock import FaultRule, MockFaultInjectionBackend
from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.scanner.discovery import run_download_dry_run, run_upload_dry_run


@pytest.mark.asyncio
async def test_upload_end_to_end_streaming_and_live_photos(
    store: StateStore, sample_iphone_archive: Path
) -> None:
    backend = MockFaultInjectionBackend(authenticated=True)
    events = EventBus()
    engine = TransferEngine(
        store=store,
        backend=backend,
        events=events,
        settings=UserSettings(concurrency=1, prevent_sleep=False),
        base_backoff_sec=0.01,
        health_poll_sec=0.01,
    )

    job, summary = run_upload_dry_run(
        store=store,
        sources=[sample_iphone_archive],
        service="mock",
        settings=UserSettings(live_photo_mode="pair"),
    )
    assert summary.to_transfer_count == 4

    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=10.0)

    final_job = store.get_job(job.id)
    assert final_job is not None
    assert final_job.status == "completed"
    assert final_job.completed_items == 4
    assert final_job.failed_items == 0
    assert len(backend.uploaded_pairs) == 1
    assert backend.max_chunk_seen <= 64 * 1024  # verified chunked streaming!

    # Second run of the same folder must skip everything via Level 2 SQLite dedup!
    _, summary2 = run_upload_dry_run(
        store=store,
        sources=[sample_iphone_archive],
        service="mock",
        settings=UserSettings(live_photo_mode="pair"),
    )
    assert summary2.to_transfer_count == 0
    assert summary2.local_db_duplicate_count == 4


@pytest.mark.asyncio
async def test_transient_network_and_rate_limit_auto_recovery(
    store: StateStore, tmp_path: Path
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "net_flaky.jpg").write_bytes(b"A" * 2048)
    (src / "rate_limited.jpg").write_bytes(b"B" * 2048)

    backend = MockFaultInjectionBackend(authenticated=True)
    backend.add_fault(
        "net_flaky.jpg",
        FaultRule(error_type="transient", times=2, http_status=504, message="Gateway timeout"),
    )
    backend.add_fault(
        "rate_limited.jpg",
        FaultRule(error_type="rate_limit", times=1, retry_after=0.02, message="HTTP 429"),
    )

    engine = TransferEngine(
        store=store,
        backend=backend,
        events=EventBus(),
        settings=UserSettings(concurrency=1, prevent_sleep=False),
        max_retries=5,
        base_backoff_sec=0.01,
        max_backoff_sec=0.05,
        health_poll_sec=0.01,
    )

    job, _ = run_upload_dry_run(
        store=store, sources=[src], service="mock", settings=UserSettings()
    )
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=10.0)

    final_job = store.get_job(job.id)
    assert final_job is not None
    assert final_job.status == "completed"
    assert final_job.completed_items == 2
    assert final_job.failed_items == 0

    items = store.list_items(job.id, tab="queue").items
    flaky = next(i for i in items if i.filename == "net_flaky.jpg")
    attempts = store.list_attempts(flaky.id)
    assert len(attempts) == 3  # 2 transient failures + 1 success
    assert attempts[0].error_class == "transient_network"
    assert attempts[-1].error_class == "none"


@pytest.mark.asyncio
async def test_permanent_error_quarantined_without_stopping_queue(
    store: StateStore, tmp_path: Path
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "01_corrupt.heic").write_bytes(b"corrupt")
    (src / "02_good.heic").write_bytes(b"good-data")

    backend = MockFaultInjectionBackend(authenticated=True)
    backend.add_fault(
        "01_corrupt.heic",
        FaultRule(error_type="permanent", times=1, http_status=400, message="Invalid HEIC header"),
    )

    engine = TransferEngine(
        store=store,
        backend=backend,
        events=EventBus(),
        settings=UserSettings(concurrency=1, prevent_sleep=False),
        base_backoff_sec=0.01,
    )

    job, _ = run_upload_dry_run(
        store=store, sources=[src], service="mock", settings=UserSettings()
    )
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=10.0)

    final = store.get_job(job.id)
    assert final is not None
    assert final.status == "completed"
    assert final.completed_items == 1
    assert final.failed_items == 1

    quarantined = store.list_items(job.id, tab="quarantine").items
    assert len(quarantined) == 1
    assert quarantined[0].filename == "01_corrupt.heic"
    assert quarantined[0].last_error_user_message is not None
    assert "Invalid HEIC header" in (quarantined[0].last_error_message or "")

    # Now retry failed item (fault already consumed, so it succeeds!)
    requeued = await engine.retry_failed(job.id)
    assert requeued == 1
    await engine.wait_job(job.id, timeout=10.0)
    final2 = store.get_job(job.id)
    assert final2 is not None
    assert final2.completed_items == 2
    assert final2.failed_items == 0


@pytest.mark.asyncio
async def test_auth_expired_pauses_job_and_resumes_after_2fa(
    store: StateStore, tmp_path: Path
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "01_ok.jpg").write_bytes(b"first")
    (src / "02_triggers_401.jpg").write_bytes(b"second")
    (src / "03_after.jpg").write_bytes(b"third")

    backend = MockFaultInjectionBackend(authenticated=True)
    backend.add_fault(
        "02_triggers_401.jpg",
        FaultRule(error_type="auth_expired", times=1, message="PCS cookie expired"),
    )

    engine = TransferEngine(
        store=store,
        backend=backend,
        events=EventBus(),
        settings=UserSettings(concurrency=1, prevent_sleep=False),
        base_backoff_sec=0.01,
    )

    job, _ = run_upload_dry_run(
        store=store, sources=[src], service="mock", settings=UserSettings()
    )
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=10.0)

    paused_job = store.get_job(job.id)
    assert paused_job is not None
    assert paused_job.status == "paused_auth"
    assert paused_job.completed_items == 1
    assert paused_job.queued_items == 2

    # User enters 6-digit 2FA code -> jobs auto-resume!
    await backend.submit_2fa_code("482917")
    resumed = await engine.resume_paused_auth_jobs()
    assert resumed == [job.id]
    await engine.wait_job(job.id, timeout=10.0)

    done_job = store.get_job(job.id)
    assert done_job is not None
    assert done_job.status == "completed"
    assert done_job.completed_items == 3
    assert backend.upload_calls.count("01_ok.jpg") == 1  # never re-uploaded!


@pytest.mark.asyncio
async def test_download_with_partial_interruption_range_resume_and_mtime(
    store: StateStore, tmp_path: Path
) -> None:
    payload = bytes(range(256)) * 512  # 128 KB deterministic binary
    backend = MockFaultInjectionBackend(authenticated=True)
    asset = backend.seed_remote_asset(
        asset_id="dl-1",
        filename="2023_08_27_video.mov",
        payload=payload,
        created_at="2023-08-27T11:57:00Z",
        media_type="video",
    )
    store.upsert_remote_assets("mock", [asset])
    # First attempt writes 1024 bytes to .lllarge.part and drops connection!
    backend.add_fault(
        "dl-1",
        FaultRule(error_type="partial_download", times=1, partial_bytes=1024),
    )

    dest_dir = tmp_path / "export"
    engine = TransferEngine(
        store=store,
        backend=backend,
        events=EventBus(),
        settings=UserSettings(concurrency=1, prevent_sleep=False),
        base_backoff_sec=0.01,
        health_poll_sec=0.01,
    )

    job, _ = run_download_dry_run(
        store=store,
        service="mock",
        target_dir=dest_dir,
        settings=UserSettings(),
    )
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=10.0)

    final_job = store.get_job(job.id)
    assert final_job is not None
    assert final_job.status == "completed"
    assert final_job.completed_items == 1

    # Verify Range resume happened (offset 0 first, then offset 1024!)
    assert backend.download_calls == [("dl-1", 0), ("dl-1", 1024)]

    # Verify exact bytes, no leftover .part file, and restored mtime!
    out_file = dest_dir / "2023_08_27_video.mov"
    assert out_file.exists()
    assert not (dest_dir / "2023_08_27_video.mov.lllarge.part").exists()
    assert out_file.read_bytes() == payload

    restored_mtime = datetime.fromtimestamp(out_file.stat().st_mtime, tz=UTC)
    assert restored_mtime.strftime("%Y-%m-%dT%H:%M:%S") == "2023-08-27T11:57:00"


@pytest.mark.asyncio
async def test_concurrent_worker_pool_processes_all_items_once(
    store: StateStore, tmp_path: Path
) -> None:
    src = tmp_path / "batch"
    src.mkdir()
    for i in range(10):
        (src / f"img_{i:02d}.jpg").write_bytes(f"payload-{i}".encode() * 100)

    backend = MockFaultInjectionBackend(authenticated=True, transfer_delay=0.005)
    engine = TransferEngine(
        store=store,
        backend=backend,
        events=EventBus(),
        settings=UserSettings(concurrency=3, prevent_sleep=False),
    )

    job, _ = run_upload_dry_run(
        store=store, sources=[src], service="mock", settings=UserSettings(concurrency=3)
    )
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=10.0)

    done = store.get_job(job.id)
    assert done is not None
    assert done.status == "completed"
    assert done.completed_items == 10
    assert len(backend.upload_calls) == 10


@pytest.mark.asyncio
async def test_pause_cancel_max_retries_and_event_bus(
    store: StateStore, tmp_path: Path
) -> None:
    # Verify EventBus subscribe/publish/overflow
    bus = EventBus(max_queue=2)
    gen = bus.subscribe()
    bus.publish("a", {"n": 1})
    bus.publish("b", {"n": 2})
    bus.publish("c", {"n": 3})  # triggers ring-drop without blocking
    first = await asyncio.wait_for(anext(gen), timeout=2.0)
    assert "event: b" in first  # oldest ('a') dropped due to max_queue=2
    await gen.aclose()

    # Max retries exhausted -> quarantined
    src = tmp_path / "always_fail"
    src.mkdir()
    (src / "bad_net.jpg").write_bytes(b"12345")
    backend = MockFaultInjectionBackend(authenticated=True)
    backend.add_fault(
        "bad_net.jpg",
        FaultRule(error_type="transient", times=10, http_status=503, message="Down"),
    )
    engine = TransferEngine(
        store=store,
        backend=backend,
        events=bus,
        settings=UserSettings(concurrency=1, prevent_sleep=False),
        max_retries=2,
        base_backoff_sec=0.01,
        health_poll_sec=0.01,
    )
    job, _ = run_upload_dry_run(
        store=store, sources=[src], service="mock", settings=UserSettings()
    )
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=10.0)
    done = store.get_job(job.id)
    assert done is not None and done.failed_items == 1

    # Pause & Cancel on a slow multi-file job
    slow_dir = tmp_path / "slow"
    slow_dir.mkdir()
    for i in range(6):
        (slow_dir / f"s_{i}.jpg").write_bytes(b"Z" * 1024)
    slow_be = MockFaultInjectionBackend(authenticated=True, transfer_delay=0.05)
    slow_eng = TransferEngine(
        store=store,
        backend=slow_be,
        events=bus,
        settings=UserSettings(concurrency=1, prevent_sleep=False),
    )
    j2, _ = run_upload_dry_run(
        store=store, sources=[slow_dir], service="mock", settings=UserSettings()
    )
    await slow_eng.start_job(j2.id)
    await slow_eng.pause_job(j2.id)
    assert store.get_job(j2.id).status == "paused"  # type: ignore[union-attr]
    await slow_eng.cancel_job(j2.id)
    assert store.get_job(j2.id).status == "cancelled"  # type: ignore[union-attr]
