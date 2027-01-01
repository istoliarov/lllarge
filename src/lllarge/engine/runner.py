"""Resilient TransferEngine with SQLite checkpoints, backoff, network recovery, and PAUSED_AUTH."""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from lllarge.backends.base import (
    CloudBackend,
    ManagedUploadBackend,
    RequestOutcome,
    UploadProbeBackend,
)
from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.engine.adaptive import HOLD_SECONDS, RECOVERY_STEP, RECOVERY_WINDOW, AdaptiveLimit
from lllarge.engine.attempt import transfer_item
from lllarge.engine.events import EventBus
from lllarge.engine.progress import TransferProgress
from lllarge.engine.scheduler import MAX_AUTO_INFLIGHT, run_job
from lllarge.errors import (
    RequestDeferred,
    TransientNetworkError,
)
from lllarge.i18n import tr
from lllarge.models import ItemRecord, JobRecord
from lllarge.platform.power import SleepInhibitor

__all__ = ["MAX_AUTO_INFLIGHT", "TransferEngine"]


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
        self.preflight_changed = asyncio.Event()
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
            now,
            self._report_decrease,
            probes=self.backend if isinstance(self.backend, UploadProbeBackend) else None,
            cautious_until=now + max(0, min(RECOVERY_WINDOW, last + RECOVERY_WINDOW - wall)),
            hold_until=now + max(0, min(HOLD_SECONDS, until - wall)),
        )
        if self.settings.concurrency == "auto" and (
            now < self._rate_limited_until or self._unavailable_streak
        ):
            control.reduce(
                now,
                cooldown=max(0, self._rate_limited_until - now) + self._recovery_delay(),
                throttled=True,
                http=self._throttle_status,
                new_outage=False,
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
            self.events.publish(
                "transfer_level",
                {
                    "auto": auto,
                    "limit": level[1] if level else 0,
                },
            )

    def _report_decrease(self, reason: str, old: int, new: int, http: int | None) -> None:
        self.events.publish(
            "auto_reduced",
            {
                "reason": reason,
                "previous": old,
                "limit": new,
                "http_status": http,
            },
        )

    def _observe_request(
        self,
        stage: str,
        seconds: float,
        outcome: RequestOutcome,
        waited: float,
    ) -> None:
        if stage.startswith("registration_"):
            action = stage.removeprefix("registration_")
            self.events.publish("registration_cache", {"action": action})
            return
        self.events.publish(
            "upload_deferred" if outcome.deferred else "upload_stage",
            {
                "stage": "bytes" if stage == "upload" else stage,
                "seconds": seconds,
                "waited": waited,
                "status": outcome.status,
                "http_status": outcome.http_status,
                "response_status": outcome.response_status,
                "server_code": outcome.server_code,
                "header_after": outcome.header_after,
                "body_after": outcome.body_after,
                "service": outcome.service,
                "starts": outcome.starts,
                "gap_ms": outcome.gap_ms,
                "start_gap_ms": outcome.start_gap_ms,
                "registration_hint": outcome.registration_hint,
                "response_kind": outcome.response_kind,
                "response_bytes": outcome.response_bytes,
                "pace_change": outcome.pace_change,
                "confirmed_bps": outcome.confirmed_bps,
                "item_id": self._item.get(),
                "windows": outcome.windows,
            },
        )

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

    def set_review_deadline(self, job_id: str, deadline: float) -> None:
        self._runtime_stats[job_id]["review_at"] = deadline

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
                stats.update(
                    current_file=first["filename"],
                    current_file_bytes=first["bytes_done"],
                    current_file_total=first["total_bytes"],
                )
            auto = self.settings.concurrency == "auto"
            stats["auto_concurrency"] = auto
            stats["transfer_limit"] = self._effective_limit()
            stats["auto_hold_sec"] = max(0, round(self._adaptive.hold_until - now)) if auto else 0
            remaining = self._rate_limited_until - now
            if remaining > 0:
                stats.update(
                    network_state="server_wait",
                    retry_in_sec=round(remaining, 1),
                    http_status=self._throttle_status,
                )
            elif self._unavailable_streak:
                stats.update(network_state="recovering", retry_in_sec=0, http_status=503)
        return stats

    async def _report_progress(self, job_id: str) -> None:
        # One consistent snapshot for all parallel items, without scanning SQLite.
        while True:
            await asyncio.sleep(0.5)
            self.events.publish(
                "job_runtime",
                {
                    "job_id": job_id,
                    "runtime": self.get_runtime_stats(job_id),
                },
            )

    def is_running(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        return task is not None and not task.done()

    def has_running_jobs(self) -> bool:
        return any(not task.done() for task in self._tasks.values())

    def close_job(self, job_id: str) -> None:
        if self.is_running(job_id):
            raise ValueError(tr("msg.wait_transfer"))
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
                    not self._unavailable_streak
                    and now >= self._rate_limited_until
                    and (self._last_503 is None or now - self._last_503 > RECOVERY_STEP)
                )
                self._last_503 = now
                self._unavailable_streak = min(10, self._unavailable_streak + 1)
            delay = max(
                exc.retry_after or 0, self._compute_backoff(max(attempt, self._unavailable_streak))
            )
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
                now,
                cooldown=delay + self._recovery_delay(),
                throttled=True,
                http=exc.http_status,
                new_outage=new_outage,
            )
            if exc.http_status == 503 and new_outage:
                wall = time.time()
                hold = max(0.0, self._adaptive.hold_until - now)
                self.store.remember_auto_recovery(
                    self.backend.service_name,
                    wall,
                    wall + hold if hold else 0,
                )
                if hold:
                    self.events.publish(
                        "auto_hold",
                        {
                            "previous": previous,
                            "minutes": max(1, round(hold / 60)),
                        },
                    )
        self._measure_level()
        return delay

    async def _validate_account(self, job_id: str) -> None:
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"Job not found: {job_id}")
        if job.service != self.backend.service_name:
            raise ValueError(tr("msg.wrong_service"))
        account_key = json.loads(job.config_json).get("account_key")
        if not account_key:
            return
        auth = await self.backend.get_auth_state(
            include_quota=job.direction == "upload" and job.status == "ready"
        )
        if not auth.authenticated or auth.account_key != account_key:
            raise ValueError(tr("msg.wrong_account"))
        if (
            job.direction == "upload"
            and job.status == "ready"
            and auth.quota
            and job.transfer_bytes > auth.quota.available_bytes
        ):
            raise ValueError(tr("msg.storage_full"))

    async def start_job(
        self, job_id: str, *, deep: bool = False, smart_revision: str | None = None
    ) -> None:
        await self._validate_account(job_id)
        if self.is_running(job_id):
            return
        job = self.store.get_job(job_id)
        assert job is not None
        config = json.loads(job.config_json)
        if config.get("smart_switch"):
            from lllarge.scanner.smart_plan import validate_plan

            await asyncio.to_thread(validate_plan, self.store, job_id, config, smart_revision)
            await self._validate_account(job_id)
            job = self.store.get_job(job_id)
            if not job or self.is_running(job_id):
                raise ValueError(tr("msg.cannot_start"))
        if self.catalog_busy() or (self.audit and self.has_running_jobs()):
            raise ValueError(tr("msg.wait_verification"))
        if job.status not in ("ready", "paused", "paused_auth", "completed"):
            raise ValueError(tr("msg.cannot_start"))

        if deep and (job.direction != "upload" or job.status != "completed" or job.queued_items):
            raise ValueError(tr("msg.cannot_start"))
        if job.direction == "upload" and job.status in ("ready", "completed"):
            mode = (
                "auto" if job.status == "ready" or job.queued_items else "deep" if deep else "check"
            )
            self.store.begin_review(job_id, mode)
        if not self.has_running_jobs() and not self.service_wait() and not self._unavailable_streak:
            self._adaptive = self._new_adaptive(time.monotonic())
        stop_ev = asyncio.Event()
        self._stop_flags[job_id] = stop_ev
        self._cancel_flags[job_id] = False
        self._runtime_stats[job_id] = {
            "review_only": bool(
                self.audit
                and job.direction == "upload"
                and self.store.review_state(job_id)["mode"] != "auto"
            ),
            "active_transfers": 0,
            "current_file": None,
            "current_file_bytes": 0,
            "current_file_total": 0,
            "speed_bps": 0.0,
            "network_state": "online",
            "retry_in_sec": 0,
            "retry_attempt": 0,
        }
        if config.get("smart_switch"):
            with self.store.transaction() as conn:
                conn.execute("UPDATE smart_plans SET confirmed=1 WHERE job_id=?", (job_id,))
        self.store.update_job_status(job_id, "running")
        self._progress[job_id] = TransferProgress(time.monotonic())
        self.events.publish("job_status", {"job_id": job_id, "status": "running"})

        task = asyncio.create_task(run_job(self, job, stop_ev), name=f"job-{job_id}")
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
            raise ValueError(tr("msg.canceled"))
        running = self.is_running(job_id)
        if running:
            if job.status != "running" or self._stop_flags[job_id].is_set():
                raise ValueError(tr("msg.wait_task"))
            # The active scheduler owns both the initial listing and the queue.
            # A final or read-only review must never gain new work behind its back.
            stats = self._runtime_stats[job_id]
            if stats.get("audit_phase") == "final" or stats["review_only"]:
                raise ValueError(tr("msg.retry_after_review"))
            if confirm_resend:
                raise ValueError(tr("msg.pause_and_wait"))
        elif self.audit and (self.has_running_jobs() or self.catalog_busy()):
            raise ValueError(tr("msg.wait_verification"))
        count = self.store.requeue_failed_items(job_id, item_ids, confirm_resend=confirm_resend)
        if count > 0 and running:
            if self._runtime_stats[job_id].get("audit_phase") == "prepare":
                self.preflight_changed.set()
            self._capacity_changed.set()
        elif count > 0:
            if job.direction == "upload":
                self.store.begin_review(job_id, "auto")
            await self.start_job(job_id)
        return count

    async def resume_paused_auth_jobs(self, account_key: str | None = None) -> list[str]:
        """Automatically resume any jobs that paused waiting for 2FA."""
        resumed: list[str] = []
        for job_id in self.store.awaiting_auth(self.backend.service_name, account_key):
            await self.start_job(job_id)
            resumed.append(job_id)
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
    # Retry timing
    # ------------------------------------------------------------------
    def _compute_backoff(self, retry_count: int, retry_after: float | None = None) -> float:
        if retry_after is not None and retry_after > 0:
            return retry_after
        exp = self.base_backoff_sec * (2 ** max(0, retry_count - 1))
        jitter = random.uniform(0.0, min(0.25 * exp, 1.0)) if self.base_backoff_sec > 0 else 0.0
        return min(exp + jitter, self.max_backoff_sec)

    async def _transfer_single_item(
        self,
        job_id: str,
        direction: str,
        item: ItemRecord,
        target_root: str,
    ) -> None:
        await transfer_item(self, job_id, direction, item, target_root)
