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
CONTROL_MAX_GAP = 4.0
FASTER_GAP = {4.0: 2.0, 2.0: 1.0, 1.0: 0.75, 0.75: CONTROL_GAP}
TRIAL_GAP = 1.0
CONTROL_MEMORY = 300.0
PROBE_WINDOW = 20.0
RECOVERY_WINDOW = 60.0
OUTAGE_WINDOW = 60.0
MIN_SPEED_RATIO = 0.8


class _UploadPace:
    """One bounded sample shared by reserve and register, under the pacer's lock."""

    def __init__(self) -> None:
        self.gap = CONTROL_GAP
        self._hold_until = 0.0
        self._last_503: float | None = None
        self._penalized = False
        self._baseline = 0.0
        self._previous_gap = CONTROL_GAP
        self._weak = False
        self._last_start = 0.0
        self._reset_sample(0.0)

    def _reset_sample(self, now: float) -> None:
        self._changed = now
        self._since: float | None = None
        self._successes = self._delayed = self._count = self._bytes = 0

    def admit(self, now: float, delayed: bool) -> None:
        # Exclude long pauses and the server cooldown from throughput comparisons.
        if now - self._last_start > RECOVERY_WINDOW:
            self._baseline = 0.0
            self._weak = False
            self._reset_sample(now)
        self._last_start = now
        if self._since is None:
            self._since = now
        self._delayed += delayed

    def confirmed(self, size: int, started_at: float) -> None:
        if self._since is not None and started_at >= self._changed and size > 0:
            self._count += 1
            self._bytes += size

    def throttle(self, now: float, status: int, new_outage: bool) -> None:
        # One penalty per incident, even if a 429 follows an overlapping 503.
        # An isolated 503 still stops admissions, but is weak evidence about pace.
        repeated = self._last_503 is not None and now - self._last_503 <= OUTAGE_WINDOW
        if new_outage:
            self._penalized = False
            self._last_503 = now if status == 503 else None
        if not self._penalized and (status != 503 or (new_outage and repeated)):
            # Round up from 750 ms so a protective step never gets weaker.
            self.gap = 2.0 if self.gap == 0.75 else min(CONTROL_MAX_GAP, self.gap * 2)
            self._penalized = True
        if status in (421, 429):
            self._hold_until = max(self._hold_until, now + CONTROL_MEMORY)
        elif self._baseline and new_outage and repeated:
            # A refusal during a faster trial is a reason to let the old pace settle.
            self._hold_until = max(self._hold_until, now + RECOVERY_WINDOW)
        self._baseline = 0.0
        self._weak = False
        self._reset_sample(now)

    def feedback(self, start: float, end: float, outcome: RequestOutcome) -> None:
        if self._since is None or start < self._changed or outcome.start_gap_ms != self.gap * 1000:
            return
        if not outcome.status or not 200 <= outcome.status < 300:
            self._successes = 0
            return
        if self.gap == CONTROL_GAP and not self._baseline:
            return
        self._successes += 1
        elapsed = end - self._since
        if (
            self._successes < RECOVERY_SUCCESSES
            or self._count < 2
            or elapsed < PROBE_WINDOW
            or start < self._hold_until
        ):
            return

        rate = self._bytes / elapsed
        if self._baseline and rate < self._baseline * MIN_SPEED_RATIO:
            # One weak sample can just mean differently sized files.
            if not self._weak:
                self._weak = True
                self._reset_sample(end)
                return
            self.gap = self._previous_gap
            self._hold_until = end + RECOVERY_WINDOW
            self._baseline = 0.0
            outcome.pace_change = "slower"
        else:
            self._baseline = 0.0
            self._weak = False
            if self.gap == CONTROL_GAP:
                return
            # Try earlier only when ready requests actually waited for this gap.
            if self._delayed < 2 and elapsed < RECOVERY_WINDOW:
                return
            self._baseline = rate
            self._previous_gap = self.gap
            self.gap = FASTER_GAP[self.gap]
            outcome.pace_change = "faster" if self._delayed >= 2 else "recovered"
        outcome.confirmed_bps = round(rate)
        self._weak = False
        self._reset_sample(end)


class RequestPacer:
    """Gate only the start of an HTTP operation, never the streaming body or retries."""

    def __init__(
        self,
        *,
        remaining: Callable[[], float] = lambda: 0.0,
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
        self._pace = _UploadPace()
        self._parallel_probe = False
        self._pre_trial_gap: float | None = None
        self._control_next = 0.0
        self._last_control_start = 0.0
        self._last_control_stage = ""
        self._queue: deque[tuple[object, str]] = deque()
        self._busy: set[str] = set()
        self._starts: dict[str, deque[float]] = {}

    def upload_pace_since(self) -> float:
        with self._lock:
            return self._pace._changed

    def begin_upload_probe(self, since: float, *, third: bool = False) -> bool:
        # The check and reservation share the HTTP feedback lock. A late reply
        # cannot speed up the transport between deciding and adding a sender.
        with self._lock:
            now = self._clock()
            if (
                self._parallel_probe
                or self.remaining() > 0
                or now < self._blocked_until
                or self._pace._changed > since
                or self._pace._baseline
                or now < self._pace._hold_until
                or (third and self._pace.gap > TRIAL_GAP)
            ):
                return False
            if third:
                self._pre_trial_gap = self._pace.gap
                self._pace.gap = TRIAL_GAP
                self._control_next = max(self._control_next, self._last_control_start + TRIAL_GAP)
            self._parallel_probe = True
            return True

    def end_upload_probe(self) -> None:
        with self._lock:
            self._parallel_probe = False
            if self._pre_trial_gap is not None:
                self._pace.gap = self._pre_trial_gap
                self._pre_trial_gap = None
            self._pace._reset_sample(self._clock())

    def confirmed(self, size: int, started_at: float) -> None:
        with self._lock:
            self._pace.confirmed(size, started_at)

    def registration_event(self, action: str) -> None:
        """Report a local receipt transition without adding a request to the totals."""
        if self.observe:
            with suppress(Exception):
                self.observe("registration_" + action, 0.0, RequestOutcome(), 0.0)

    def _next_ticket(self) -> tuple[object, str] | None:
        # Finish a streamed file before reserving another one, then give a
        # waiting reservation a turn. Preserve FIFO within each endpoint.
        preferred = "reserve" if self._last_control_stage == "register" else "register"
        first = None
        for ticket in self._queue:
            if ticket[1] in self._busy:
                continue
            if ticket[1] == preferred:
                return ticket
            first = first or ticket
        return first

    def _admit(self, stage: str, outcome: RequestOutcome) -> float:
        ticket = (object(), stage) if stage in CONTROL_STAGES else None
        delayed = False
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
                        if self._next_ticket() != ticket:
                            self._lock.wait(0.05)
                            continue
                        # Count only spacing at the head of the eligible queue. Waiting
                        # for the previous HTTP operation is not a local bottleneck.
                        if self._control_next - max(due, now) >= 0.1:
                            delayed = True
                        due = max(due, self._control_next)
                    if now >= due:
                        self._next = now + self._gap
                        if ticket:
                            self._busy.add(stage)
                            self._pace.admit(now, delayed)
                            gap = self._pace.gap
                            outcome.start_gap_ms = round(gap * 1000)
                            self._last_control_start = now
                            self._last_control_stage = stage
                            self._control_next = now + gap
                        starts = self._starts.setdefault(outcome.service, deque())
                        while starts and starts[0] <= now - 300:
                            starts.popleft()
                        starts.append(now)
                        outcome.starts = sum(t > now - 1 for t in starts)
                        outcome.windows = (
                            sum(t > now - 10 for t in starts),
                            sum(t > now - 60 for t in starts),
                            len(starts),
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
                    # A server response supersedes the temporary trial setting.
                    self._pre_trial_gap = None
                    self._pace.throttle(end, outcome.status, start >= self._blocked_until)
                    self._control_next = max(self._control_next, end + self._pace.gap)
                elif not self._parallel_probe and start >= self._blocked_until:
                    self._pace.feedback(start, end, outcome)
                    if outcome.pace_change:
                        self._control_next = self._last_control_start + self._pace.gap
                outcome.gap_ms = round(self._pace.gap * 1000)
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
        service = (
            "photosupload"
            if stage in CONTROL_STAGES
            else ("media" if media or stage in ("upload", "download") else "cloudkit")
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
