"""Resilient TransferEngine with SQLite checkpoints, backoff, network recovery, and PAUSED_AUTH."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import sqlite3
import stat
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lllarge.backends.base import (
    CloudBackend,
    ConfirmationDeferred,
    ManagedUploadBackend,
    RegisteredUploadBackend,
    RegistrationCheckBackend,
    RequestOutcome,
    UploadFeedbackBackend,
    UploadProbeBackend,
    UploadReceipt,
    UploadResult,
)
from lllarge.config import UserSettings
from lllarge.db.store import StateStore, utc_now_iso
from lllarge.engine.adaptive import HOLD_SECONDS, RECOVERY_STEP, RECOVERY_WINDOW, AdaptiveLimit
from lllarge.engine.events import EventBus
from lllarge.engine.progress import TransferProgress
from lllarge.errors import (
    AuthExpiredError,
    ConfirmationTimeout,
    LLLargeError,
    PermanentAssetError,
    RateLimitError,
    RequestDeferred,
    TransientNetworkError,
    format_error,
)
from lllarge.models import ItemRecord, JobRecord
from lllarge.platform.paths import download_filename, normalize_path_key, to_os_path
from lllarge.platform.power import SleepInhibitor
from lllarge.scanner.metadata import compute_sha256_streaming

logger = logging.getLogger("lllarge.engine")

# Global bound on claimed work, including metadata-only confirmations.
MAX_AUTO_INFLIGHT = 32


def _check_part(path: Path, original: os.stat_result | None = None) -> os.stat_result:
    current = path.lstat()
    if (
        not stat.S_ISREG(current.st_mode)
        or current.st_nlink != 1
        or (original is not None and not os.path.samestat(original, current))
    ):
        raise PermanentAssetError(
            "Unsafe partial file",
            user_message="Временный файл изменился. Повторите анализ папки.",
        )
    return current


def _publish_download(
    part: Path, dest: Path, original: os.stat_result, captured_at: str | None
) -> None:
    # os.replace must never target a user-chosen name: another program can
    # create it even after our last check. Rename inside a private directory
    # on the same volume, then expose the verified file only if the name is free.
    private = Path(tempfile.mkdtemp(prefix=".lllarge-", dir=dest.parent))
    verified = private / "verified.lllarge.part"

    def publish_as(target: Path) -> None:
        if os.name == "nt":
            os.rename(verified, target)  # Windows rename fails if target exists.
        else:
            os.link(verified, target, follow_symlinks=False)
            try:
                verified.unlink()
            except OSError:
                logger.warning("Could not remove the private link after publishing the download")

    try:
        os.replace(part, verified)
        try:
            moved = _check_part(verified, original)
            if moved.st_size != original.st_size or moved.st_mtime_ns != original.st_mtime_ns:
                raise PermanentAssetError(
                    "Partial changed during verification",
                    user_message="Временный файл изменился. Повторите анализ папки.",
                )
            # Adjust the timestamp before exposing the name to other programs.
            if captured_at:
                try:
                    ts = datetime.fromisoformat(captured_at.replace("Z", "+00:00")).timestamp()
                    os.utime(verified, (ts, ts))
                except (ValueError, OSError, OverflowError):
                    logger.warning("Could not restore the original capture timestamp")
            publish_as(dest)
        except (OSError, PermanentAssetError):
            # Use the same no-clobber operation on rollback. Never replace a
            # different partial created in the meantime.
            publish_as(part)
            raise
    except FileExistsError as exc:
        raise PermanentAssetError(
            "Destination already exists",
            user_message="Файл уже существует. Повторите анализ для выбора свободного имени.",
        ) from exc
    finally:
        try:
            private.rmdir()
        except OSError:
            logger.warning("Could not remove the private download directory")


class TransferEngine:
    """
    Executes upload & download jobs reliably:
      - Zero extra disk copies during upload (streaming read directly from source)
      - Atomic *.lllarge.part -> rename + mtime restoration during download (with Range resume)
      - Exponential backoff + jitter + strict Retry-After on HTTP 421/429
      - Automatic network health probing & self-recovery without crashing
      - Safe PAUSED_AUTH handling when Apple 2FA / session expires mid-transfer
      - Quarantine of permanently broken files without blocking remaining items
    """

    def __init__(
        self,
        *,
        store: StateStore,
        backend: CloudBackend,
        events: EventBus,
        settings: UserSettings,
        max_retries: int = 10,
        base_backoff_sec: float = 2.0,
        max_backoff_sec: float = 300.0,
        health_poll_sec: float = 5.0,
    ) -> None:
        self.audit: Callable[[JobRecord, bool, asyncio.Event], Awaitable[bool]] | None = None
        self.catalog_busy: Callable[[], bool] = lambda: False
        self._item: ContextVar[int] = ContextVar("transfer_item", default=0)
        self.store = store
        self.backend = backend
        self.backend.bandwidth.configure(settings.speed_limit_mbps)
        self.events = events
        self.settings = settings
        self.max_retries = max_retries
        self.base_backoff_sec = base_backoff_sec
        self.max_backoff_sec = max_backoff_sec
        self.health_poll_sec = health_poll_sec

        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._stop_flags: dict[str, asyncio.Event] = {}
        self._cancel_flags: dict[str, bool] = {}
        self._runtime_stats: dict[str, dict[str, Any]] = {}
        self._progress: dict[str, TransferProgress] = {}
        self._sleep_guard = SleepInhibitor(enabled=settings.prevent_sleep)
        now = time.monotonic()
        until, self._throttle_status = self.store.transfer_throttle(backend.service_name)
        remaining = until - time.time()
        self._unavailable_streak = int(remaining > 0 and self._throttle_status == 503)
        self._last_503: float | None = None
        self._isolated_503 = False
        self._rate_limited_until = now + remaining if remaining > 0 else 0.0
        self._adaptive = self._new_adaptive(now)
        self._inflight = 0
        self._upload_jobs: set[str] = set()
        self._measured_level: tuple[bool, int] | None = None
        self._confirming: dict[int, str] = {}
        # Only unfinished attempts need a byte history. No file contents or names.
        self._sent_ranges: dict[str, dict[int, tuple[int, int]]] = {}
        self._capacity_changed = asyncio.Event()
        if isinstance(self.backend, ManagedUploadBackend):
            self.backend.configure_requests(self.service_wait, self._observe_request)

    def _new_adaptive(self, now: float) -> AdaptiveLimit:
        last, until = self.store.auto_recovery(self.backend.service_name)
        wall = time.time()
        if last and self._last_503 is None:
            self._last_503 = now - max(0, wall - last)
        control = AdaptiveLimit(
            now, self._report_decrease,
            probes=self.backend if isinstance(self.backend, UploadProbeBackend) else None,
            cautious_until=now + max(0, min(RECOVERY_WINDOW, last + RECOVERY_WINDOW - wall)),
            hold_until=now + max(0, min(HOLD_SECONDS, until - wall)),
        )
        if self.settings.concurrency == "auto" and (
            now < self._rate_limited_until or self._unavailable_streak
        ):
            control.reduce(
                now, cooldown=max(0, self._rate_limited_until - now) + self._recovery_delay(),
                throttled=True, http=self._throttle_status, new_outage=False,
            )
        return control

    def _effective_limit(self) -> int:
        if self._unavailable_streak:
            return 1
        mode = self.settings.concurrency
        return self._adaptive.limit if mode == "auto" else mode

    def _recovery_delay(self) -> float:
        # The admission loop already waits for a successful post-deadline probe.
        return 0.0 if self._isolated_503 else 10.0

    def _measure_level(self) -> None:
        # Attribute replies and completions to the effective limit at that instant.
        # Count cooldowns as part of recovery, exclude preparation and catalog audits.
        auto = self.settings.concurrency == "auto"
        level = (auto, self._effective_limit()) if self._upload_jobs else None
        if level != self._measured_level:
            if level is None:
                self._adaptive.cancel_trial()
            self._measured_level = level
            self.events.publish("transfer_level", {
                "auto": auto, "limit": level[1] if level else 0,
            })

    def _report_decrease(self, reason: str, old: int, new: int, http: int | None) -> None:
        self.events.publish("auto_reduced", {
            "reason": reason, "previous": old, "limit": new, "http_status": http,
        })

    def _observe_request(
        self, stage: str, seconds: float, outcome: RequestOutcome, waited: float,
    ) -> None:
        if stage.startswith("registration_"):
            action = stage.removeprefix("registration_")
            self.events.publish("registration_cache", {"action": action})
            return
        self.events.publish("upload_deferred" if outcome.deferred else "upload_stage", {
            "stage": "bytes" if stage == "upload" else stage,
            "seconds": seconds, "waited": waited, "status": outcome.status,
            "http_status": outcome.http_status, "response_status": outcome.response_status,
            "server_code": outcome.server_code, "header_after": outcome.header_after,
            "body_after": outcome.body_after, "service": outcome.service,
            "starts": outcome.starts, "gap_ms": outcome.gap_ms,
            "start_gap_ms": outcome.start_gap_ms,
            "registration_hint": outcome.registration_hint,
            "response_kind": outcome.response_kind, "response_bytes": outcome.response_bytes,
            "pace_change": outcome.pace_change, "confirmed_bps": outcome.confirmed_bps,
            "item_id": self._item.get(), "windows": outcome.windows,
        })

    def update_settings(self, settings: UserSettings) -> None:
        changed = settings.concurrency != self.settings.concurrency
        self.settings = settings
        if changed:
            self.events.publish("transfer_mode", {"mode": settings.concurrency})
            self._adaptive.cancel_trial()
            self._adaptive = self._new_adaptive(time.monotonic())
            self._measure_level()
            self._capacity_changed.set()
        self.backend.bandwidth.configure(settings.speed_limit_mbps)
        self._sleep_guard.enabled = settings.prevent_sleep
        if not settings.prevent_sleep:
            self._sleep_guard.release()

    def get_runtime_stats(self, job_id: str) -> dict[str, Any]:
        stats = dict(self._runtime_stats.get(job_id, {}))
        progress = self._progress.get(job_id)
        if progress is not None:
            now = time.monotonic()
            stats.update(progress.snapshot(now))
            waiting = sum(owner == job_id for owner in self._confirming.values())
            stats["awaiting_confirmation"] = waiting
            stats["active_transfers"] = max(0, stats["active_transfers"] - waiting)
            if stats["transfers"]:
                first = stats["transfers"][0]
                stats.update(current_file=first["filename"], current_file_bytes=first["bytes_done"],
                             current_file_total=first["total_bytes"])
            auto = self.settings.concurrency == "auto"
            stats["auto_concurrency"] = auto
            stats["transfer_limit"] = self._effective_limit()
            stats["auto_hold_sec"] = max(0, round(self._adaptive.hold_until - now)) if auto else 0
            remaining = self._rate_limited_until - now
            if remaining > 0:
                stats.update(network_state="server_wait", retry_in_sec=round(remaining, 1),
                             http_status=self._throttle_status)
            elif self._unavailable_streak:
                stats.update(network_state="recovering", retry_in_sec=0, http_status=503)
        return stats

    async def _report_progress(self, job_id: str) -> None:
        # One consistent snapshot for all parallel items, without scanning SQLite.
        while True:
            await asyncio.sleep(0.5)
            self.events.publish("job_runtime", {
                "job_id": job_id, "runtime": self.get_runtime_stats(job_id),
            })

    def is_running(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        return task is not None and not task.done()

    def has_running_jobs(self) -> bool:
        return any(not task.done() for task in self._tasks.values())

    def close_job(self, job_id: str) -> None:
        if self.is_running(job_id):
            raise ValueError("Дождитесь завершения передачи.")
        self.store.close_job(job_id)
        self._tasks.pop(job_id, None)
        self._stop_flags.pop(job_id, None)
        self._cancel_flags.pop(job_id, None)
        self._runtime_stats.pop(job_id, None)
        self._sent_ranges.pop(job_id, None)
        self.events.publish("job_closed", {"job_id": job_id})

    def service_wait(self) -> float:
        """Remaining server cooldown, including one restored from a previous session."""
        return max(0.0, self._rate_limited_until - time.monotonic())

    def defer_requests(self, exc: TransientNetworkError, attempt: int = 1) -> float:
        """Share one service deadline between transfer workers and catalog requests."""
        if isinstance(exc, RequestDeferred):
            return max(exc.retry_after or 0, self.service_wait())
        now = time.monotonic()
        new_outage = not self._unavailable_streak or now >= self._rate_limited_until
        if exc.http_status == 503:
            # Count outage rounds, not simultaneous failures or attempts of one file.
            if new_outage:
                self._isolated_503 = (
                    not self._unavailable_streak and now >= self._rate_limited_until
                    and (self._last_503 is None or now - self._last_503 > RECOVERY_STEP)
                )
                self._last_503 = now
                self._unavailable_streak = min(10, self._unavailable_streak + 1)
            delay = max(exc.retry_after or 0, self._compute_backoff(
                max(attempt, self._unavailable_streak)
            ))
        else:
            self._isolated_503 = False
            delay = self._compute_backoff(attempt, retry_after=exc.retry_after)
        if now + delay > self._rate_limited_until:
            self._rate_limited_until = now + delay
            self._throttle_status = exc.http_status
            self.store.remember_throttle(
                self.backend.service_name, time.time() + delay, exc.http_status
            )
        delay = self._rate_limited_until - now
        if self.settings.concurrency == "auto":
            previous = self._adaptive.limit
            self._adaptive.reduce(
                now, cooldown=delay + self._recovery_delay(), throttled=True, http=exc.http_status,
                new_outage=new_outage,
            )
            if exc.http_status == 503 and new_outage:
                wall = time.time()
                hold = max(0.0, self._adaptive.hold_until - now)
                self.store.remember_auto_recovery(
                    self.backend.service_name, wall, wall + hold if hold else 0,
                )
                if hold:
                    self.events.publish("auto_hold", {
                        "previous": previous, "minutes": max(1, round(hold / 60)),
                    })
        self._measure_level()
        return delay

    async def _validate_account(self, job_id: str) -> None:
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"Job not found: {job_id}")
        if job.service != self.backend.service_name:
            raise ValueError("Эта задача создана для другого сервиса.")
        account_key = json.loads(job.config_json).get("account_key")
        if not account_key:
            return
        auth = await self.backend.get_auth_state(
            include_quota=job.direction == "upload" and job.status == "ready"
        )
        if not auth.authenticated or auth.account_key != account_key:
            raise ValueError("Войдите в аккаунт, для которого была создана задача.")
        if (
            job.direction == "upload" and job.status == "ready" and auth.quota
            and job.transfer_bytes > auth.quota.available_bytes
        ):
            raise ValueError("Недостаточно места в iCloud. Уменьшите объём или освободите место.")

    async def start_job(self, job_id: str) -> None:
        await self._validate_account(job_id)
        if self.is_running(job_id):
            return
        job = self.store.get_job(job_id)
        assert job is not None
        if self.catalog_busy() or (self.audit and self.has_running_jobs()):
            raise ValueError("Дождитесь завершения сверки или приостановите текущую задачу.")
        if job.status not in ("ready", "paused", "paused_auth", "completed"):
            raise ValueError("Эту задачу сейчас нельзя запустить.")

        if not self.has_running_jobs() and not self.service_wait() and not self._unavailable_streak:
            self._adaptive = self._new_adaptive(time.monotonic())
        stop_ev = asyncio.Event()
        self._stop_flags[job_id] = stop_ev
        self._cancel_flags[job_id] = False
        self._runtime_stats[job_id] = {
            "active_transfers": 0,
            "current_file": None,
            "current_file_bytes": 0,
            "current_file_total": 0,
            "speed_bps": 0.0,
            "network_state": "online",
            "retry_in_sec": 0,
            "retry_attempt": 0,
        }
        self.store.update_job_status(job_id, "running")
        self._progress[job_id] = TransferProgress(time.monotonic())
        self.events.publish("job_status", {"job_id": job_id, "status": "running"})

        task = asyncio.create_task(self._run_job(job, stop_ev), name=f"job-{job_id}")
        self._tasks[job_id] = task

    async def wait_job(self, job_id: str, timeout: float | None = None) -> None:
        task = self._tasks.get(job_id)
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)

    async def pause_job(self, job_id: str) -> None:
        stop_ev = self._stop_flags.get(job_id)
        if stop_ev is not None:
            stop_ev.set()
            self._capacity_changed.set()
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            # Cancelling an asyncio wrapper does not stop a synchronous iCloud
            # transfer running in a thread. Drain claimed files before resuming.
            await asyncio.shield(task)
        job = self.store.get_job(job_id)
        if job and job.status not in ("completed", "cancelled", "paused_auth"):
            self.store.update_job_status(job_id, "paused")
            self.events.publish("job_status", {"job_id": job_id, "status": "paused"})

    async def cancel_job(self, job_id: str) -> None:
        self._cancel_flags[job_id] = True
        stop_ev = self._stop_flags.get(job_id)
        if stop_ev is not None:
            stop_ev.set()
            self._capacity_changed.set()
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            await asyncio.shield(task)
        self.store.update_job_status(job_id, "cancelled")
        self.events.publish("job_status", {"job_id": job_id, "status": "cancelled"})

    async def retry_failed(
        self, job_id: str, item_ids: list[int] | None = None, *, confirm_resend: bool = False
    ) -> int:
        await self._validate_account(job_id)
        job = self.store.get_job(job_id)
        if job is None or job.status == "cancelled" or self._cancel_flags.get(job_id):
            raise ValueError("Задача отменена. Создайте новую задачу копирования.")
        if self.audit and (self.has_running_jobs() or self.catalog_busy()):
            raise ValueError("Приостановите передачу и дождитесь завершения сверки.")
        count = self.store.requeue_failed_items(job_id, item_ids, confirm_resend=confirm_resend)
        if count > 0 and not self.is_running(job_id):
            await self.start_job(job_id)
        return count

    async def resume_paused_auth_jobs(self, account_key: str | None = None) -> list[str]:
        """Automatically resume any jobs that paused waiting for 2FA."""
        resumed: list[str] = []
        for job in self.store.list_jobs():
            if (
                job.status == "paused_auth"
                and job.service == self.backend.service_name
                and json.loads(job.config_json).get("account_key") == account_key
            ):
                await self.start_job(job.id)
                resumed.append(job.id)
                if self.audit:
                    break
        return resumed

    async def pause_all(self) -> None:
        for job_id, flag in self._stop_flags.items():
            if self.is_running(job_id):
                flag.set()
        await asyncio.gather(*(self.pause_job(jid) for jid in self._tasks if self.is_running(jid)))

    async def shutdown(self) -> None:
        await self.pause_all()
        self._sleep_guard.release()

    # ------------------------------------------------------------------
    # Internal worker loop
    # ------------------------------------------------------------------
    def _compute_backoff(self, retry_count: int, retry_after: float | None = None) -> float:
        if retry_after is not None and retry_after > 0:
            return retry_after
        exp = self.base_backoff_sec * (2 ** max(0, retry_count - 1))
        jitter = random.uniform(0.0, min(0.25 * exp, 1.0)) if self.base_backoff_sec > 0 else 0.0
        return min(exp + jitter, self.max_backoff_sec)

    async def _run_job(self, job: JobRecord, stop_ev: asyncio.Event) -> None:
        job_id = job.id
        if self.settings.prevent_sleep:
            self._sleep_guard.acquire()
        review = self.audit if job.direction == "upload" else None
        prepared = False

        async def inspect_queue(final: bool) -> bool:
            nonlocal auth_paused
            if not review:
                return False
            stats = self._runtime_stats[job_id]
            stats["audit_phase"] = "final" if final else "prepare"
            try:
                return await review(job, final, stop_ev)
            except AuthExpiredError:
                auth_paused = True
                self.events.publish("auth_expired", {"job_id": job_id})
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
        reporter = asyncio.create_task(self._report_progress(job_id))

        async def _worker_process(item: ItemRecord) -> None:
            nonlocal auth_paused
            self._item.set(item.id)
            try:
                await self._transfer_single_item(
                    job_id, direction, item, job.target_root
                )
            except AuthExpiredError as exc:
                auth_paused = True
                fmt = format_error(exc)
                self.store.update_item_status(
                    item.id,
                    "queued",
                    error_code=fmt.code,
                    error_user_message=fmt.user_message,
                    error_message=fmt.technical_detail,
                )
                self.store.update_job_status(job_id, "paused_auth")
                self._runtime_stats[job_id]["network_state"] = "auth_expired"
                self.events.publish(
                    "auth_expired",
                    {
                        "job_id": job_id,
                        "message": fmt.user_message,
                        "http_status": fmt.http_status,
                    },
                )
                stop_ev.set()
            finally:
                self._confirming.pop(item.id, None)
                self._progress[job_id].finish(item.id)

        def released(task: asyncio.Task[None]) -> None:
            nonlocal worker_failed
            # A failed checkpoint must never turn into a successful, empty queue.
            if task.cancelled() or task.exception() is not None:
                worker_failed = True
                stop_ev.set()
                logger.error("Transfer worker stopped unexpectedly, pausing the queue")
            active_tasks.discard(task)
            self._inflight -= 1
            self._runtime_stats[job_id]["active_transfers"] = len(active_tasks)
            self._capacity_changed.set()

        try:
            while not stop_ev.is_set():
                # Throttling applies to new requests too, including other queued files.
                remaining = self._rate_limited_until - time.monotonic()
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
                mode = self.settings.concurrency
                if mode == "auto":
                    if not self._unavailable_streak:
                        previous = self._adaptive.limit
                        self._adaptive.sample(
                            time.monotonic(), self.settings.speed_limit_mbps,
                            upload=direction == "upload",
                        )
                        if previous < self._adaptive.limit:
                            self.events.publish("auto_growth", {"limit": self._adaptive.limit})
                    senders = self._inflight - len(self._confirming)
                    full = senders >= self._adaptive.limit or self._inflight >= MAX_AUTO_INFLIGHT
                else:
                    full = len(active_tasks) >= mode
                if direction == "upload":
                    self._upload_jobs.add(job_id)
                    self._measure_level()
                # After a 503 admit one probe across all jobs, even in manual mode.
                if full or (self._unavailable_streak and self._inflight):
                    self._capacity_changed.clear()
                    try:
                        await asyncio.wait_for(self._capacity_changed.wait(), 1.0)
                    except TimeoutError:
                        pass
                    continue

                item = self.store.get_next_runnable_item(
                    job_id, probing=bool(self._unavailable_streak),
                )
                if item is not None:
                    if review and item.upload_uncertain and not (
                        item.pending_master_id and item.pending_asset_id
                        and isinstance(self.backend, RegisteredUploadBackend)
                    ) and not (
                        item.last_error_code == "RegistrationCheck"
                        and isinstance(self.backend, RegistrationCheckBackend)
                    ):
                        self.store.update_item_status(item.id, "verifying")
                        continue
                    self.store.update_item_status(item.id, "in_progress")
                    self._inflight += 1
                    task = asyncio.create_task(_worker_process(item))
                    active_tasks.add(task)
                    self._runtime_stats[job_id]["active_transfers"] = len(active_tasks)
                    task.add_done_callback(released)
                    continue

                if active_tasks:
                    await asyncio.wait(active_tasks, return_when=asyncio.FIRST_COMPLETED)
                    continue

                # Check if any items are waiting for retry_wait backoff
                soonest = self.store.get_soonest_retry_time(job_id)
                if soonest is not None:
                    now = datetime.now(UTC)
                    due = datetime.fromisoformat(soonest)
                    wait_s = max(0.01, (due - now).total_seconds())
                    self._runtime_stats[job_id]["retry_in_sec"] = round(wait_s, 1)
                    self.events.publish(
                        "retry_waiting",
                        {"job_id": job_id, "wait_seconds": round(wait_s, 1)},
                    )
                    try:
                        await asyncio.wait_for(
                            stop_ev.wait(), timeout=min(wait_s, self.health_poll_sec)
                        )
                    except TimeoutError:
                        pass
                    # If network was marked offline, probe health before retrying
                    if self._runtime_stats[job_id].get("network_state") == "offline":
                        if (
                            not stop_ev.is_set()
                            and time.monotonic() >= self._rate_limited_until
                            and await self.backend.health_check()
                        ):
                            self._runtime_stats[job_id]["network_state"] = "online"
                            self.events.publish("network_online", {"job_id": job_id})
                    continue

                self._upload_jobs.discard(job_id)
                self._measure_level()
                # Only a newly reconciled Live Photo still can release another component.
                if await inspect_queue(True):
                    continue
                break

            if active_tasks:
                await asyncio.gather(*active_tasks, return_exceptions=True)

            if worker_failed:
                self._runtime_stats[job_id]["worker_failed"] = True
                self.store.recover_interrupted_jobs(job_id)
            if self._cancel_flags.get(job_id):
                self.store.update_job_status(job_id, "cancelled")
            elif auth_paused:
                self.store.update_job_status(job_id, "paused_auth")
            elif stop_ev.is_set():
                self.store.update_job_status(job_id, "paused")
                self.events.publish("job_status", {"job_id": job_id, "status": "paused"})
            else:
                self.store.update_job_status(job_id, "completed")
                self.events.publish("job_status", {"job_id": job_id, "status": "completed"})
        except asyncio.CancelledError:
            stop_ev.set()
            await asyncio.gather(*active_tasks, return_exceptions=True)
            self.store.recover_interrupted_jobs(job_id)
            raise
        finally:
            self._upload_jobs.discard(job_id)
            self._measure_level()
            reporter.cancel()
            await asyncio.gather(reporter, return_exceptions=True)
            self._progress.pop(job_id, None)
            self._runtime_stats[job_id].update(current_file=None, speed_bps=0.0)
            if not any(self.is_running(jid) for jid in self._tasks if jid != job_id):
                self._sleep_guard.release()

    async def _transfer_single_item(
        self,
        job_id: str,
        direction: str,
        item: ItemRecord,
        target_root: str,
    ) -> None:
        started_at = utc_now_iso()
        t0 = time.monotonic()
        attempt_no = item.retry_count + 1
        bytes_done_ref = [0]
        # A retry may be the first actual send (e.g. a failed URL reservation).
        # Track only progress callbacks, not the final size of a resumed download.
        sent = self._sent_ranges.setdefault(job_id, {})
        span: tuple[int, int] | None = None
        completed = False

        stats = self._runtime_stats[job_id]
        progress = self._progress[job_id]
        progress.begin(item.id, item.filename, item.total_size_bytes, t0)
        last_report = float("-inf")
        last_done = -1

        def _on_progress(done: int, total: int, *, offset: int = 0) -> None:
            nonlocal last_report, last_done, span
            now = time.monotonic()
            delta = progress.update(item.id, done, total, offset, now)
            if self.settings.concurrency == "auto":
                self._adaptive.record(delta)
            if delta:
                span = (span[0] if span else done - delta, done)
            bytes_done_ref[0] += delta
            # Keep byte accounting exact but avoid one cross-thread SSE call per chunk.
            if done == last_done or (done != total and now - last_report < 0.2):
                return
            last_report, last_done = now, done
            self.events.publish(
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
                    result = await self._execute_upload(item, _on_progress)
                except LLLargeError as exc:
                    if exc.upload_uncertain:
                        self.store.mark_upload_uncertain(item.id)
                    raise
                if result is None:
                    still_confirmed = True
                else:
                    self.store.update_item_status(
                        item.id,
                        "completed",
                        remote_asset_id=result.remote_asset_id,
                        companion_remote_asset_id=result.companion_remote_asset_id,
                        clear_error=True,
                    )
            else:
                written = await self._execute_download(item, _on_progress, Path(target_root))
                bytes_done_ref[0] = written
                self.store.update_item_status(item.id, "completed", clear_error=True)

            completed = True
            self.store.record_attempt(
                item_id=item.id,
                attempt_no=attempt_no,
                started_at=started_at,
                finished_at=utc_now_iso(),
                http_status=200,
                error_class="none",
                bytes_transferred=bytes_done_ref[0],
                detail="still confirmed" if still_confirmed else "ok",
            )
            if t0 >= self._rate_limited_until and self._unavailable_streak:
                self._unavailable_streak = 0
                self.events.publish("network_online", {"job_id": job_id})
            stats.update(network_state="online", retry_in_sec=0, http_status=None)
            # Count each freshly sent component once, after verification. A restored
            # receipt or a read-only reconciliation contributes no new payload.
            if (direction == "upload" and bytes_done_ref[0]
                    and isinstance(self.backend, UploadFeedbackBackend)):
                # A tuning failure must never cause a completed write to be replayed.
                with suppress(Exception):
                    self.backend.record_confirmed_upload(bytes_done_ref[0], t0)
            if self.settings.concurrency == "auto":
                self._adaptive.confirmed(bytes_done_ref[0], t0)
            if still_confirmed:
                self._measure_level()
                return
            self.events.publish(
                "item_completed",
                {"job_id": job_id, "item_id": item.id, "filename": item.filename,
                 "confirmed_bytes": item.total_size_bytes, "direction": direction},
            )
            self._measure_level()

        except RequestDeferred as exc:
            # Another worker already recorded this outage. Preserve any uncertain
            # write and wait without consuming one of this file's network retries.
            delay = max(0.05, self.service_wait(), exc.retry_after or 0)
            next_at = datetime.now(UTC) + timedelta(seconds=delay)
            self.store.update_item_status(
                item.id, "retry_wait", next_retry_at=next_at.isoformat(timespec="milliseconds"),
                error_code="RegistrationDeferred" if exc.registration_saved else "RequestDeferred",
            )
        except ConfirmationDeferred:
            # No bytes sent, or the receipt was checkpointed before the next poll.
            self.store.update_item_status(item.id, "queued")
        except sqlite3.Error:
            # Keep in_progress intact. Recovery must treat a lost receipt as uncertain.
            raise
        except AuthExpiredError:
            self.store.record_attempt(
                item_id=item.id,
                attempt_no=attempt_no,
                started_at=started_at,
                finished_at=utc_now_iso(),
                http_status=401,
                error_class="auth_expired",
                bytes_transferred=bytes_done_ref[0],
                detail="Session expired / 2FA required",
            )
            raise

        except (RateLimitError, TransientNetworkError) as exc:
            fmt = format_error(exc)
            shared = exc.http_status == 503 or isinstance(exc, RateLimitError)
            if shared:
                delay = self.defer_requests(exc, attempt_no)
            else:
                delay = self._compute_backoff(attempt_no, retry_after=exc.retry_after)
                if self.settings.concurrency == "auto":
                    self._adaptive.reduce(
                        time.monotonic(), cooldown=delay + 10, http=exc.http_status,
                    )
            self.store.record_attempt(
                item_id=item.id,
                attempt_no=attempt_no,
                started_at=started_at,
                finished_at=utc_now_iso(),
                http_status=fmt.http_status,
                error_class=fmt.error_class,
                bytes_transferred=bytes_done_ref[0],
                detail=fmt.technical_detail,
            )
            if self.audit and exc.upload_uncertain and item.id not in self._confirming:
                reason = "ServiceUnavailableError" if fmt.http_status == 503 else fmt.code
                if (exc.registration_check_available and fmt.http_status == 503
                        and isinstance(self.backend, RegistrationCheckBackend)):
                    # Keep upload_uncertain. Only a read is allowed after the global cooldown.
                    self.store.update_item_status(
                        item.id, "retry_wait", error_code="RegistrationCheck",
                        next_retry_at=(datetime.now(UTC) + timedelta(seconds=delay)).isoformat(
                            timespec="milliseconds"
                        ),
                    )
                    self.events.publish("registration_cache", {"action": "scheduled"})
                else:
                    self.store.update_item_status(item.id, "verifying", error_code=reason)
                self.events.publish("network_offline", {
                    "job_id": job_id, "item_id": item.id, "http_status": fmt.http_status,
                    "retry_in_sec": round(delay, 1), "message": fmt.user_message,
                    "attempt": attempt_no,
                })
            elif attempt_no >= self.max_retries:
                self.store.update_item_status(
                    item.id,
                    "failed",
                    retry_count=attempt_no,
                    error_code=fmt.code,
                    error_user_message=f"{fmt.user_message} (после {attempt_no} попыток).",
                    error_message=fmt.technical_detail,
                )
                self.events.publish(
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
                next_at = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat(
                    timespec="milliseconds"
                )
                self.store.update_item_status(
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
                self.events.publish(
                    "network_offline",
                    {
                        "job_id": job_id,
                        "item_id": item.id,
                        "attempt": attempt_no,
                        "confirming": item.id in self._confirming,
                        "retry_in_sec": round(delay, 1),
                        "message": fmt.user_message,
                        "http_status": fmt.http_status,
                    },
                )

        except Exception as exc:
            fmt = format_error(exc)
            self.store.record_attempt(
                item_id=item.id,
                attempt_no=attempt_no,
                started_at=started_at,
                finished_at=utc_now_iso(),
                http_status=fmt.http_status,
                error_class=fmt.error_class,
                bytes_transferred=bytes_done_ref[0],
                detail=fmt.technical_detail,
            )
            if self.audit and getattr(exc, "upload_uncertain", False):
                reason = "ConfirmationTimeout" if isinstance(exc, ConfirmationTimeout) else fmt.code
                if fmt.http_status == 409:
                    reason = "UploadConflict"
                self.store.update_item_status(item.id, "verifying", error_code=reason)
                self.events.publish("audit_pending", {
                    "item_id": item.id, "http_status": fmt.http_status,
                })
                return
            self.store.update_item_status(
                item.id,
                "failed",
                retry_count=attempt_no,
                error_code=fmt.code,
                error_user_message=fmt.user_message,
                error_message=fmt.technical_detail,
            )
            self.events.publish(
                "item_failed",
                {
                    "job_id": job_id,
                    "item_id": item.id,
                    "filename": item.filename,
                    "user_message": fmt.user_message,
                    "http_status": fmt.http_status,
                },
            )
        finally:
            if span:
                start, end = span
                if item.id in sent:
                    prev_start, prev_end = sent[item.id]
                    repeated = min(prev_end, end) - max(prev_start, start)
                    if repeated > 0:
                        self.events.publish("retry_bytes", {"bytes": repeated})
                    start, end = min(prev_start, start), max(prev_end, end)
                if not completed:
                    sent[item.id] = (start, end)
            if completed:
                # A confirmed Live Photo still and its video are distinct transfers.
                sent.pop(item.id, None)

    async def _execute_upload(self, item: ItemRecord, on_progress: Any) -> UploadResult | None:
        """Issue one registered component. None means the confirmed still yielded to the MOV."""
        stop = self._stop_flags[item.job_id]
        admitted_after = self._rate_limited_until

        def can_send() -> bool:
            # An old worker must not become a second probe after a new cooldown expires.
            return (not stop.is_set() and self._rate_limited_until <= admitted_after
                    and time.monotonic() >= self._rate_limited_until)

        primary = Path(item.primary_path)
        sources = [(primary, item.sha256)]
        if item.item_kind == "live_photo_pair":
            if not item.companion_path:
                raise PermanentAssetError("Missing Live Photo companion path")
            companion = Path(item.companion_path)
            sources.append((companion, item.companion_sha256))
        snapshots = []
        for path, expected in sources:
            info = to_os_path(path).stat()
            snapshots.append((path, info))
            cached = self.store.get_cached_hash(
                normalize_path_key(path), info.st_size, info.st_mtime_ns
            )
            if expected and (cached is None or item.upload_uncertain):
                cached = await asyncio.to_thread(compute_sha256_streaming, path)
            if expected and cached != expected:
                raise PermanentAssetError(
                    "Source changed after scan",
                    user_message="Файл изменился после анализа. Повторите анализ папки.",
                )
        if not can_send():
            raise ConfirmationDeferred
        pair = item.item_kind == "live_photo_pair"
        staged = pair and isinstance(self.backend, RegisteredUploadBackend)
        video = staged and bool(item.remote_asset_id)
        size = item.total_size_bytes
        if staged:
            # Only the current component's receipt, original size and hash belong to this
            # registration. A confirmed frame is an offset, never newly transferred bytes.
            if sum(info.st_size for _, info in snapshots) != item.total_size_bytes:
                raise PermanentAssetError("Live Photo size changed after scan")
            size = snapshots[int(video)][1].st_size
            offset = snapshots[0][1].st_size if video else 0
            sources = [sources[int(video)]]

            def progress(done: int, _total: int) -> None:
                on_progress(offset + done, item.total_size_bytes, offset=offset)

            if offset:
                progress(0, size)
        else:
            progress = on_progress
        result = await self._send_or_reconcile(item, sources, progress, can_send)
        if isinstance(result, UploadReceipt):
            self._check_upload_sources(snapshots)
            if not item.pending_asset_id:
                self.store.remember_upload_receipt(item.id, result.master_id, result.asset_id)
            self._confirming[item.id] = item.job_id
            self._progress[item.job_id].finish(item.id)
            self._capacity_changed.set()
            if not can_send():
                raise ConfirmationDeferred
            assert isinstance(self.backend, RegisteredUploadBackend)
            started = time.monotonic()
            outcome = "failed"
            try:
                result = await self.backend.confirm_upload(result, size, can_poll=can_send)
                outcome = "confirmed"
            except (ConfirmationDeferred, RequestDeferred):
                outcome = "deferred"
                raise
            except ConfirmationTimeout:
                outcome = "timeout"
                raise
            finally:
                self.events.publish("confirmation_result", {
                    "outcome": outcome, "seconds": time.monotonic() - started,
                })
        self._check_upload_sources(snapshots)
        expected = sources[0][1]
        if (
            not result.verified
            or not result.remote_asset_id.strip()
            or (pair and not staged and not result.companion_remote_asset_id)
            or (video and item.remote_asset_id == result.remote_asset_id)
            or result.remote_size_bytes != size
            or (
                result.remote_checksum and expected
                and re.fullmatch(r"[0-9a-fA-F]{64}", result.remote_checksum)
                and result.remote_checksum.lower() != expected
            )
        ):
            error = PermanentAssetError(
                "Unconfirmed upload or metadata mismatch",
                user_message="Загрузка не подтверждена. Проверьте оригинал в облаке.",
            )
            error.upload_uncertain = True
            raise error
        if staged:
            if not video:
                self.store.queue_live_video(item.id, result.remote_asset_id)
                return None
            assert item.remote_asset_id
            return UploadResult(
                remote_asset_id=item.remote_asset_id,
                companion_remote_asset_id=result.remote_asset_id,
                remote_size_bytes=item.total_size_bytes,
            )
        return result

    @staticmethod
    def _check_upload_sources(snapshots: list[tuple[Path, os.stat_result]]) -> None:
        for path, before in snapshots:
            try:
                after = to_os_path(path).stat()
                stable = (
                    os.path.samestat(before, after)
                    and before.st_mtime_ns == after.st_mtime_ns
                    and before.st_size == after.st_size
                )
            except OSError:
                stable = False
            if not stable:
                error = PermanentAssetError(
                    "Upload source changed during transfer",
                    user_message="Исходник изменился при копировании. Проверьте копию в iCloud.",
                )
                error.upload_uncertain = True
                raise error

    async def _send_or_reconcile(
        self, item: ItemRecord, sources: list[tuple[Path, str | None]], on_progress: Any,
        can_send: Callable[[], bool],
    ) -> UploadResult | UploadReceipt:
        primary = sources[0][0]
        if (item.pending_master_id and item.pending_asset_id
                and isinstance(self.backend, RegisteredUploadBackend)):
            return UploadReceipt(item.pending_master_id, item.pending_asset_id)
        if item.upload_uncertain:
            # The server may have committed before the process lost its response.
            # With a durable still ID only the video could have been in flight.
            video_pending = len(sources) == 2 and bool(item.remote_asset_id)
            path, digest = sources[1 if video_pending else 0]
            size = to_os_path(path).stat().st_size
            found = None
            if item.last_error_code == "RegistrationCheck":
                if digest and isinstance(self.backend, RegistrationCheckBackend):
                    found = await self.backend.check_registration(
                        path.name, size, digest, can_poll=can_send,
                    )
                self.events.publish("registration_cache", {
                    "action": "verified" if found else "unresolved",
                })
                if not found:
                    error = PermanentAssetError(
                        "Registration needs final verification", code="UploadUnconfirmed",
                    )
                    error.upload_uncertain = True
                    raise error
            elif digest:
                found = await self.backend.find_uploaded_file(path.name, size, digest)
            if not found or not found.strip():
                raise PermanentAssetError(
                    "No verified original after interruption",
                    code="UploadUnconfirmed",
                    user_message=(
                        f"После сбоя не удалось подтвердить копию «{path.name}». "
                        "Проверьте iCloud. «Повторить все» повторит только проверку этого файла."
                    ),
                )
            if len(sources) == 1 or video_pending:
                return UploadResult(
                    remote_asset_id=(item.remote_asset_id or found) if video_pending else found,
                    companion_remote_asset_id=found if video_pending else None,
                    remote_size_bytes=item.total_size_bytes if video_pending else size,
                )
            # The backend must persist the still ID before sending the video.
            self.store.update_item_status(item.id, "in_progress", remote_asset_id=found)
            item.remote_asset_id = found
        if len(sources) == 2:  # Legacy backend handles both parts in a single call.
            if not can_send():
                raise ConfirmationDeferred
            # A confirmed still contributes to pair progress but is not sent again.
            offset = to_os_path(primary).stat().st_size if item.remote_asset_id else 0
            if offset:
                on_progress(offset, item.total_size_bytes, offset=offset)
            return await self.backend.upload_live_photo_pair(
                primary,
                sources[1][0],
                content_identifier=item.content_identifier,
                confirmed_still_id=item.remote_asset_id,
                on_still_confirmed=lambda remote_id: self.store.update_item_status(
                    item.id, "in_progress", remote_asset_id=remote_id
                ),
                on_progress=lambda done, total: on_progress(done, total, offset=offset),
            )
        if isinstance(self.backend, ManagedUploadBackend):
            return await self.backend.register_upload(
                primary, on_progress=on_progress, can_send=can_send,
            )
        if isinstance(self.backend, RegisteredUploadBackend):
            return await self.backend.register_upload(primary, on_progress=on_progress)
        return await self.backend.upload_file(primary, on_progress=on_progress)

    async def _execute_download(
        self, item: ItemRecord, on_progress: Any, target_root: Path
    ) -> int:
        if not item.remote_asset_id:
            raise PermanentAssetError("Missing remote_asset_id for download item.")
        dest = Path(item.primary_path)
        if dest.parent.resolve() != target_root or download_filename(dest.name) != dest.name:
            raise PermanentAssetError("Invalid download target")
        dest.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest.with_name(dest.name + ".lllarge.part")
        if os.path.lexists(dest):
            raise PermanentAssetError(
                "Destination already exists",
                user_message="Файл уже существует. Повторите анализ для выбора свободного имени.",
            )
        try:
            guard = part_path.open("xb")
        except FileExistsError:
            _check_part(part_path)
            guard = part_path.open("rb")
            created = False
        else:
            created = True
        # Bind ownership to the opened file, not a second lookup of its name.
        # Keeping the handle open also prevents replacement on Windows.
        comparable = item.sha256 and re.fullmatch(r"[0-9a-fA-F]{64}", item.sha256)
        digest = None
        with guard:
            part = _check_part(part_path, os.fstat(guard.fileno()))
            identity = f"{part.st_dev}:{part.st_ino}"
            if created:
                self.store.remember_download_part(item.id, identity)
            elif not part.st_ino or not self.store.owns_download_part(item.id, identity):
                raise PermanentAssetError(
                    "Unknown partial file",
                    user_message="Найдена чужая часть загрузки. Повторите анализ папки.",
                )
            resume_offset = part.st_size if part.st_size < item.total_size_bytes else 0

            # Exclude an existing partial file from the throughput sample.
            def progress(done: int, total: int) -> None:
                on_progress(done, total, offset=resume_offset)

            # A crash can occur after the final byte but before publication.
            if comparable and item.sha256 and part.st_size == item.total_size_bytes > 0:
                candidate = await asyncio.to_thread(compute_sha256_streaming, part_path)
                current = _check_part(part_path, part)
                if current.st_mtime_ns != part.st_mtime_ns or current.st_size != part.st_size:
                    raise PermanentAssetError("Partial changed during verification")
                if candidate == item.sha256.lower():
                    digest = candidate
            if digest:
                written = part.st_size
            else:
                written = await self.backend.download_asset(
                    item.remote_asset_id,
                    part_path,
                    resume_offset=resume_offset,
                    live_video=item.item_kind == "live_photo_video",
                    expected_fingerprint=item.remote_fingerprint,
                    on_progress=progress,
                )

        # Verify expected size when known
        received = _check_part(part_path, part)
        actual = received.st_size
        if actual != written or not actual or (
            item.total_size_bytes > 0 and actual != item.total_size_bytes
        ):
            raise TransientNetworkError(
                f"Incomplete download: expected {item.total_size_bytes} bytes, "
                f"got {actual}."
            )
        if digest and received.st_mtime_ns != part.st_mtime_ns:
            raise PermanentAssetError("Partial changed after verification")
        if not digest and (comparable or item.remote_fingerprint):
            digest = await asyncio.to_thread(compute_sha256_streaming, part_path)
            if comparable and item.sha256 and digest != item.sha256.lower():
                raise TransientNetworkError("Downloaded SHA-256 mismatch")

        # Atomic rename into final path
        if (
            os.path.lexists(dest)
            or dest.parent.resolve() != target_root
            or _check_part(part_path, part).st_size != actual
        ):
            raise PermanentAssetError(
                "Download target changed during transfer",
                user_message="Путь назначения изменился. Повторите анализ папки.",
            )
        _publish_download(part_path, dest, received, item.captured_at)
        if digest and item.remote_fingerprint and not comparable:
            self.store.remember_resource_hash(item, actual, digest)

        return written
