"""One media byte budget for all concurrent workers in a backend."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable


class BandwidthLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._rate = 0.0
        self._until = 0.0

    def configure(self, mib_per_second: float | None) -> None:
        rate = (mib_per_second or 0) * 1024 * 1024
        with self._lock:
            if rate != self._rate:
                self._rate = rate
                self._until = 0.0

    def reserve(self, size: int) -> float:
        """Reserve a chunk on a common timeline. Never sleep while holding the lock."""
        with self._lock:
            if not self._rate or size <= 0:
                return 0.0
            now = self._clock()
            self._until = max(self._until, now) + size / self._rate
            return self._until - now

    def wait(self, size: int) -> None:
        if delay := self.reserve(size):
            time.sleep(delay)

    async def wait_async(self, size: int) -> None:
        if delay := self.reserve(size):
            await asyncio.sleep(delay)
