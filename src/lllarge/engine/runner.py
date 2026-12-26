"""Resilient TransferEngine with SQLite checkpoints, backoff, network recovery, and PAUSED_AUTH."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lllarge.backends.base import CloudBackend
from lllarge.config import UserSettings
from lllarge.db.store import StateStore, utc_now_iso
from lllarge.engine.events import EventBus
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    TransientNetworkError,
    format_error,
)
from lllarge.models import ItemRecord
from lllarge.platform.paths import to_os_path
from lllarge.platform.power import SleepInhibitor

logger = logging.getLogger("lllarge.engine")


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
        self.store = store
        self.backend = backend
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
        self._sleep_guard = SleepInhibitor(enabled=settings.prevent_sleep)

    def update_settings(self, settings: UserSettings) -> None:
        self.settings = settings
        self._sleep_guard.enabled = settings.prevent_sleep
        if not settings.prevent_sleep:
            self._sleep_guard.release()

    def get_runtime_stats(self, job_id: str) -> dict[str, Any]:
        return dict(self._runtime_stats.get(job_id, {}))

    def is_running(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        return task is not None and not task.done()

    async def start_job(self, job_id: str) -> None:
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"Job not found: {job_id}")
        if self.is_running(job_id):
            return

        stop_ev = asyncio.Event()
        self._stop_flags[job_id] = stop_ev
        self._cancel_flags[job_id] = False
        self._runtime_stats[job_id] = {
            "current_file": None,
            "current_file_bytes": 0,
            "current_file_total": 0,
            "speed_bps": 0.0,
            "network_state": "online",
            "retry_in_sec": 0,
            "retry_attempt": 0,
        }
        self.store.update_job_status(job_id, "running")
        self.events.publish("job_status", {"job_id": job_id, "status": "running"})

        task = asyncio.create_task(self._run_job(job_id, stop_ev), name=f"job-{job_id}")
        self._tasks[job_id] = task

    async def wait_job(self, job_id: str, timeout: float | None = None) -> None:
        task = self._tasks.get(job_id)
        if task is not None:
            await asyncio.wait_for(task, timeout=timeout)

    async def pause_job(self, job_id: str) -> None:
        stop_ev = self._stop_flags.get(job_id)
        if stop_ev is not None:
            stop_ev.set()
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except TimeoutError:
                task.cancel()
        job = self.store.get_job(job_id)
        if job and job.status not in ("completed", "cancelled", "paused_auth"):
            self.store.update_job_status(job_id, "paused")
            self.events.publish("job_status", {"job_id": job_id, "status": "paused"})

    async def cancel_job(self, job_id: str) -> None:
        self._cancel_flags[job_id] = True
        stop_ev = self._stop_flags.get(job_id)
        if stop_ev is not None:
            stop_ev.set()
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.store.update_job_status(job_id, "cancelled")
        self.events.publish("job_status", {"job_id": job_id, "status": "cancelled"})

    async def retry_failed(self, job_id: str, item_ids: list[int] | None = None) -> int:
        count = self.store.requeue_failed_items(job_id, item_ids)
        if count > 0 and not self.is_running(job_id):
            await self.start_job(job_id)
        return count

    async def resume_paused_auth_jobs(self) -> list[str]:
        """Automatically resume any jobs that paused waiting for 2FA."""
        resumed: list[str] = []
        for job in self.store.list_jobs():
            if job.status == "paused_auth":
                await self.start_job(job.id)
                resumed.append(job.id)
        return resumed

    async def shutdown(self) -> None:
        for jid in list(self._tasks.keys()):
            await self.pause_job(jid)
        self._sleep_guard.release()

    # ------------------------------------------------------------------
    # Internal worker loop
    # ------------------------------------------------------------------
    def _compute_backoff(self, retry_count: int, retry_after: float | None = None) -> float:
        if retry_after is not None and retry_after > 0:
            return min(retry_after, self.max_backoff_sec)
        exp = self.base_backoff_sec * (2 ** max(0, retry_count - 1))
        jitter = random.uniform(0.0, min(0.25 * exp, 1.0)) if self.base_backoff_sec > 0 else 0.0
        return min(exp + jitter, self.max_backoff_sec)

    async def _run_job(self, job_id: str, stop_ev: asyncio.Event) -> None:
        if self.settings.prevent_sleep:
            self._sleep_guard.acquire()

        job = self.store.get_job(job_id)
        if job is None:
            return

        direction = job.direction
        concurrency = max(1, min(3, self.settings.concurrency))
        sem = asyncio.Semaphore(concurrency)
        auth_paused = False
        active_tasks: set[asyncio.Task[None]] = set()
        # Claim lock so concurrent workers don't grab the same item
        claim_lock = asyncio.Lock()

        async def _worker_process(item: ItemRecord) -> None:
            nonlocal auth_paused
            async with sem:
                try:
                    await self._transfer_single_item(job_id, direction, item, stop_ev)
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
                        {"job_id": job_id, "message": fmt.user_message},
                    )
                    stop_ev.set()

        try:
            while not stop_ev.is_set():
                async with claim_lock:
                    item = self.store.get_next_runnable_item(job_id)
                    if item is not None:
                        self.store.update_item_status(item.id, "in_progress")

                if item is not None:
                    if concurrency == 1:
                        await _worker_process(item)
                    else:
                        t = asyncio.create_task(_worker_process(item))
                        active_tasks.add(t)
                        t.add_done_callback(active_tasks.discard)
                        while len(active_tasks) >= concurrency and not stop_ev.is_set():
                            await asyncio.wait(
                                active_tasks, return_when=asyncio.FIRST_COMPLETED
                            )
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
                        if await self.backend.health_check():
                            self._runtime_stats[job_id]["network_state"] = "online"
                            self.events.publish("network_online", {"job_id": job_id})
                    continue

                # No queued, active, or retry_wait items left -> job complete!
                break

            if active_tasks:
                await asyncio.gather(*active_tasks, return_exceptions=True)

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
            self.store.recover_interrupted_jobs()
            raise
        finally:
            if not any(self.is_running(jid) for jid in self._tasks if jid != job_id):
                self._sleep_guard.release()

    async def _transfer_single_item(
        self,
        job_id: str,
        direction: str,
        item: ItemRecord,
        stop_ev: asyncio.Event,
    ) -> None:
        started_at = utc_now_iso()
        t0 = time.monotonic()
        attempt_no = item.retry_count + 1
        bytes_done_ref = [0]

        stats = self._runtime_stats[job_id]
        stats["current_file"] = item.filename
        stats["current_file_total"] = item.total_size_bytes
        stats["current_file_bytes"] = 0

        def _on_progress(done: int, total: int) -> None:
            bytes_done_ref[0] = done
            elapsed = max(0.001, time.monotonic() - t0)
            speed = done / elapsed
            stats["current_file_bytes"] = done
            stats["current_file_total"] = total
            stats["speed_bps"] = speed
            self.events.publish(
                "item_progress",
                {
                    "job_id": job_id,
                    "item_id": item.id,
                    "filename": item.filename,
                    "bytes_done": done,
                    "total_bytes": total,
                    "speed_bps": round(speed, 1),
                },
            )

        try:
            if direction == "upload":
                result = await self._execute_upload(item, _on_progress)
                self.store.update_item_status(
                    item.id, "verifying", remote_asset_id=result.remote_asset_id
                )
                self.store.update_item_status(
                    item.id,
                    "completed",
                    remote_asset_id=result.remote_asset_id,
                    clear_error=True,
                )
            else:
                written = await self._execute_download(item, _on_progress)
                bytes_done_ref[0] = written
                self.store.update_item_status(item.id, "completed", clear_error=True)

            # Optional bandwidth pacing after item if speed limit configured
            if self.settings.speed_limit_mbps and bytes_done_ref[0] > 0:
                limit_bps = self.settings.speed_limit_mbps * 1024 * 1024
                min_dur = bytes_done_ref[0] / limit_bps
                elapsed = time.monotonic() - t0
                if min_dur > elapsed and not stop_ev.is_set():
                    await asyncio.sleep(min(min_dur - elapsed, 5.0))

            self.store.record_attempt(
                item_id=item.id,
                attempt_no=attempt_no,
                started_at=started_at,
                finished_at=utc_now_iso(),
                http_status=200,
                error_class="none",
                bytes_transferred=bytes_done_ref[0],
                detail="ok",
            )
            stats["network_state"] = "online"
            self.events.publish(
                "item_completed",
                {"job_id": job_id, "item_id": item.id, "filename": item.filename},
            )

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
            retry_after = exc.retry_after if isinstance(exc, RateLimitError) else None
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
            if attempt_no >= self.max_retries:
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
                    },
                )
            else:
                delay = self._compute_backoff(attempt_no, retry_after=retry_after)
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
                stats["network_state"] = "offline"
                stats["retry_in_sec"] = round(delay, 1)
                stats["retry_attempt"] = attempt_no
                self.events.publish(
                    "network_offline",
                    {
                        "job_id": job_id,
                        "item_id": item.id,
                        "attempt": attempt_no,
                        "retry_in_sec": round(delay, 1),
                        "message": fmt.user_message,
                    },
                )

        except (PermanentAssetError, Exception) as exc:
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
                },
            )

    async def _execute_upload(self, item: ItemRecord, on_progress: Any) -> Any:
        primary = Path(item.primary_path)
        if not to_os_path(primary).exists():
            raise PermanentAssetError(f"Missing local file: {primary}")
        if item.item_kind == "live_photo_pair" and item.companion_path:
            companion = Path(item.companion_path)
            if not to_os_path(companion).exists():
                raise PermanentAssetError(f"Missing Live Photo companion: {companion}")
            return await self.backend.upload_live_photo_pair(
                primary,
                companion,
                content_identifier=item.content_identifier,
                on_progress=on_progress,
            )
        return await self.backend.upload_file(primary, on_progress=on_progress)

    async def _execute_download(self, item: ItemRecord, on_progress: Any) -> int:
        if not item.remote_asset_id:
            raise PermanentAssetError("Missing remote_asset_id for download item.")
        dest = Path(item.primary_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest.with_name(dest.name + ".lllarge.part")
        resume_offset = part_path.stat().st_size if part_path.exists() else 0

        written = await self.backend.download_asset(
            item.remote_asset_id,
            part_path,
            resume_offset=resume_offset,
            on_progress=on_progress,
        )

        # Verify expected size when known
        if item.total_size_bytes > 0 and part_path.stat().st_size != item.total_size_bytes:
            raise TransientNetworkError(
                f"Incomplete download: expected {item.total_size_bytes} bytes, "
                f"got {part_path.stat().st_size}."
            )

        # Atomic rename into final path
        os.replace(to_os_path(part_path), to_os_path(dest))

        # Restore original capture timestamp onto file mtime
        if item.captured_at:
            try:
                dt = datetime.fromisoformat(item.captured_at.replace("Z", "+00:00"))
                ts = dt.timestamp()
                os.utime(to_os_path(dest), (ts, ts))
            except Exception:
                pass

        return written
