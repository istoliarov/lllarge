"""One serialized cloud metadata refresh for idle warm-up and user requests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from lllarge.backends.base import CloudBackend
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.errors import AuthExpiredError, RateLimitError, TransientNetworkError
from lllarge.scanner.catalog import CatalogInterrupted, UploadCatalog, refresh_catalog

START_DELAY = 5
RESUME_DELAY = 60
REFRESH_INTERVAL = 3600
RETRY_DELAY = 900
BUSY_DELAY = 30


class CloudCatalog:
    def __init__(
        self,
        store: StateStore,
        backend: CloudBackend,
        events: EventBus,
        *,
        enabled: Callable[[], bool],
        idle: Callable[[], bool],
        service_wait: Callable[[], float] = lambda: 0.0,
        on_throttle: Callable[[TransientNetworkError], float] | None = None,
    ):
        self.store = store
        self.backend = backend
        self.events = events
        self.enabled = enabled
        self.idle = idle
        self.service_wait = service_wait
        self.on_throttle = on_throttle
        self.busy: Callable[[], bool] = lambda: False
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.closing = False
        self.running = False
        self.failed = False
        self.processed = 0
        self.verifying = 0
        self.needs_login = False
        self.confirmed = False
        self.deferred = False
        self.restart_timer()
        # The Apple cursor never leaves this process. A database reopened after
        # restart or changed by another instance needs a fresh listing.
        self._snapshot: tuple[str, str, str] | None = None

    def reset(self) -> None:
        self._snapshot = None
        self.failed = False
        self.needs_login = self.confirmed = self.deferred = False
        self.processed = 0
        self.verifying = 0
        self.restart_timer()

    def restart_timer(self) -> None:
        self.deferred = False
        paused = self.store.has_paused_jobs(self.backend.service_name)
        self.schedule(RESUME_DELAY if paused else START_DELAY)

    def after_pause(self) -> None:
        # Give a short pause, update or re-login priority over starting a new listing.
        if self.due < datetime.now(UTC) + timedelta(seconds=RESUME_DELAY):
            self.deferred = False
            self.schedule(RESUME_DELAY)
            self.events.publish("catalog_idle", {})

    def schedule(self, delay: float) -> None:
        self.due = datetime.now(UTC) + timedelta(seconds=max(delay, self.service_wait()))
        self.wake.set()

    def _defer(self) -> None:
        self.schedule(BUSY_DELAY)
        if not self.deferred and not self.running:
            self.deferred = True
            self.events.publish("catalog_idle", {})

    def status(self, automatic: bool) -> dict:
        return {
            "refreshing": self.running,
            "processed": self.processed,
            "verifying": self.verifying,
            "failed": self.failed,
            "needs_login": self.needs_login,
            "automatic": automatic,
            "confirmed": self.confirmed,
            "deferred": automatic and self.deferred,
            "next_check_at": self.due.isoformat()
            if (automatic and not self.running and not self.needs_login and not self.deferred)
            else None,
        }

    def _failure(self, exc: Exception, *, background: bool) -> None:
        self.failed = True
        self.confirmed = False
        self.needs_login = isinstance(exc, AuthExpiredError)
        delay = REFRESH_INTERVAL if self.needs_login else RETRY_DELAY
        if isinstance(exc, TransientNetworkError):
            delay = max(delay, exc.retry_after or 0)
            if self.on_throttle and (isinstance(exc, RateLimitError) or exc.http_status == 503):
                delay = max(delay, self.on_throttle(exc))
        self.schedule(delay)
        self.events.publish(
            "catalog_failed",
            {
                "background": background,
                "http_status": getattr(exc, "http_status", None),
            },
        )

    def _stop(self) -> bool:
        return self.closing or not self.enabled() or self.service_wait() > 0

    def _recent_check_remaining(self, account: str) -> float:
        # This timestamp only schedules background work. A new plan must still
        # revalidate with Apple, even immediately after a restart.
        verified = self.store.last_catalog_check(self.backend.service_name, account)
        if verified:
            try:
                age = (datetime.now(UTC) - datetime.fromisoformat(verified)).total_seconds()
            except (TypeError, ValueError):
                return 0
            if 0 <= age < REFRESH_INTERVAL:
                return REFRESH_INTERVAL - age
        return 0

    def _progress(self, count: int, verifying: int) -> None:
        self.processed = count
        self.verifying = verifying
        self.events.publish("catalog_progress", {"count": count, "verifying": verifying})

    async def _sync(
        self,
        account: str,
        plan: UploadCatalog | None,
        verify: bool,
        background: bool,
        reason: str,
        stop: Callable[[], bool],
    ) -> int:
        service = self.backend.service_name

        def interrupted() -> bool:
            return stop() or (self._stop() if background else self.service_wait() > 0)

        stamp = self.store.catalog_stamp(service, account)
        if (
            self._snapshot
            and self._snapshot[:2] == (account, stamp)
            and not verify
            and reason != "final"
            and (background or plan is not None)
            and await self.backend.catalog_unchanged(self._snapshot[2])
        ):
            if plan is not None:
                total = await refresh_catalog(
                    self.store, self.backend, account, plan, reuse=True, progress=self._progress
                )
            else:
                total = self.store.catalog_count(service)
            if (
                not stamp
                or (background and self._stop())
                or not self.store.confirm_catalog(service, account, stamp)
            ):
                raise CatalogInterrupted
            return total

        if interrupted():
            raise CatalogInterrupted
        self._snapshot = None
        self.events.publish("catalog_scan", {"reason": reason})
        cursor = await self.backend.catalog_cursor()
        if interrupted():
            raise CatalogInterrupted
        total = await refresh_catalog(
            self.store,
            self.backend,
            account,
            plan,
            verify_content=verify,
            progress=self._progress,
            should_stop=interrupted,
        )
        if background and self.idle() and not self._stop():
            await asyncio.to_thread(self.store.trim_idle_wal)
        stamp = self.store.catalog_stamp(service, account)
        if cursor and stamp:
            self._snapshot = (account, stamp, cursor)
        return total

    async def refresh(
        self,
        account: str,
        plan: UploadCatalog | None = None,
        verify: bool = False,
        *,
        background: bool = False,
        phase: str = "",
        stop: Callable[[], bool] = lambda: False,
    ) -> int:
        async with self.lock:
            if not phase and self.busy():
                raise CatalogInterrupted
            if stop() or self.service_wait() > 0 or (background and self._stop()):
                raise CatalogInterrupted
            self.running = True
            self.failed = False
            self.needs_login = self.confirmed = self.deferred = False
            self._progress(0, 0)
            try:
                reason = phase or ("background" if background else "plan" if plan else "manual")
                total = await self._sync(account, plan, verify, background, reason, stop)
                if plan is not None:
                    plan.stamp = self.store.catalog_stamp(self.backend.service_name, account)
                    self.events.publish("catalog_hashed", {"bytes": plan.hashed_bytes})
                self.confirmed = True
                self.schedule(REFRESH_INTERVAL)
                self.events.publish(
                    "remote_index_synced",
                    {
                        "indexed": total,
                        "revision": self.store.catalog_revision(self.backend.service_name),
                    },
                )
                return total
            except CatalogInterrupted:
                self.schedule(BUSY_DELAY)
                raise
            except Exception as exc:
                self._failure(exc, background=background)
                raise
            finally:
                self.running = False
                self.events.publish("catalog_idle", {})

    async def run(self) -> None:
        while not self.closing:
            self.wake.clear()
            delay = (self.due - datetime.now(UTC)).total_seconds()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=delay)
            except TimeoutError:
                pass
            else:
                continue
            if self.closing:
                return
            if self.wake.is_set():
                continue
            if not self.enabled() or not self.idle() or self.lock.locked():
                self._defer()
                continue
            if wait := self.service_wait():
                self.deferred = False
                self.schedule(wait)
                self.events.publish("catalog_idle", {})
                continue
            try:
                state = await self.backend.get_auth_state(include_quota=False)
            except Exception as exc:
                if not self.wake.is_set() and not self.running:
                    self.deferred = False
                    self._failure(exc, background=True)
                    self.events.publish("catalog_idle", {})
                continue
            if self.wake.is_set():
                continue
            if not state.authenticated or not state.account_key:
                self.needs_login = True
                self.confirmed = False
                self.schedule(REFRESH_INTERVAL)
                self.events.publish("catalog_idle", {})
                continue
            if self._stop() or not self.idle() or self.lock.locked():
                self._defer()
                continue
            if not self.failed and (wait := self._recent_check_remaining(state.account_key)):
                self.deferred = False
                self.needs_login = False
                self.schedule(wait)
                self.events.publish("catalog_idle", {})
                continue
            try:
                await self.refresh(state.account_key, background=True)
            except Exception:
                # refresh() recorded the error and scheduled the next attempt.
                continue

    async def stop(self, task: asyncio.Task[None]) -> None:
        self.closing = True
        self.wake.set()
        try:
            await asyncio.wait_for(task, timeout=2)
        except TimeoutError:
            # A stalled page must not keep the UI open while exiting.
            pass
