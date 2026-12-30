"""Bounded per-attempt counters shared by HTTP threads and the event loop."""

from __future__ import annotations

from collections import deque
from threading import Lock


class _RecentRate:
    """Keep five seconds in 50 ms buckets, including both partial edges."""

    _TICKS_PER_SECOND = 20
    _SECONDS = 5

    def __init__(self, start: float) -> None:
        self.start = start
        self.samples: deque[tuple[float, int]] = deque(
            maxlen=self._SECONDS * self._TICKS_PER_SECOND + 1
        )

    def add(self, now: float, delta: int) -> None:
        # Concurrent HTTP callbacks can acquire the lock out of timestamp order.
        if self.samples:
            now = max(now, self.samples[-1][0])
            ticks = self._TICKS_PER_SECOND
            if int(now * ticks) == int(self.samples[-1][0] * ticks):
                delta += self.samples.pop()[1]
        self.samples.append((now, delta))

    def speed(self, now: float) -> float:
        elapsed = min(self._SECONDS, now - self.start)
        cutoff = now - self._SECONDS
        recent = sum(size for timestamp, size in self.samples if timestamp > cutoff)
        return round(recent / elapsed, 1) if elapsed > 0 else 0.0


class TransferProgress:
    def __init__(self, now: float) -> None:
        self._start = now
        self._lock = Lock()
        self._bytes = 0
        self._recent = _RecentRate(now)
        self._files: dict[int, _File] = {}

    def begin(self, item_id: int, name: str, size: int, now: float, offset: int = 0) -> None:
        with self._lock:
            self._files[item_id] = _File(name, size, now, offset)

    def finish(self, item_id: int) -> None:
        with self._lock:
            self._files.pop(item_id, None)

    def update(
        self,
        item_id: int,
        done: int,
        total: int,
        offset: int,
        now: float,
    ) -> int:
        with self._lock:
            file = self._files[item_id]
            delta = max(0, done - max(file.done, offset))
            file.done = max(file.done, done)
            file.total = total
            self._bytes += delta
            if delta:
                file.recent.add(now, delta)
                # Keep completed short files in the job rate after their rows disappear.
                self._recent.add(now, delta)
            return delta

    def file_speed(self, item_id: int, now: float) -> float:
        with self._lock:
            return self._files[item_id].recent.speed(now)

    def snapshot(self, now: float) -> dict:
        with self._lock:
            rows = [
                {
                    "item_id": key,
                    "filename": file.name,
                    "bytes_done": file.done,
                    "total_bytes": file.total,
                    "speed_bps": file.recent.speed(now),
                }
                for key, file in self._files.items()
            ]
            return {
                "transfers": rows,
                "speed_bps": self._recent.speed(now),
                "average_bps": (
                    round(self._bytes / (now - self._start), 1) if now > self._start else 0.0
                ),
            }


class _File:
    def __init__(self, name: str, size: int, now: float, offset: int) -> None:
        self.name = name
        self.total = size
        self.done = offset
        self.recent = _RecentRate(now)
