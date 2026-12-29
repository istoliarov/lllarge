"""One adaptive budget for all jobs using the same account and bandwidth limiter."""

import ctypes
import os
import threading
from collections import deque
from collections.abc import Callable

MIN_PARALLEL = 2
MAX_PARALLEL = 6  # Local safety ceiling, not an Apple API quota.
WINDOW = 10.0
RECOVERY_WINDOW = 300.0
HOLD_SECONDS = 300.0
GROWTH_FACTOR = 1.08
RECOVERY_STEP = 60.0
TRIAL_SECONDS = 30.0
MIN_SUCCESSES = 6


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
        *, cautious_until: float = 0.0, hold_until: float = 0.0,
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

        self.hold_until = hold_until
        self._confirmed_bytes = 0
        self._growth_windows = 0
        self._successes = 0
        self._recent: deque[tuple[float, int, int]] = deque(maxlen=6)
        self._trial_rate = 0.0
        self._trial_start = 0.0
        self._trial_fresh = 0

    def confirmed(self, size: int, started_at: float | None = None) -> None:
        # Only fresh verified payloads count, never metadata-only retries.
        if size > 0:
            self._confirmed_bytes += size
            self._successes += 1
            if self._trial_rate and (started_at is None or started_at >= self._trial_start):
                self._trial_fresh += 1

    def _reset_trial(self) -> None:
        self._recent.clear()
        self._trial_rate = 0.0
        self._trial_fresh = 0

    def record(self, delta: int) -> None:
        # Backend callbacks may run in several HTTP threads.
        with self._lock:
            self._bytes += max(0, delta)

    def _take(self, now: float) -> int:
        self._start = now
        self._confirmed_bytes = 0
        self._successes = 0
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
        http: int | None = None, new_outage: bool = True,
    ) -> None:
        # Only an explicit transport failure may go below the healthy floor.
        previous = self.limit
        if throttled:
            self._lower(1, "unavailable" if http == 503 else "throttle", http)
            if http == 503 and new_outage:
                # A failed higher limit is evidence even on the first 503. Overlapping
                # responses from one outage must not look like a second incident.
                if previous >= 3:
                    self.hold_until = now + HOLD_SECONDS
                elif now < self.cautious_until:
                    # A failure at two is not another failed third-slot trial.
                    self.hold_until = max(self.hold_until, now + RECOVERY_STEP)
                self.cautious_until = now + RECOVERY_WINDOW
        else:
            self._lower(max(1, self.limit // 2), "network", http)
        # A pause between throughput probes must not prolong error recovery.
        self._probe_after = (
            max(self._probe_after, now + cooldown) if previous < MIN_PARALLEL else now + cooldown
        )
        self._baseline = self.rate = 0.0
        self._weak_window = False
        self._growth_windows = 0
        self._reset_trial()
        self._take(now)

    def _steady_trial(self, now: float, capped: bool) -> bool:
        """Try a third slot even when two slots deliver a steady, flat rate."""
        if self._trial_rate:
            elapsed = now - self._trial_start
            if elapsed < TRIAL_SECONDS and not capped:
                return True
            rate = sum(volume for _, volume, _ in self._recent) / elapsed
            if (capped or not self._trial_fresh or sum(n for _, _, n in self._recent) < 3
                    or rate < self._trial_rate * GROWTH_FACTOR):
                self._lower(MIN_PARALLEL, "trial")
                self._probe_after = now + RECOVERY_STEP
            self.rate = rate
            self._reset_trial()
            return True
        if self.limit != MIN_PARALLEL or capped or now < self._probe_after:
            self._recent.clear()
            return False
        recovering = now < self.cautious_until
        if now < self.hold_until or (recovering and now < self._next_growth):
            return True
        # In normal operation the trend detector already handles rapid growth.
        # A single spike surrounded by quieter samples is not a flat baseline.
        rates = [volume / duration for duration, volume, n in self._recent if n]
        if not recovering and rates and max(rates) > 2 * min(rates):
            return False
        elapsed = sum(duration for duration, _, _ in self._recent)
        if (elapsed >= TRIAL_SECONDS and sum(n for _, _, n in self._recent) >= MIN_SUCCESSES
                and len(rates) >= 3 and self._recent[-1][2]):
            self._trial_rate = sum(volume for _, volume, _ in self._recent) / elapsed
            self._recent.clear()
            self._trial_start = now
            self._baseline = self.rate = 0.0
            self._weak_window = False
            self._growth_windows = 0
            self.limit += 1
            self._next_growth = now + RECOVERY_STEP
            return True
        return recovering

    def sample(
        self, now: float, speed_mib: float | None = None, *, upload: bool = True,
    ) -> None:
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
        rate = self._confirmed_bytes / elapsed
        self._recent.append((elapsed, self._confirmed_bytes, self._successes))
        wire_rate = self._take(now) / elapsed
        if memory_pressure():
            self._lower(MIN_PARALLEL, "memory")
            self._growth_windows = 0
            self._baseline = self.rate = 0.0
            self._weak_window = False
            self._reset_trial()
            return
        capped = bool(speed_mib and wire_rate >= speed_mib * 1024**2 * 0.92)
        if upload and self._steady_trial(now, capped):
            return
        if not upload:
            self._reset_trial()
        if not rate:
            # A long video may span many samples. Raw progress cannot justify growth.
            self._growth_windows = 0
            self.rate = 0.0
            self._weak_window = False
            return
        # Compare both windows with the SAME reference. One brief dip during
        # registration or a transition between a photo and a video is harmless.
        probing = bool(self._baseline)
        threshold = self._baseline * GROWTH_FACTOR if probing else self.rate * 0.70
        if rate < threshold:
            self._growth_windows = 0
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
        previous, self.rate = self.rate, rate
        if (capped or now < self.hold_until or now < self._probe_after
                or now < self.cautious_until):
            self._growth_windows = 0
            return
        if previous and rate >= previous * GROWTH_FACTOR:
            self._growth_windows += 1
        else:
            self._growth_windows = 0
        if self._growth_windows >= 2 and self.limit < MAX_PARALLEL:
            self._growth_windows = 0
            self._baseline = rate
            self.limit += 1
            self._next_growth = now + RECOVERY_STEP
