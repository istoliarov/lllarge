"""Space out Photos request starts across all workers of a single account."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from lllarge.backends.base import ConfirmationDeferred
from lllarge.errors import LLLargeError, RequestDeferred

# Local smoothing parameters, independent of the number of open transfers. An idle
# interval never accumulates permits for a subsequent burst.
MIN_GAP = 0.005
INITIAL_GAP = 0.020
MAX_GAP = 0.250
RECOVERY_SUCCESSES = 8
THROTTLED = (421, 429, 503)


@dataclass(slots=True)
class RequestOutcome:
    status: int | None = None
    retry_after: float = 0.0


class RequestPacer:
    """Gate only the start of an HTTP operation, never the streaming body or retries."""

    def __init__(
        self, *, remaining: Callable[[], float] = lambda: 0.0,
        is_paused: Callable[[], bool] = lambda: False,
        observe: Callable[[str, float, int | None, float], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.remaining = remaining
        self.is_paused = is_paused
        self.observe = observe
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next = 0.0
        self._blocked_until = 0.0
        self._gap = INITIAL_GAP
        self._successes = 0

    def _admit(self, stage: str) -> float:
        while True:
            if stage in ("reserve", "upload") and self.is_paused():
                raise ConfirmationDeferred()
            with self._lock:
                now = self._clock()
                remaining = max(self.remaining(), self._blocked_until - now)
                if remaining > 0:
                    # Park the queue entry in the engine, not a worker thread here.
                    raise RequestDeferred("Service cooldown", retry_after=remaining)
                wait = self._next - now
                if wait <= 0:
                    self._next = now + self._gap
                    return now
            # Check for a newly reported 503 or pause before actually sending.
            self._sleep(min(wait, 0.05))

    def _feedback(self, start: float, end: float, outcome: RequestOutcome) -> None:
        with self._lock:
            if outcome.status in THROTTLED:
                # The HTTP worker sees a failure before the async scheduler. Close
                # the gap immediately, then let the engine enforce its own backoff.
                if start >= self._blocked_until:
                    self._gap = min(MAX_GAP, max(0.10, self._gap * 2))
                self._blocked_until = max(self._blocked_until, end + (outcome.retry_after or 0.05))
                self._successes = 0
            elif start >= self._blocked_until and outcome.status and 200 <= outcome.status < 300:
                self._successes += 1
                if self._successes == RECOVERY_SUCCESSES:
                    self._gap = max(MIN_GAP, self._gap * 0.8)
                    self._successes = 0
            else:
                self._successes = 0

    @contextmanager
    def request(self, stage: str) -> Iterator[RequestOutcome]:
        queued = self._clock()
        start = self._admit(stage)
        outcome = RequestOutcome()
        try:
            yield outcome
        except LLLargeError as exc:
            outcome.status = exc.http_status
            outcome.retry_after = getattr(exc, "retry_after", None) or 0.0
            raise
        finally:
            end = self._clock()
            self._feedback(start, end, outcome)
            if self.observe is not None:
                try:
                    self.observe(stage, end - start, outcome.status, start - queued)
                except Exception:
                    # A diagnostic failure must never cause a write to be replayed.
                    pass
