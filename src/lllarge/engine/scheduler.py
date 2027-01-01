"""Schedule queue items, enforce shared limits and drain tasks on pause."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from lllarge.backends.base import (
    RegisteredUploadBackend,
    RegistrationCheckBackend,
)
from lllarge.errors import (
    AuthExpiredError,
    format_error,
)
from lllarge.models import ItemRecord, JobRecord

if TYPE_CHECKING:
    from lllarge.engine.runner import TransferEngine

logger = logging.getLogger("lllarge.engine")
# Global bound on claimed work, including metadata-only confirmations.
MAX_AUTO_INFLIGHT = 32


async def run_job(engine: TransferEngine, job: JobRecord, stop_ev: asyncio.Event) -> None:
    job_id = job.id
    if engine.settings.prevent_sleep:
        engine._sleep_guard.acquire()
    review = engine.audit if job.direction == "upload" else None
    prepared = False

    async def inspect_queue(final: bool) -> bool:
        nonlocal auth_paused
        if not review:
            return False
        stats = engine._runtime_stats[job_id]
        stats["audit_phase"] = "final" if final else "prepare"
        try:
            return await review(job, final, stop_ev)
        except AuthExpiredError:
            auth_paused = True
            engine.events.publish("auth_expired", {"job_id": job_id})
        except Exception:
            # A failed listing cannot prove absence. Keep receipts and the old index.
            if not stop_ev.is_set():
                stats["audit_failed"] = True
                logger.warning("Catalog verification incomplete, pausing the queue")
        finally:
            stats["audit_phase"] = None
        stop_ev.set()
        return False

    direction = job.direction
    auth_paused = False
    worker_failed = False
    active_tasks: set[asyncio.Task[None]] = set()
    reporter = asyncio.create_task(engine._report_progress(job_id))

    async def _worker_process(item: ItemRecord) -> None:
        nonlocal auth_paused
        engine._item.set(item.id)
        try:
            await engine._transfer_single_item(job_id, direction, item, job.target_root)
        except AuthExpiredError as exc:
            auth_paused = True
            fmt = format_error(exc)
            engine.store.update_item_status(
                item.id,
                "queued",
                error_code=fmt.code,
                error_user_message=fmt.user_message,
                error_message=fmt.technical_detail,
            )
            engine.store.update_job_status(job_id, "paused_auth")
            engine._runtime_stats[job_id]["network_state"] = "auth_expired"
            engine.events.publish(
                "auth_expired",
                {
                    "job_id": job_id,
                    "message": fmt.user_message,
                    "http_status": fmt.http_status,
                },
            )
            stop_ev.set()
        finally:
            engine._confirming.pop(item.id, None)
            engine._progress[job_id].finish(item.id)

    def released(task: asyncio.Task[None]) -> None:
        nonlocal worker_failed
        # A failed checkpoint must never turn into a successful, empty queue.
        if task.cancelled() or task.exception() is not None:
            worker_failed = True
            stop_ev.set()
            logger.error("Transfer worker stopped unexpectedly, pausing the queue")
        active_tasks.discard(task)
        engine._inflight -= 1
        engine._runtime_stats[job_id]["active_transfers"] = len(active_tasks)
        engine._capacity_changed.set()

    try:
        while not stop_ev.is_set():
            # Throttling applies to new requests too, including other queued files.
            remaining = engine._rate_limited_until - time.monotonic()
            if remaining > 0:
                try:
                    await asyncio.wait_for(stop_ev.wait(), timeout=remaining)
                except TimeoutError:
                    pass
                continue
            if not prepared:
                await inspect_queue(False)
                prepared = True
                continue
            # No await between checking capacity, claiming a row and reserving a slot.
            mode = engine.settings.concurrency
            if mode == "auto":
                if not engine._unavailable_streak:
                    previous = engine._adaptive.limit
                    engine._adaptive.sample(
                        time.monotonic(),
                        engine.settings.speed_limit_mbps,
                        upload=direction == "upload",
                    )
                    if previous < engine._adaptive.limit:
                        engine.events.publish("auto_growth", {"limit": engine._adaptive.limit})
                senders = engine._inflight - len(engine._confirming)
                full = senders >= engine._adaptive.limit or engine._inflight >= MAX_AUTO_INFLIGHT
            else:
                full = len(active_tasks) >= mode
            if direction == "upload":
                engine._upload_jobs.add(job_id)
                engine._measure_level()
            # After a 503 admit one probe across all jobs, even in manual mode.
            if full or (engine._unavailable_streak and engine._inflight):
                engine._capacity_changed.clear()
                try:
                    await asyncio.wait_for(engine._capacity_changed.wait(), 1.0)
                except TimeoutError:
                    pass
                continue

            item = engine.store.get_next_runnable_item(
                job_id,
                probing=bool(engine._unavailable_streak),
            )
            if item is not None:
                if (
                    review
                    and item.upload_uncertain
                    and not (
                        item.pending_master_id
                        and item.pending_asset_id
                        and isinstance(engine.backend, RegisteredUploadBackend)
                    )
                    and not (
                        item.last_error_code == "RegistrationCheck"
                        and isinstance(engine.backend, RegistrationCheckBackend)
                    )
                ):
                    engine.store.update_item_status(item.id, "verifying")
                    continue
                engine.store.update_item_status(item.id, "in_progress")
                engine._inflight += 1
                task = asyncio.create_task(_worker_process(item))
                active_tasks.add(task)
                engine._runtime_stats[job_id]["active_transfers"] = len(active_tasks)
                task.add_done_callback(released)
                continue

            if active_tasks:
                # A manual retry can fill a free slot before a long transfer ends.
                engine._capacity_changed.clear()
                await engine._capacity_changed.wait()
                continue

            # Check if any items are waiting for retry_wait backoff
            soonest = engine.store.get_soonest_retry_time(job_id)
            if soonest is not None:
                now = datetime.now(UTC)
                due = datetime.fromisoformat(soonest)
                wait_s = max(0.01, (due - now).total_seconds())
                engine._runtime_stats[job_id]["retry_in_sec"] = round(wait_s, 1)
                engine.events.publish(
                    "retry_waiting",
                    {"job_id": job_id, "wait_seconds": round(wait_s, 1)},
                )
                try:
                    await asyncio.wait_for(
                        stop_ev.wait(), timeout=min(wait_s, engine.health_poll_sec)
                    )
                except TimeoutError:
                    pass
                # If network was marked offline, probe health before retrying
                if engine._runtime_stats[job_id].get("network_state") == "offline":
                    if (
                        not stop_ev.is_set()
                        and time.monotonic() >= engine._rate_limited_until
                        and await engine.backend.health_check()
                    ):
                        engine._runtime_stats[job_id]["network_state"] = "online"
                        engine.events.publish("network_online", {"job_id": job_id})
                continue

            engine._upload_jobs.discard(job_id)
            engine._measure_level()
            # Only a newly reconciled Live Photo still can release another component.
            if await inspect_queue(True):
                continue
            break

        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)

        if worker_failed:
            engine._runtime_stats[job_id]["worker_failed"] = True
            engine.store.recover_interrupted_jobs(job_id)
        if engine._cancel_flags.get(job_id):
            engine.store.update_job_status(job_id, "cancelled")
        elif auth_paused:
            engine.store.update_job_status(job_id, "paused_auth")
        elif stop_ev.is_set():
            engine.store.update_job_status(job_id, "paused")
            engine.events.publish("job_status", {"job_id": job_id, "status": "paused"})
        else:
            engine.store.update_job_status(job_id, "completed")
            engine.events.publish("job_status", {"job_id": job_id, "status": "completed"})
    except asyncio.CancelledError:
        stop_ev.set()
        await asyncio.gather(*active_tasks, return_exceptions=True)
        engine.store.recover_interrupted_jobs(job_id)
        raise
    finally:
        engine._upload_jobs.discard(job_id)
        engine._measure_level()
        reporter.cancel()
        await asyncio.gather(reporter, return_exceptions=True)
        engine._progress.pop(job_id, None)
        engine._runtime_stats[job_id].update(current_file=None, speed_bps=0.0)
        if not any(engine.is_running(jid) for jid in engine._tasks if jid != job_id):
            engine._sleep_guard.release()
