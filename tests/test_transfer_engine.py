"""Resilience tests for TransferEngine: retries, backoff, 2FA pause, quarantine, Range resume."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lllarge.backends.base import UploadResult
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

    job, _ = run_upload_dry_run(store=store, sources=[src], service="mock", settings=UserSettings())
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

    job, _ = run_upload_dry_run(store=store, sources=[src], service="mock", settings=UserSettings())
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

    job, _ = run_upload_dry_run(store=store, sources=[src], service="mock", settings=UserSettings())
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
        filename="2024_02_20_video.mov",
        payload=payload,
        created_at="2024-02-20T14:30:00Z",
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
    out_file = dest_dir / "2024_02_20_video.mov"
    assert out_file.exists()
    assert not (dest_dir / "2024_02_20_video.mov.lllarge.part").exists()
    assert out_file.read_bytes() == payload

    restored_mtime = datetime.fromtimestamp(out_file.stat().st_mtime, tz=UTC)
    assert restored_mtime.strftime("%Y-%m-%dT%H:%M:%S") == "2024-02-20T14:30:00"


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
async def test_pause_cancel_max_retries_and_event_bus(store: StateStore, tmp_path: Path) -> None:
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
    job, _ = run_upload_dry_run(store=store, sources=[src], service="mock", settings=UserSettings())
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


async def test_download_conflicts_preserve_all_originals(store: StateStore, tmp_path: Path):
    be = MockFaultInjectionBackend()
    dest = tmp_path / "downloads"
    dest.mkdir()
    (dest / "img.jpg").write_bytes(b"old")
    (dest / "a.mov.lllarge.part").write_bytes(b"unrelated partial")
    names = ["img.jpg", "IMG.jpg", "img.jpg", "a.mov", "../outside.jpg", r"..\other.jpg"]
    assets = [
        be.seed_remote_asset(asset_id=str(i), filename=name, payload=b"x" * (i + 1))
        for i, name in enumerate(names)
    ]
    store.upsert_remote_assets("mock", assets)
    settings = UserSettings(concurrency=3, prevent_sleep=False)
    job, summary = run_download_dry_run(
        store=store, service="mock", target_dir=dest, settings=settings
    )
    assert summary.to_transfer_count == len(assets)
    engine = TransferEngine(store=store, backend=be, events=EventBus(), settings=settings)
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    assert (dest / "img.jpg").read_bytes() == b"old"
    assert (dest / "a.mov.lllarge.part").read_bytes() == b"unrelated partial"
    for item in store.list_items(job.id).items:
        assert item.status == "completed"
        target = Path(item.primary_path)
        assert target.resolve().parent == dest
        assert target.read_bytes() == be.remote_payloads[item.remote_asset_id]


async def test_file_created_after_planning_is_not_overwritten(store: StateStore, tmp_path: Path):
    be = MockFaultInjectionBackend()
    asset = be.seed_remote_asset(asset_id="1", filename="a.jpg", payload=b"new")
    store.upsert_remote_assets("mock", [asset])
    settings = UserSettings(prevent_sleep=False)
    job, _ = run_download_dry_run(
        store=store, service="mock", target_dir=tmp_path, settings=settings
    )
    (tmp_path / "a.jpg").write_bytes(b"old")
    engine = TransferEngine(store=store, backend=be, events=EventBus(), settings=settings)
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    assert (tmp_path / "a.jpg").read_bytes() == b"old"
    assert store.get_job(job.id).failed_items == 1


@pytest.mark.parametrize(
    "result",
    [
        UploadResult(remote_asset_id="remote", verified=False),
        UploadResult(remote_asset_id="", verified=True),
        UploadResult(remote_asset_id="remote", remote_size_bytes=1),
    ],
)
async def test_unconfirmed_upload_cannot_poison_dedup(
    store: StateStore, tmp_path: Path, result: UploadResult
):
    class UnconfirmedBackend(MockFaultInjectionBackend):
        async def upload_file(self, source_path, *, on_progress=None):
            return result

    source = tmp_path / "img.jpg"
    source.write_bytes(b"data")
    settings = UserSettings(prevent_sleep=False)
    job, _ = run_upload_dry_run(store=store, service="mock", sources=[source], settings=settings)
    engine = TransferEngine(
        store=store, backend=UnconfirmedBackend(), events=EventBus(), settings=settings
    )
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    assert store.get_job(job.id).failed_items == 1
    _, again = run_upload_dry_run(store=store, service="mock", sources=[source], settings=settings)
    assert again.to_transfer_count == 1


async def test_cancel_drains_only_its_own_workers(store: StateStore, tmp_path: Path):
    ready, release = asyncio.Event(), asyncio.Event()
    claimed = []

    class BlockingBackend(MockFaultInjectionBackend):
        async def upload_file(self, source_path, *, on_progress=None):
            claimed.append(source_path.name)
            if len(claimed) == 4:
                ready.set()
            await release.wait()
            return await super().upload_file(source_path, on_progress=on_progress)

    settings = UserSettings(concurrency=2, prevent_sleep=False)
    engine = TransferEngine(
        store=store, backend=BlockingBackend(), events=EventBus(), settings=settings
    )
    assert engine._compute_backoff(1, 600) == 600
    jobs = []
    for prefix in ("first", "second"):
        folder = tmp_path / prefix
        folder.mkdir()
        for index in range(3):
            (folder / f"{prefix}{index}.jpg").write_bytes(bytes([index]))
        job, _ = run_upload_dry_run(
            store=store, service="mock", sources=[folder], settings=settings
        )
        jobs.append(job.id)
        await engine.start_job(job.id)
    await asyncio.wait_for(ready.wait(), timeout=3)
    cancel = asyncio.create_task(engine.cancel_job(jobs[0]))
    await asyncio.sleep(0)
    release.set()
    await cancel
    await engine.wait_job(jobs[1], timeout=3)
    assert store.get_job(jobs[0]).status == "cancelled"
    assert store.get_job(jobs[0]).completed_items == 2
    assert store.get_job(jobs[1]).completed_items == 3
    assert len(claimed) == len(set(claimed)) == 5


async def test_download_rejects_corrupt_bytes_and_foreign_partial(
    store: StateStore, tmp_path: Path
):
    be = MockFaultInjectionBackend()
    assets = [
        be.seed_remote_asset(asset_id=n, filename=n, payload=b"good")
        for n in ("wrong.jpg", "other.jpg")
    ]
    store.upsert_remote_assets("mock", assets)
    be.remote_payloads["wrong.jpg"] = b"oops"
    settings = UserSettings(prevent_sleep=False)
    job, _ = run_download_dry_run(
        store=store, service="mock", target_dir=tmp_path, settings=settings
    )
    part = tmp_path / "other.jpg.lllarge.part"
    part.write_bytes(b"prefix")
    engine = TransferEngine(
        store=store, backend=be, events=EventBus(), settings=settings, max_retries=1
    )
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=3)
    assert store.get_job(job.id).failed_items == 2
    assert part.read_bytes() == b"prefix"
    assert not (tmp_path / "other.jpg").exists()
    assert not (tmp_path / "wrong.jpg").exists()


async def test_progress_coalesced_without_losing_bytes(store, tmp_path, monkeypatch):
    from types import SimpleNamespace

    source = tmp_path / "synthetic.mov"
    source.write_bytes(b"x" * 10000)
    job, _ = run_upload_dry_run(
        store=store, sources=[source], service="mock", settings=UserSettings()
    )
    progress = []

    class FastUpload(MockFaultInjectionBackend):
        async def upload_file(self, path, *, on_progress):
            for done in range(10001):
                on_progress(done, 10000)
            on_progress(10000, 10000)  # backend confirmation repeats the final count
            return UploadResult(remote_asset_id="mock", remote_size_bytes=10000)

    def observe(kind, data):
        if kind == "item_progress":
            progress.append(data["bytes_done"])

    clock = SimpleNamespace(monotonic=lambda: 1.0, time=lambda: 1.0)
    monkeypatch.setattr("lllarge.engine.runner.time", clock)
    monkeypatch.setattr("lllarge.engine.attempt.time", clock)
    engine = TransferEngine(
        store=store,
        backend=FastUpload(),
        events=EventBus(observer=observe),
        settings=UserSettings(prevent_sleep=False),
    )
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    assert store.get_job(job.id).completed_items == 1
    assert progress == [0, 10000]
    assert engine._adaptive._bytes == 10000


async def test_worker_progress_wakes_subscriber():
    bus = EventBus()
    stream = bus.subscribe()
    pending = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    await asyncio.to_thread(bus.publish, "item_progress", {"bytes_done": 123})
    assert "123" in await asyncio.wait_for(pending, timeout=2)
    await stream.aclose()


def _synthetic_engine(store, backend):
    return TransferEngine(
        store=store,
        backend=backend,
        events=EventBus(),
        settings=UserSettings(concurrency=1, prevent_sleep=False),
        base_backoff_sec=0.01,
        health_poll_sec=0.01,
    )


@pytest.mark.parametrize("video_pending", [True, False])
async def test_recover_either_half_of_live_pair(store, tmp_path, video_pending):
    still, movie = tmp_path / "pair.heic", tmp_path / "pair.mov"
    still.write_bytes(b"test still")
    movie.write_bytes(b"test movie")
    backend = MockFaultInjectionBackend(authenticated=True)
    job, _ = run_upload_dry_run(
        store=store, sources=[still, movie], service="mock", settings=UserSettings()
    )
    item = store.get_next_runnable_item(job.id)
    uploaded = await backend.upload_file(still)
    store.update_item_status(
        item.id, "in_progress", remote_asset_id=uploaded.remote_asset_id if video_pending else None
    )
    if video_pending:
        await backend.upload_file(movie)
    store.recover_interrupted_jobs()
    engine = _synthetic_engine(store, backend)
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    pair = store.get_item(item.id)
    assert pair.status == "completed" and not pair.upload_uncertain
    assert pair.remote_asset_id == uploaded.remote_asset_id
    assert pair.companion_remote_asset_id in backend.remote_assets
    assert backend.upload_calls == [still.name, movie.name]


@pytest.mark.parametrize("appears_later", [True, False])
async def test_uncertain_upload_never_replays_on_bulk_retry(store, tmp_path, appears_later):
    src = tmp_path / "test.jpg"
    src.write_bytes(b"one")
    other = tmp_path / "other.jpg"
    other.write_bytes(b"two")
    backend = MockFaultInjectionBackend(authenticated=True)
    job, _ = run_upload_dry_run(
        store=store, sources=[src, other], service="mock", settings=UserSettings()
    )
    pending = next(i for i in store.list_items(job.id).items if i.filename == src.name)
    store.update_item_status(pending.id, "verifying")
    store.recover_interrupted_jobs()
    engine = _synthetic_engine(store, backend)
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    assert store.get_job(job.id).completed_items == 1
    assert store.get_item(pending.id).last_error_code == "UploadUnconfirmed"
    assert await engine.retry_failed(job.id) == 1
    await engine.wait_job(job.id, timeout=5)
    assert backend.upload_calls == [other.name]
    assert store.get_item(pending.id).upload_uncertain
    with pytest.raises(ValueError):
        await engine.retry_failed(job.id, confirm_resend=True)
    if appears_later:
        # Simulate a delayed server index becoming visible before the next check.
        await backend.upload_file(src)
        await engine.retry_failed(job.id)
    else:
        assert await engine.retry_failed(job.id, [pending.id], confirm_resend=True) == 1
    await engine.wait_job(job.id, timeout=5)
    assert backend.upload_calls == [other.name, src.name]
    assert store.get_job(job.id).completed_items == 2
    assert not store.get_item(pending.id).upload_uncertain


async def test_recovery_flag_follows_rescan_only_in_same_account(store, tmp_path):
    source = tmp_path / "synthetic.jpg"
    source.write_bytes(b"dummy")

    def scan(key):
        job, _ = run_upload_dry_run(
            store=store, sources=[source], service="mock", settings=UserSettings(), account_key=key
        )
        return store.get_next_runnable_item(job.id)

    first = scan("account-a")
    store.update_item_status(first.id, "in_progress")
    store.recover_interrupted_jobs()
    assert scan("account-a").upload_uncertain
    assert not scan("account-b").upload_uncertain
    source.write_bytes(b"changed")
    assert not scan("account-a").upload_uncertain


async def test_lost_reply_after_remote_commit(store, tmp_path):
    from lllarge.errors import TransientNetworkError

    class LostReply(MockFaultInjectionBackend):
        async def upload_file(self, source_path, **kwargs):
            await super().upload_file(source_path, **kwargs)
            error = TransientNetworkError("No reply")
            error.upload_uncertain = True
            raise error

    source = tmp_path / "synthetic.jpg"
    source.write_bytes(b"synthetic")
    backend = LostReply(authenticated=True)
    job, _ = run_upload_dry_run(
        store=store, sources=[source], service="mock", settings=UserSettings()
    )
    engine = _synthetic_engine(store, backend)
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    assert backend.upload_calls == [source.name]
    assert store.get_job(job.id).completed_items == 1


async def test_retry_only_unconfirmed_live_video(store: StateStore, tmp_path: Path):
    still, movie = tmp_path / "sample.heic", tmp_path / "sample.mov"
    still.write_bytes(b"synthetic-still")
    movie.write_bytes(b"synthetic-movie")
    backend = MockFaultInjectionBackend(authenticated=True)
    backend.add_fault(movie.name, FaultRule(error_type="permanent", times=1))
    job, _ = run_upload_dry_run(
        store=store, sources=[still, movie], service="mock", settings=UserSettings()
    )
    engine = _synthetic_engine(store, backend)
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    failed = store.list_items(job.id, tab="quarantine").items[0]
    assert failed.remote_asset_id and not failed.companion_remote_asset_id

    restarted = _synthetic_engine(store, backend)
    assert await restarted.retry_failed(job.id) == 1
    await restarted.wait_job(job.id, timeout=5)
    pair = store.list_items(job.id, tab="queue").items[0]
    assert pair.status == "completed" and pair.remote_asset_id == failed.remote_asset_id
    assert pair.companion_remote_asset_id and pair.companion_remote_asset_id != pair.remote_asset_id
    assert backend.upload_calls == [still.name, movie.name, movie.name]
    assert (still.read_bytes(), movie.read_bytes()) == (b"synthetic-still", b"synthetic-movie")


async def test_live_export_conflict_resume_and_dedup(store: StateStore, tmp_path: Path):
    backend = MockFaultInjectionBackend(authenticated=True)
    still, video = b"synthetic-frame", bytes(range(256)) * 40
    asset = backend.seed_remote_asset(
        asset_id="live", filename="frame.HEIC", payload=still, live_video=video
    )
    # Simulate opaque resource versions instead of comparable SHA-256.
    asset.checksum, asset.live_video_checksum = "image-v1", "mov-v1"
    store.upsert_remote_assets("mock", [asset])
    backend.add_fault("live:video", FaultRule(error_type="partial_download", partial_bytes=200))
    folder = tmp_path / "dest"
    folder.mkdir()
    conflict = folder / "frame.MOV"
    conflict.write_bytes(b"x" * len(video))

    account_key = (await backend.get_auth_state()).account_key

    def plan(account=account_key, mode="pair"):
        return run_download_dry_run(
            store=store,
            service="mock",
            target_dir=folder,
            settings=UserSettings(live_photo_mode=mode),
            account_key=account,
        )

    job, summary = plan()
    assert store.remote_hash_coverage("mock", account_key) == (1, 1)
    assert summary.discovered_files == summary.to_transfer_count == 2
    assert summary.live_photo_pairs == 1 and summary.to_transfer_bytes == len(still) + len(video)
    engine = _synthetic_engine(store, backend)
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    assert store.get_job(job.id).completed_items == 2
    assert backend.download_calls == [("live", 0), ("live:video", 0), ("live:video", 200)]
    assert conflict.read_bytes() == b"x" * len(video)
    photo, movie = folder / "frame (1).HEIC", folder / "frame (1).MOV"
    assert photo.read_bytes() == still and movie.read_bytes() == video
    assert not list(folder.glob("*.part"))
    assert plan()[1].local_db_duplicate_count == 2
    assert store.remote_hash_coverage("mock", account_key) == (1, 0)
    assert store.remote_hash_coverage("mock", "other") == (1, 1)
    assert plan("other")[1].local_db_duplicate_count == 0
    assert plan(mode="still_only")[1].discovered_files == 1

    def reimport():
        return run_upload_dry_run(
            store=store,
            service="mock",
            sources=[photo, movie],
            settings=UserSettings(),
            account_key=account_key,
        )[1]

    assert reimport().remote_duplicate_count == 1
    asset.live_video_checksum = "mov-v2"
    store.upsert_remote_assets("mock", [asset])
    assert reimport().remote_duplicate_count == 0
    assert plan()[1].to_transfer_count == 2
    asset.live_video_checksum = "mov-v1"
    store.upsert_remote_assets("mock", [asset])
    movie.write_bytes(b"y" * len(video))
    assert plan()[1].to_transfer_count == 2


async def test_missing_live_video_is_reported(store: StateStore, tmp_path: Path):
    backend = MockFaultInjectionBackend(authenticated=True)
    asset = backend.seed_remote_asset(
        asset_id="still", filename="live.jpg", payload=b"image", is_live_photo=True
    )
    store.upsert_remote_assets("mock", [asset])
    job, _ = run_download_dry_run(
        store=store, service="mock", target_dir=tmp_path, settings=UserSettings()
    )
    engine = _synthetic_engine(store, backend)
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=5)
    assert (tmp_path / "live.jpg").read_bytes() == b"image"
    assert not (tmp_path / "live.MOV").exists()
    assert store.list_items(job.id, tab="quarantine").items[0].item_kind == "live_photo_video"
