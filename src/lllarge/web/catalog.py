"""One serialized cloud metadata refresh for idle warm-up and user requests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from lllarge.backends.base import CloudBackend
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.errors import AuthExpiredError, RateLimitError
from lllarge.scanner.catalog import CatalogInterrupted, UploadCatalog, refresh_catalog

START_DELAY = 5
REFRESH_INTERVAL = 3600
RETRY_DELAY = 900
BUSY_DELAY = 30


class CloudCatalog:
    def __init__(
        self, store: StateStore, backend: CloudBackend, events: EventBus,
        *, enabled: Callable[[], bool], idle: Callable[[], bool],
    ):
        self.store = store
        self.backend = backend
        self.events = events
        self.enabled = enabled
        self.idle = idle
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.closing = False
        self.running = False
        self.failed = False
        self.processed = 0
        # The Apple cursor never leaves this process. A database reopened after
        # restart or changed by another instance needs a fresh listing.
        self._snapshot: tuple[str, str, str] | None = None

    def reset(self) -> None:
        self._snapshot = None
        self.failed = False
        self.processed = 0
        self.wake.set()

    def _stop(self) -> bool:
        return self.closing or not self.enabled()

    def _progress(self, count: int, verifying: int) -> None:
        self.processed = count
        self.events.publish("catalog_progress", {"count": count, "verifying": verifying})

    async def _sync(
        self, account: str, plan: UploadCatalog | None, verify: bool, background: bool,
    ) -> int:
        service = self.backend.service_name
        stamp = self.store.catalog_stamp(service, account)
        if (self._snapshot and self._snapshot[:2] == (account, stamp)
                and not verify and (background or plan is not None)
                and await self.backend.catalog_unchanged(self._snapshot[2])):
            if plan is not None:
                total = await refresh_catalog(
                    self.store, self.backend, account, plan, reuse=True, progress=self._progress
                )
            else:
                total = self.store.catalog_count(service)
            if self.store.catalog_stamp(service, account) != stamp:
                raise CatalogInterrupted
            return total

        self._snapshot = None
        cursor = await self.backend.catalog_cursor()
        if background and self._stop():
            raise CatalogInterrupted
        total = await refresh_catalog(
            self.store, self.backend, account, plan, verify_content=verify,
            progress=self._progress, should_stop=self._stop if background else None,
        )
        if background and self.idle() and not self._stop():
            await asyncio.to_thread(self.store.trim_idle_wal)
        stamp = self.store.catalog_stamp(service, account)
        if cursor and stamp:
            self._snapshot = (account, stamp, cursor)
        return total

    async def refresh(
        self, account: str, plan: UploadCatalog | None = None, verify: bool = False,
        *, background: bool = False,
    ) -> int:
        async with self.lock:
            if background and self._stop():
                raise CatalogInterrupted
            self.running = True
            self.failed = False
            self._progress(0, 0)
            try:
                total = await self._sync(account, plan, verify, background)
                self.events.publish("remote_index_synced", {"indexed": total})
                return total
            except CatalogInterrupted:
                raise
            except Exception:
                self.failed = True
                self.events.publish("catalog_failed", {})
                raise
            finally:
                self.running = False
                self.events.publish("catalog_idle", {})

    async def run(self) -> None:
        delay = START_DELAY
        while not self.closing:
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=delay)
            except TimeoutError:
                pass
            else:
                self.wake.clear()
                delay = START_DELAY
                continue
            if self.closing:
                return
            delay = BUSY_DELAY
            if not self.enabled() or not self.idle() or self.lock.locked():
                continue
            try:
                state = await self.backend.get_auth_state()
                if not state.authenticated or not state.account_key:
                    delay = REFRESH_INTERVAL
                    continue
                if self._stop() or not self.idle() or self.lock.locked() or self.wake.is_set():
                    continue
                await self.refresh(state.account_key, background=True)
                delay = REFRESH_INTERVAL
            except CatalogInterrupted:
                continue
            except AuthExpiredError:
                delay = REFRESH_INTERVAL
            except RateLimitError as exc:
                delay = max(RETRY_DELAY, exc.retry_after or 0)
            except Exception:
                # A background failure must neither break startup nor issue rapid retries.
                delay = RETRY_DELAY

    async def stop(self, task: asyncio.Task[None]) -> None:
        self.closing = True
        self.wake.set()
        try:
            await asyncio.wait_for(task, timeout=2)
        except TimeoutError:
            # A stalled page must not keep the UI open while exiting.
            pass
