"""Track a single transfer attempt, including partial results and retries."""

from __future__ import annotations

import sqlite3
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from lllarge.backends.base import (
    ConfirmationDeferred,
    UploadFeedbackBackend,
)
from lllarge.db.store import utc_now_iso
from lllarge.engine.download import execute_download
from lllarge.engine.failures import fail_transfer, retry_transfer
from lllarge.engine.upload import execute_upload
from lllarge.errors import (
    AuthExpiredError,
    LLLargeError,
    RateLimitError,
    RequestDeferred,
    TransientNetworkError,
)
from lllarge.models import ItemRecord

if TYPE_CHECKING:
    from lllarge.engine.runner import TransferEngine


async def transfer_item(
    engine: TransferEngine,
    job_id: str,
    direction: str,
    item: ItemRecord,
    target_root: str,
) -> None:
    started_at = utc_now_iso()
    t0 = time.monotonic()
    attempt_no = item.retry_count + 1
    transferred = 0
    # A retry may be the first actual send (e.g. a failed URL reservation).
    # Track only progress callbacks, not the final size of a resumed download.
    sent = engine._sent_ranges.setdefault(job_id, {})
    span: tuple[int, int] | None = None
    completed = False

    stats = engine._runtime_stats[job_id]
    progress = engine._progress[job_id]
    progress.begin(item.id, item.filename, item.total_size_bytes, t0)
    last_report = float("-inf")
    last_done = -1

    def _on_progress(done: int, total: int, *, offset: int = 0) -> None:
        nonlocal last_report, last_done, span, transferred
        now = time.monotonic()
        delta = progress.update(item.id, done, total, offset, now)
        if engine.settings.concurrency == "auto":
            engine._adaptive.record(delta)
        if delta:
            span = (span[0] if span else done - delta, done)
        transferred += delta
        # Keep byte accounting exact but avoid one cross-thread SSE call per chunk.
        if done == last_done or (done != total and now - last_report < 0.2):
            return
        last_report, last_done = now, done
        engine.events.publish(
            "item_progress",
            {
                "job_id": job_id,
                "item_id": item.id,
                "filename": item.filename,
                "bytes_done": done,
                "total_bytes": total,
                "speed_bps": progress.file_speed(item.id, now),
            },
        )

    still_confirmed = False
    try:
        if direction == "upload":
            try:
                result = await execute_upload(engine, item, _on_progress)
            except LLLargeError as exc:
                if exc.upload_uncertain:
                    engine.store.mark_upload_uncertain(item.id)
                raise
            if result is None:
                still_confirmed = True
            else:
                engine.store.update_item_status(
                    item.id,
                    "completed",
                    remote_asset_id=result.remote_asset_id,
                    companion_remote_asset_id=result.companion_remote_asset_id,
                    clear_error=True,
                )
        else:
            written = await execute_download(engine, item, _on_progress, Path(target_root))
            transferred = written
            engine.store.update_item_status(item.id, "completed", clear_error=True)

        completed = True
        engine.store.record_attempt(
            item_id=item.id,
            attempt_no=attempt_no,
            started_at=started_at,
            finished_at=utc_now_iso(),
            http_status=200,
            error_class="none",
            bytes_transferred=transferred,
            detail="still confirmed" if still_confirmed else "ok",
        )
        if t0 >= engine._rate_limited_until and engine._unavailable_streak:
            engine._unavailable_streak = 0
            engine.events.publish("network_online", {"job_id": job_id})
        stats.update(network_state="online", retry_in_sec=0, http_status=None)
        # Count each freshly sent component once, after verification. A restored
        # receipt or a read-only reconciliation contributes no new payload.
        if (
            direction == "upload"
            and transferred
            and isinstance(engine.backend, UploadFeedbackBackend)
        ):
            # A tuning failure must never cause a completed write to be replayed.
            with suppress(Exception):
                engine.backend.record_confirmed_upload(transferred, t0)
        if engine.settings.concurrency == "auto":
            engine._adaptive.confirmed(transferred, t0)
        if still_confirmed:
            engine._measure_level()
            return
        engine.events.publish(
            "item_completed",
            {
                "job_id": job_id,
                "item_id": item.id,
                "filename": item.filename,
                "confirmed_bytes": item.total_size_bytes,
                "direction": direction,
            },
        )
        engine._measure_level()

    except RequestDeferred as exc:
        # Another worker already recorded this outage. Preserve any uncertain
        # write and wait without consuming one of this file's network retries.
        delay = max(0.05, engine.service_wait(), exc.retry_after or 0)
        next_at = datetime.now(UTC) + timedelta(seconds=delay)
        engine.store.update_item_status(
            item.id,
            "retry_wait",
            next_retry_at=next_at.isoformat(timespec="milliseconds"),
            error_code="RegistrationDeferred" if exc.registration_saved else "RequestDeferred",
        )
    except ConfirmationDeferred:
        # No bytes sent, or the receipt was checkpointed before the next poll.
        engine.store.update_item_status(item.id, "queued")
    except sqlite3.Error:
        # Keep in_progress intact. Recovery must treat a lost receipt as uncertain.
        raise
    except AuthExpiredError:
        engine.store.record_attempt(
            item_id=item.id,
            attempt_no=attempt_no,
            started_at=started_at,
            finished_at=utc_now_iso(),
            http_status=401,
            error_class="auth_expired",
            bytes_transferred=transferred,
            detail="Session expired / 2FA required",
        )
        raise

    except (RateLimitError, TransientNetworkError) as exc:
        retry_transfer(engine, item, exc, started_at, transferred)
    except Exception as exc:
        fail_transfer(engine, item, exc, started_at, transferred)
    finally:
        if span:
            start, end = span
            if item.id in sent:
                prev_start, prev_end = sent[item.id]
                repeated = min(prev_end, end) - max(prev_start, start)
                if repeated > 0:
                    engine.events.publish("retry_bytes", {"bytes": repeated})
                start, end = min(prev_start, start), max(prev_end, end)
            if not completed:
                sent[item.id] = (start, end)
        if completed:
            # A confirmed Live Photo still and its video are distinct transfers.
            sent.pop(item.id, None)
