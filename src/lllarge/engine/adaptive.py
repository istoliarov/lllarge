"""One adaptive budget for all jobs using the same account and bandwidth limiter."""

import ctypes
import os
import threading
from collections.abc import Callable

MIN_PARALLEL = 2
MAX_PARALLEL = 6  # Local safety ceiling, not an Apple API quota.
WINDOW = 10.0
RECOVERY_WINDOW = 300.0
RECOVERY_STEP = 60.0


def memory_pressure() -> bool:
    """Best-effort system headroom check, independent of file size."""
    if os.name == "nt":
        # MEMORYSTATUSEX: two DWORDs followed by seven DWORDLONGs.
        info = (ctypes.c_uint64 * 8)()
        info[0] = ctypes.sizeof(info)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
            return info[2] < 512 * 1024**2 or info[0] >> 32 >= 95
    elif "SC_AVPHYS_PAGES" in os.sysconf_names:
        try:
            pages = os.sysconf("SC_AVPHYS_PAGES")
            return pages > 0 and pages * os.sysconf("SC_PAGE_SIZE") < 512 * 1024**2
        except (OSError, ValueError):
            return False
    return False


class AdaptiveLimit:
    """Compare aggregate bytes per second before and after a one-slot probe."""

    def __init__(
        self, now: float, on_decrease: Callable[[str, int, int, int | None], None] | None = None,
        *, cautious_until: float = 0.0,
    ):
        self.limit = MIN_PARALLEL
        self._on_decrease = on_decrease
        self.rate = 0.0
        self._start = now
        self._lock = threading.Lock()
        self._bytes = 0
        self._baseline = 0.0
        self._weak_window = False
        self._probe_after = now
        self.cautious_until = cautious_until
        self._next_growth = now + RECOVERY_STEP if now < cautious_until else now

        self._successes = 0
        self._repeated = False

    def confirmed(self) -> None:
        self._successes += 1

    def record(self, delta: int) -> None:
        # Backend callbacks may run in several HTTP threads.
        with self._lock:
            self._bytes += max(0, delta)

    def _take(self, now: float) -> int:
        self._start = now
        with self._lock:
            count, self._bytes = self._bytes, 0
        return count

    def _lower(self, limit: int, reason: str, http: int | None = None) -> None:
        if limit < self.limit:
            previous, self.limit = self.limit, limit
            if self._on_decrease:
                self._on_decrease(reason, previous, limit, http)

    def reduce(
        self, now: float, *, cooldown: float = 10.0, throttled: bool = False,
        http: int | None = None,
    ) -> None:
        # Only an explicit transport failure may go below the healthy floor.
        previous = self.limit
        if throttled:
            self._lower(1, "unavailable" if http == 503 else "throttle", http)
            if http == 503:
                self._repeated = now < self.cautious_until
                self._successes = 0
                self.cautious_until = now + RECOVERY_WINDOW
        else:
            self._lower(max(1, self.limit // 2), "network", http)
        # A pause between throughput probes must not prolong error recovery.
        self._probe_after = (
            max(self._probe_after, now + cooldown) if previous < MIN_PARALLEL else now + cooldown
        )
        self._baseline = self.rate = 0.0
        self._weak_window = False
        self._take(now)

    def sample(self, now: float, speed_mib: float | None = None) -> None:
        # Restoring the floor isn't a throughput probe. Even a capped connection
        # must be able to leave single-transfer recovery.
        if self.limit < MIN_PARALLEL:
            if now >= self._probe_after:
                self.limit = MIN_PARALLEL
                self._next_growth = now + RECOVERY_STEP
                self._take(now)
            return
        elapsed = now - self._start
        if elapsed < WINDOW:
            return
        rate = self._take(now) / elapsed
        if memory_pressure():
            self._lower(MIN_PARALLEL, "memory")
            self._baseline = self.rate = 0.0
            self._weak_window = False
            return
        if not rate:
            self._baseline = self.rate = 0.0
            self._weak_window = False
            return
        # Compare both windows with the SAME reference. One brief dip during
        # registration or a transition between a photo and a video is harmless.
        probing = bool(self._baseline)
        threshold = self._baseline * 1.08 if probing else self.rate * 0.70
        if rate < threshold:
            if not self._weak_window:
                self._weak_window = True
                return
            self._lower(max(MIN_PARALLEL, self.limit - 1), "plateau" if probing else "slow")
            self._probe_after = now + (30 if probing else 10)
            self._weak_window = False
            self._baseline = 0.0
            self.rate = rate
            return
        self._weak_window = False
        self._baseline = 0.0
        self.rate = rate
        if speed_mib and rate >= speed_mib * 1024**2 * 0.92:
            return
        if now < self.cautious_until:
            if now < self._next_growth:
                return
            if self._repeated and (self._successes < 5 or self.limit >= 3):
                return
        if now >= self._probe_after and self.limit < MAX_PARALLEL:
            self._baseline = rate
            self.limit += 1
            self._next_growth = now + RECOVERY_STEP
