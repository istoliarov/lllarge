"""Handle temporary failures, uncertain registrations and permanent file errors."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from lllarge.backends.base import (
    RegistrationCheckBackend,
)
from lllarge.db.store import utc_now_iso
from lllarge.errors import (
    ConfirmationTimeout,
    RateLimitError,
    TransientNetworkError,
    format_error,
)
from lllarge.i18n import tr
from lllarge.models import ItemRecord

if TYPE_CHECKING:
    from lllarge.engine.runner import TransferEngine


def retry_transfer(
    engine: TransferEngine,
    item: ItemRecord,
    exc: TransientNetworkError,
    started_at: str,
    transferred: int,
) -> None:
    job_id = item.job_id
    attempt_no = item.retry_count + 1
    stats = engine._runtime_stats[job_id]
    fmt = format_error(exc)
    shared = exc.http_status == 503 or isinstance(exc, RateLimitError)
    if shared:
        delay = engine.defer_requests(exc, attempt_no)
    else:
        delay = engine._compute_backoff(attempt_no, retry_after=exc.retry_after)
        if engine.settings.concurrency == "auto":
            engine._adaptive.reduce(
                time.monotonic(),
                cooldown=delay + 10,
                http=exc.http_status,
            )
    engine.store.record_attempt(
        item_id=item.id,
        attempt_no=attempt_no,
        started_at=started_at,
        finished_at=utc_now_iso(),
        http_status=fmt.http_status,
        error_class=fmt.error_class,
        bytes_transferred=transferred,
        detail=fmt.technical_detail,
    )
    if engine.audit and exc.upload_uncertain and item.id not in engine._confirming:
        reason = "ServiceUnavailableError" if fmt.http_status == 503 else fmt.code
        if (
            exc.registration_check_available
            and fmt.http_status == 503
            and isinstance(engine.backend, RegistrationCheckBackend)
        ):
            # Keep upload_uncertain. Only a read is allowed after the global cooldown.
            engine.store.update_item_status(
                item.id,
                "retry_wait",
                error_code="RegistrationCheck",
                next_retry_at=(datetime.now(UTC) + timedelta(seconds=delay)).isoformat(
                    timespec="milliseconds"
                ),
            )
            engine.events.publish("registration_cache", {"action": "scheduled"})
        else:
            engine.store.update_item_status(item.id, "verifying", error_code=reason)
        engine.events.publish(
            "network_offline",
            {
                "job_id": job_id,
                "item_id": item.id,
                "http_status": fmt.http_status,
                "retry_in_sec": round(delay, 1),
                "message": fmt.user_message,
                "attempt": attempt_no,
            },
        )
    elif engine.audit and exc.upload_uncertain and attempt_no >= engine.max_retries:
        # A timed-out receipt is still a possible write. Verify without resending.
        engine.store.update_item_status(item.id, "verifying", error_code=fmt.code)
    elif attempt_no >= engine.max_retries:
        engine.store.update_item_status(
            item.id,
            "failed",
            retry_count=attempt_no,
            error_code=fmt.code,
            error_user_message=tr("msg.after_attempts", fmt.user_message, attempt_no),
            error_message=fmt.technical_detail,
        )
        engine.events.publish(
            "item_failed",
            {
                "job_id": job_id,
                "item_id": item.id,
                "filename": item.filename,
                "user_message": fmt.user_message,
                "http_status": fmt.http_status,
            },
        )
    else:
        next_at = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat(timespec="milliseconds")
        engine.store.update_item_status(
            item.id,
            "retry_wait",
            retry_count=attempt_no,
            next_retry_at=next_at,
            error_code=fmt.code,
            error_user_message=fmt.user_message,
            error_message=fmt.technical_detail,
        )
        stats["network_state"] = "online" if shared else "offline"
        stats["http_status"] = None if shared else fmt.http_status
        stats["retry_in_sec"] = 0 if shared else round(delay, 1)
        stats["retry_attempt"] = attempt_no
        engine.events.publish(
            "network_offline",
            {
                "job_id": job_id,
                "item_id": item.id,
                "attempt": attempt_no,
                "confirming": item.id in engine._confirming,
                "retry_in_sec": round(delay, 1),
                "message": fmt.user_message,
                "http_status": fmt.http_status,
            },
        )


def fail_transfer(
    engine: TransferEngine, item: ItemRecord, exc: Exception, started_at: str, transferred: int
) -> None:
    job_id = item.job_id
    attempt_no = item.retry_count + 1
    fmt = format_error(exc)
    engine.store.record_attempt(
        item_id=item.id,
        attempt_no=attempt_no,
        started_at=started_at,
        finished_at=utc_now_iso(),
        http_status=fmt.http_status,
        error_class=fmt.error_class,
        bytes_transferred=transferred,
        detail=fmt.technical_detail,
    )
    if engine.audit and getattr(exc, "upload_uncertain", False):
        reason = "ConfirmationTimeout" if isinstance(exc, ConfirmationTimeout) else fmt.code
        if fmt.http_status == 409:
            reason = "UploadConflict"
        engine.store.update_item_status(item.id, "verifying", error_code=reason)
        engine.events.publish(
            "audit_pending",
            {
                "item_id": item.id,
                "http_status": fmt.http_status,
            },
        )
        return
    engine.store.update_item_status(
        item.id,
        "failed",
        retry_count=attempt_no,
        error_code=fmt.code,
        error_user_message=fmt.user_message,
        error_message=fmt.technical_detail,
    )
    engine.events.publish(
        "item_failed",
        {
            "job_id": job_id,
            "item_id": item.id,
            "filename": item.filename,
            "user_message": fmt.user_message,
            "http_status": fmt.http_status,
        },
    )
