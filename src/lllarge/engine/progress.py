"""Bounded per-attempt counters shared by HTTP threads and the event loop."""

from __future__ import annotations

from collections import deque
from threading import Lock


class TransferProgress:
    def __init__(self, now: float) -> None:
        self._start = now
        self._lock = Lock()
        self._bytes = 0
        self._files: dict[int, _File] = {}

    def begin(self, item_id: int, name: str, size: int, now: float, offset: int = 0) -> None:
        with self._lock:
            self._files[item_id] = _File(name, size, now, offset)

    def finish(self, item_id: int) -> None:
        with self._lock:
            self._files.pop(item_id, None)

    def update(
        self, item_id: int, done: int, total: int, offset: int, now: float,
    ) -> int:
        with self._lock:
            file = self._files[item_id]
            delta = max(0, done - max(file.done, offset))
            file.done = max(file.done, done)
            file.total = total
            self._bytes += delta
            if delta:
                # Combine small chunks into quarter-second buckets.
                tick = int(now * 4)
                if file.samples and file.samples[-1][0] == tick:
                    tick_bytes = file.samples.pop()[1] + delta
                else:
                    tick_bytes = delta
                file.samples.append((tick, tick_bytes))
            return delta

    def snapshot(self, now: float) -> dict:
        with self._lock:
            rows = [
                {"item_id": key, "filename": file.name, "bytes_done": file.done,
                 "total_bytes": file.total, "speed_bps": file.speed(now)}
                for key, file in self._files.items()
            ]
            return {
                "transfers": rows,
                "average_bps": round(self._bytes / max(1.0, now - self._start), 1),
            }


class _File:
    def __init__(self, name: str, size: int, now: float, offset: int) -> None:
        self.name = name
        self.total = size
        self.done = offset
        self.start = now
        self.samples: deque[tuple[int, int]] = deque(maxlen=20)

    def speed(self, now: float) -> float:
        # Idle files decay to zero even if no more progress callbacks arrive.
        recent = sum(size for tick, size in self.samples if tick > int(now * 4) - 20)
        return round(recent / min(5.0, max(0.25, now - self.start)), 1)
