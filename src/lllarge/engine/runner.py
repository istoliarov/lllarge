"""Resilient TransferEngine with SQLite checkpoints, backoff, network recovery, and PAUSED_AUTH."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import stat
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lllarge.backends.base import CloudBackend, UploadResult
from lllarge.config import UserSettings
from lllarge.db.store import StateStore, utc_now_iso
from lllarge.engine.adaptive import AdaptiveLimit
from lllarge.engine.events import EventBus
from lllarge.errors import (
    AuthExpiredError,
    LLLargeError,
    PermanentAssetError,
    RateLimitError,
    TransientNetworkError,
    format_error,
)
from lllarge.models import ItemRecord
from lllarge.platform.paths import download_filename, normalize_path_key, to_os_path
from lllarge.platform.power import SleepInhibitor
from lllarge.scanner.metadata import compute_sha256_streaming

logger = logging.getLogger("lllarge.engine")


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
        self._sleep_guard = SleepInhibitor(enabled=settings.prevent_sleep)
        now = time.monotonic()
        remaining = self.store.throttle_until(backend.service_name) - time.time()
        self._rate_limited_until = now + remaining if remaining > 0 else 0.0
        self._adaptive = AdaptiveLimit(now)
        if remaining > 0 and settings.concurrency == "auto":
            self._adaptive.reduce(now, cooldown=remaining + 10, throttled=True)
        self._inflight = 0
        self._capacity_changed = asyncio.Event()

    def update_settings(self, settings: UserSettings) -> None:
        if settings.concurrency != self.settings.concurrency:
            self._adaptive = AdaptiveLimit(time.monotonic())
            self._capacity_changed.set()
        self.settings = settings
        self.backend.bandwidth.configure(settings.speed_limit_mbps)
        self._sleep_guard.enabled = settings.prevent_sleep
        if not settings.prevent_sleep:
            self._sleep_guard.release()

    def get_runtime_stats(self, job_id: str) -> dict[str, Any]:
        stats = dict(self._runtime_stats.get(job_id, {}))
        if self.is_running(job_id):
            auto = self.settings.concurrency == "auto"
            stats["auto_concurrency"] = auto
            stats["transfer_limit"] = self._adaptive.limit if auto else self.settings.concurrency
        return stats

    def is_running(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        return task is not None and not task.done()

    def has_running_jobs(self) -> bool:
        return any(not task.done() for task in self._tasks.values())

    async def _validate_account(self, job_id: str) -> None:
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"Job not found: {job_id}")
        if job.service != self.backend.service_name:
            raise ValueError("Эта задача создана для другого сервиса.")
        account_key = json.loads(job.config_json).get("account_key")
        if not account_key:
            return
        auth = await self.backend.get_auth_state()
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
        if job.status not in ("ready", "paused", "paused_auth", "completed"):
            raise ValueError("Эту задачу сейчас нельзя запустить.")

        if not self.has_running_jobs() and time.monotonic() >= self._rate_limited_until:
            self._adaptive = AdaptiveLimit(time.monotonic())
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
        self.events.publish("job_status", {"job_id": job_id, "status": "running"})

        task = asyncio.create_task(self._run_job(job_id, stop_ev), name=f"job-{job_id}")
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

    async def _run_job(self, job_id: str, stop_ev: asyncio.Event) -> None:
        if self.settings.prevent_sleep:
            self._sleep_guard.acquire()

        job = self.store.get_job(job_id)
        if job is None:
            return

        direction = job.direction
        auth_paused = False
        worker_failed = False
        active_tasks: set[asyncio.Task[None]] = set()

        async def _worker_process(item: ItemRecord) -> None:
            nonlocal auth_paused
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
                    self._runtime_stats[job_id].update(
                        network_state="offline", retry_in_sec=round(remaining, 1)
                    )
                    try:
                        await asyncio.wait_for(stop_ev.wait(), timeout=remaining)
                    except TimeoutError:
                        pass
                    continue
                # No await between checking capacity, claiming a row and reserving a slot.
                mode = self.settings.concurrency
                if mode == "auto":
                    self._adaptive.sample(time.monotonic(), self.settings.speed_limit_mbps)
                    full = self._inflight >= self._adaptive.limit
                else:
                    full = len(active_tasks) >= mode
                if full:
                    self._capacity_changed.clear()
                    try:
                        await asyncio.wait_for(self._capacity_changed.wait(), 1.0)
                    except TimeoutError:
                        pass
                    continue

                item = self.store.get_next_runnable_item(job_id)
                if item is not None:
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

                # No queued, active, or retry_wait items left -> job complete!
                break

            if active_tasks:
                await asyncio.gather(*active_tasks, return_exceptions=True)

            if worker_failed:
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

        stats = self._runtime_stats[job_id]
        stats["current_file"] = item.filename
        stats["current_file_total"] = item.total_size_bytes
        stats["current_file_bytes"] = 0
        last_report = float("-inf")
        last_done = -1

        def _on_progress(done: int, total: int, *, offset: int = 0) -> None:
            nonlocal last_report, last_done
            if self.settings.concurrency == "auto":
                self._adaptive.record(done - max(offset, bytes_done_ref[0]))
            bytes_done_ref[0] = done
            # Keep byte accounting exact but avoid one cross-thread SSE call per chunk.
            now = time.monotonic()
            if done == last_done or (done != total and now - last_report < 0.2):
                return
            last_report, last_done = now, done
            elapsed = max(0.001, now - t0)
            speed = max(0, done - offset) / elapsed
            stats["current_file"] = item.filename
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
                try:
                    result = await self._execute_upload(item, _on_progress)
                except LLLargeError as exc:
                    if exc.upload_uncertain:
                        self.store.mark_upload_uncertain(item.id)
                    raise
                if (
                    not result.verified
                    or not result.remote_asset_id.strip()
                    or (
                        item.item_kind == "live_photo_pair" and not result.companion_remote_asset_id
                    )
                    or result.remote_size_bytes != item.total_size_bytes
                    or (
                        result.remote_checksum and item.sha256
                        and re.fullmatch(r"[0-9a-fA-F]{64}", result.remote_checksum)
                        and result.remote_checksum.lower() != item.sha256
                    )
                ):
                    self.store.mark_upload_uncertain(item.id)
                    raise PermanentAssetError(
                        "Unconfirmed upload or metadata mismatch",
                        user_message="Загрузка не подтверждена. Проверьте оригинал в облаке.",
                    )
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
            if time.monotonic() >= self._rate_limited_until:
                stats.update(network_state="online", retry_in_sec=0)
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
            delay = self._compute_backoff(attempt_no, retry_after=retry_after)
            now = time.monotonic()
            if isinstance(exc, RateLimitError):
                self._rate_limited_until = max(self._rate_limited_until, now + delay)
                self.store.remember_throttle(self.backend.service_name, time.time() + delay)
            if self.settings.concurrency == "auto":
                self._adaptive.reduce(
                    now, cooldown=delay + 10, throttled=isinstance(exc, RateLimitError)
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

    async def _execute_upload(self, item: ItemRecord, on_progress: Any) -> UploadResult:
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
        result = await self._send_or_reconcile(item, sources, on_progress)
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
        return result

    async def _send_or_reconcile(
        self, item: ItemRecord, sources: list[tuple[Path, str | None]], on_progress: Any
    ) -> UploadResult:
        primary = sources[0][0]
        if item.upload_uncertain:
            # The server may have committed before the process lost its response.
            # With a durable still ID only the video could have been in flight.
            video_pending = item.item_kind == "live_photo_pair" and bool(item.remote_asset_id)
            path, digest = sources[1 if video_pending else 0]
            size = to_os_path(path).stat().st_size
            found = None
            if digest:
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
            if item.item_kind != "live_photo_pair" or video_pending:
                return UploadResult(
                    remote_asset_id=(item.remote_asset_id or found) if video_pending else found,
                    companion_remote_asset_id=found if video_pending else None,
                    remote_size_bytes=item.total_size_bytes,
                )
            # The backend must persist the still ID before sending the video.
            self.store.update_item_status(item.id, "in_progress", remote_asset_id=found)
            item.remote_asset_id = found
        if item.item_kind == "live_photo_pair":
            return await self.backend.upload_live_photo_pair(
                primary,
                sources[1][0],
                content_identifier=item.content_identifier,
                confirmed_still_id=item.remote_asset_id,
                on_still_confirmed=lambda remote_id: self.store.update_item_status(
                    item.id, "in_progress", remote_asset_id=remote_id
                ),
                on_progress=on_progress,
            )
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
