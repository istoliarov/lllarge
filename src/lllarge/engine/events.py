"""In-process async EventBus for real-time SSE streaming to UI clients."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any


class EventBus:
    """Broadcasts structured JSON events to all connected SSE subscribers."""

    def __init__(
        self,
        max_queue: int = 256,
        *,
        observer: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._observer = observer
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._max_queue = max_queue
        self._loop: asyncio.AbstractEventLoop | None = None

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        # Job diagnostics must work with the window closed and without an SSE
        # subscriber. A broken observer must never interrupt a running job.
        if self._observer is not None:
            with suppress(Exception):
                self._observer(event_type, data)
        # High-volume transport diagnostics are aggregated locally by the journal.
        # Individual requests would crowd out progress events in bounded SSE queues.
        if event_type in (
            "upload_stage",
            "upload_deferred",
            "auto_reduced",
            "registration_cache",
            "transfer_level",
            "auto_hold",
            "confirmation_result",
            "audit_checks",
        ):
            return
        payload = {
            "type": event_type,
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            **data,
        }
        # Scanner and HTTP download callbacks run on worker threads. Only the
        # subscribing event loop may touch asyncio.Queue and its waiting futures.
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._deliver, payload)

    def _deliver(self, payload: dict[str, Any]) -> None:
        for q in self._subscribers:
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> AsyncIterator[str]:
        """Eagerly register a subscriber queue and return an SSE async iterator."""
        self._loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue)
        self._subscribers.add(q)

        async def _iter() -> AsyncIterator[str]:
            try:
                while True:
                    ev = await q.get()
                    yield f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
            finally:
                self._subscribers.discard(q)

        return _iter()
