"""Space out Photos request starts across all workers of a single account."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress

from lllarge.backends.base import ConfirmationDeferred, RequestObserver, RequestOutcome
from lllarge.errors import LLLargeError, RequestDeferred

# Local smoothing parameters, independent of the number of open transfers. An idle
# interval never accumulates permits for a subsequent burst.
MIN_GAP = 0.005
INITIAL_GAP = 0.020
MAX_GAP = 0.250
RECOVERY_SUCCESSES = 8
THROTTLED = (421, 429, 503)
CONTROL_STAGES = ("reserve", "register")
CONTROL_GAP = 0.5
CONTROL_MAX_GAP = 8.0
CONTROL_MEMORY = 300.0
CONTROL_RELAX_STEP = 120.0


class RequestPacer:
    """Gate only the start of an HTTP operation, never the streaming body or retries."""

    def __init__(
        self, *, remaining: Callable[[], float] = lambda: 0.0,
        is_paused: Callable[[], bool] = lambda: False,
        observe: RequestObserver | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.remaining = remaining
        self.is_paused = is_paused
        self.observe = observe
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Condition()
        self._next = 0.0
        self._blocked_until = 0.0
        self._gap = INITIAL_GAP
        self._successes = 0
        self._control_gap = CONTROL_GAP
        self._control_next = 0.0
        self._last_control_start = 0.0
        self._relax_after = 0.0
        self._control_successes = 0
        self._queue: deque[tuple[object, str]] = deque()
        self._busy: set[str] = set()
        self._starts: dict[str, deque[float]] = {}

    def registration_event(self, action: str) -> None:
        """Report a local receipt transition without adding a request to the totals."""
        if self.observe:
            with suppress(Exception):
                self.observe("registration_" + action, 0.0, RequestOutcome(), 0.0)

    def _admit(self, stage: str, outcome: RequestOutcome) -> float:
        # FIFO among eligible calls. A slow putAsset must not block reservations,
        # streaming data or lookups. Each control endpoint has one in-flight call.
        ticket = (object(), stage) if stage in CONTROL_STAGES else None
        if ticket:
            with self._lock:
                self._queue.append(ticket)
                self._lock.notify_all()
        try:
            while True:
                with self._lock:
                    now = self._clock()
                    remaining = max(self.remaining(), self._blocked_until - now)
                    if remaining > 0:
                        raise RequestDeferred("Service cooldown", retry_after=remaining)
                    if stage in ("reserve", "upload") and self.is_paused():
                        raise ConfirmationDeferred()
                    due = self._next
                    if ticket:
                        first = next((t for t in self._queue if t[1] not in self._busy), None)
                        if first != ticket:
                            self._lock.wait(0.05)
                            continue
                        due = max(due, self._control_next)
                    if now >= due:
                        self._next = now + self._gap
                        if ticket:
                            self._busy.add(stage)
                            outcome.start_gap_ms = round(self._control_gap * 1000)
                            self._last_control_start = now
                            self._control_next = now + self._control_gap
                        starts = self._starts.setdefault(outcome.service, deque())
                        while starts and starts[0] <= now - 300:
                            starts.popleft()
                        starts.append(now)
                        outcome.starts = sum(t > now - 1 for t in starts)
                        outcome.windows = (
                            sum(t > now - 10 for t in starts),
                            sum(t > now - 60 for t in starts), len(starts),
                        )
                        return now
                self._sleep(min(due - now, 0.05))
        finally:
            if ticket:
                with self._lock:
                    self._queue.remove(ticket)
                    self._lock.notify_all()

    def _feedback(self, stage: str, start: float, end: float, outcome: RequestOutcome) -> None:
        with self._lock:
            if stage in CONTROL_STAGES:
                self._busy.remove(stage)
                self._lock.notify_all()
                if outcome.status in THROTTLED:
                    # Overlapping failures belong to one outage.
                    if start >= self._blocked_until:
                        self._control_gap = min(
                            CONTROL_MAX_GAP, self._control_gap * 2, self._control_gap + 2,
                        )
                    self._control_next = max(self._control_next, end + self._control_gap)
                    self._relax_after = end + CONTROL_MEMORY
                    self._control_successes = 0
                elif (outcome.status and 200 <= outcome.status < 300
                      and start >= self._blocked_until and self._control_gap > CONTROL_GAP):
                    # Idle time alone cannot prove recovery. Only count successes
                    # admitted at the current interval, after the last outage.
                    if outcome.start_gap_ms == round(self._control_gap * 1000):
                        self._control_successes += 1
                        if (start >= self._relax_after
                                and self._control_successes >= RECOVERY_SUCCESSES):
                            self._control_gap = max(CONTROL_GAP, self._control_gap - 1)
                            self._relax_after = end + CONTROL_RELAX_STEP
                            self._control_successes = 0
                            self._control_next = self._last_control_start + self._control_gap
                elif not outcome.status or not 200 <= outcome.status < 300:
                    self._control_successes = 0
                outcome.gap_ms = round(self._control_gap * 1000)
            if outcome.status in THROTTLED:
                # The HTTP worker sees a failure before the async scheduler. Close
                # the gap immediately, then let the engine enforce its own backoff.
                if stage not in CONTROL_STAGES and start >= self._blocked_until:
                    self._gap = min(MAX_GAP, max(0.10, self._gap * 2))
                self._blocked_until = max(self._blocked_until, end + (outcome.retry_after or 0.05))
                self._successes = 0
            elif stage in CONTROL_STAGES:
                return
            elif start >= self._blocked_until and outcome.status and 200 <= outcome.status < 300:
                self._successes += 1
                if self._successes == RECOVERY_SUCCESSES:
                    self._gap = max(MIN_GAP, self._gap * 0.8)
                    self._successes = 0
            else:
                self._successes = 0

    @contextmanager
    def request(self, stage: str, *, media: bool = False) -> Iterator[RequestOutcome]:
        queued = self._clock()
        service = "photosupload" if stage in CONTROL_STAGES else (
            "media" if media or stage in ("upload", "download") else "cloudkit"
        )
        outcome = RequestOutcome(service=service)
        try:
            start = self._admit(stage, outcome)
        except RequestDeferred:
            outcome.deferred = True
            if self.observe:
                with suppress(Exception):
                    self.observe(stage, 0.0, outcome, self._clock() - queued)
            raise
        try:
            yield outcome
        except LLLargeError as exc:
            outcome.status = exc.http_status
            outcome.retry_after = getattr(exc, "retry_after", None) or 0.0
            raise
        finally:
            end = self._clock()
            self._feedback(stage, start, end, outcome)
            if self.observe is not None:
                try:
                    self.observe(stage, end - start, outcome, start - queued)
                except Exception:
                    # A diagnostic failure must never cause a write to be replayed.
                    pass
