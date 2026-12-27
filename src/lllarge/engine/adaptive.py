"""One adaptive budget for all jobs using the same account and bandwidth limiter."""

import ctypes
import os
import threading

MAX_PARALLEL = 6  # Local safety ceiling, not an Apple API quota.
WINDOW = 3.0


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

    def __init__(self, now: float):
        self.limit = 2
        self.rate = 0.0
        self._start = now
        self._lock = threading.Lock()
        self._bytes = 0
        self._baseline = 0.0
        self._probe_after = now

    def record(self, delta: int) -> None:
        # Backend callbacks may run in several HTTP threads.
        with self._lock:
            self._bytes += max(0, delta)

    def _take(self, now: float) -> int:
        self._start = now
        with self._lock:
            count, self._bytes = self._bytes, 0
        return count

    def reduce(self, now: float, *, cooldown: float = 10.0, throttled: bool = False) -> None:
        self.limit = 1 if throttled else max(1, self.limit // 2)
        self._probe_after = max(self._probe_after, now + cooldown)
        self._baseline = self.rate = 0.0
        self._take(now)

    def sample(self, now: float, speed_mib: float | None = None) -> None:
        elapsed = now - self._start
        if elapsed < WINDOW:
            return
        if memory_pressure():
            self.reduce(now)
            return
        rate = self._take(now) / elapsed
        previous, self.rate = self.rate, rate
        if not rate:
            self._baseline = 0.0
            return
        if self._baseline:
            # Keep the new slot only for a measurable gain. Avoid oscillation on noise.
            baseline, self._baseline = self._baseline, 0.0
            if rate < baseline * 1.08:
                self.limit -= 1
                self._probe_after = now + 30
                return
        elif previous and rate < previous * 0.70 and self.limit > 1:
            self.limit -= 1
            self._probe_after = now + 10
            return
        if speed_mib and rate >= speed_mib * 1024**2 * 0.92:
            return
        if now >= self._probe_after and self.limit < MAX_PARALLEL:
            self._baseline = rate
            self.limit += 1
