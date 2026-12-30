"""Share one read-only Photos scan between concurrent uploads with lost receipts."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from threading import Lock
from typing import Any

from lllarge.backends.base import UploadReceipt
from lllarge.errors import AuthExpiredError, PermanentAssetError, TransientNetworkError

MAX_BATCH = 16
COLLECT_SECONDS = 0.010
_Key = tuple[str, int, str]
_Pair = tuple[str, int]
MAX_HINTS = 128


@dataclass(slots=True)
class _Window:
    # Waiting producers may not have entered the bounded queue yet.
    throttle: tuple[Any, TransientNetworkError] | None = None


@dataclass(slots=True)
class _Check:
    client: Any
    key: _Key
    future: asyncio.Future[str | None]
    window: _Window


class UploadReconciliation:
    """One worker per backend, at most one batch scanning and one queued."""

    def __init__(
        self,
        current: Callable[[], Any],
        photos: Callable[[Any], Any],
        hash_stream: Callable[[Any, str, int], str],
    ) -> None:
        self._current = current
        self._photos = photos
        self._hash_stream = hash_stream
        self._queue: asyncio.Queue[_Check] = asyncio.Queue(MAX_BATCH)
        self._window = _Window()
        self._worker: asyncio.Task[None] | None = None
        self._lock = Lock()
        self._hints: OrderedDict[_Pair, tuple[UploadReceipt | None, str | None]] = OrderedDict()
        self._cursor: str | None = None

    def clear_hints(self) -> None:
        with self._lock:
            self._hints.clear()
            self._cursor = None

    def set_cursor(self, client: Any, token: str | None) -> None:
        with self._lock:
            if client is self._current():
                self._cursor = token

    def remember_hint(
        self,
        client: Any,
        name: str,
        size: int,
        ids: UploadReceipt | None,
        checksum: str | None,
    ) -> bool:
        # A failed registration is never evidence of a successful upload. These
        # short-lived hints only change search order and cannot skip a byte check.
        if not isinstance(ids, UploadReceipt):
            ids = None
        if not isinstance(checksum, str) or not checksum.strip() or len(checksum) > 256:
            checksum = None
        with self._lock:
            if (ids or checksum) and client is self._current():
                self._hints[name, size] = ids, checksum
                self._hints.move_to_end((name, size))
                if len(self._hints) > MAX_HINTS:
                    self._hints.popitem(last=False)
                return bool(ids or (checksum and self._cursor))
        return False

    def _candidates(self, client: Any, remaining: dict[_Pair, set[str]]) -> Iterator[Any]:
        with self._lock:
            hints = [self._hints[key] for key in remaining if key in self._hints]
            cursor = self._cursor
        photos = self._photos(client)
        tried = set()
        if hints and callable(getattr(photos, "recovery_candidates", None)):
            ids = {pair.asset_id: pair.master_id for pair, _ in hints if pair}
            checksums = {digest for pair, digest in hints if digest and not pair}
            for photo in photos.recovery_candidates(ids, cursor, checksums):
                self._validate(client)
                if (photo.filename, photo.size) in remaining and photo.download_url("original"):
                    tried.add(photo.id)
                    yield photo
            if not remaining:
                return
        self._validate(client)
        for photo in photos.all:
            if not tried or getattr(photo, "id", None) not in tried:
                yield photo

    def _validate(self, client: Any) -> None:
        if client is not self._current() or client.requires_2fa or not client.is_trusted_session:
            raise AuthExpiredError("iCloud session changed during verification", http_status=401)

    def check_registration(
        self,
        client: Any,
        name: str,
        size: int,
        sha256: str,
        can_poll: Callable[[], bool],
    ) -> str | None:
        """One pair lookup or one page of changes, then at most one original."""
        self._validate(client)
        with self._lock:
            hint = self._hints.get((name, size))
            cursor = self._cursor
        if not hint or not sha256 or not can_poll():
            return None
        pair, checksum = hint
        photos = self._photos(client)
        if pair:
            candidates = photos.recovery_candidates({pair.asset_id: pair.master_id}, None, set())
        elif checksum and cursor and callable(getattr(photos, "registration_page", None)):
            try:
                token, candidates = photos.registration_page(cursor, checksum)
            except PermanentAssetError:
                # Expired hint. The final audit has an independent, complete snapshot.
                token, candidates = None, ()
            self._validate(client)
            with self._lock:
                if client is self._current() and self._cursor == cursor:
                    self._cursor = token
        else:
            return None
        for photo in candidates:
            self._validate(client)
            if (pair and photo.id != pair.asset_id) or (photo.filename, photo.size) != (name, size):
                continue
            url = photo.download_url("original")
            if not url or not can_poll():
                return None
            digest = self._hash_stream(client, url, size)
            self._validate(client)
            return photo.id if digest == sha256 and can_poll() else None
        return None

    async def find(self, client: Any, name: str, size: int, sha256: str) -> str | None:
        self._validate(client)
        future = asyncio.get_running_loop().create_future()
        await self._queue.put(_Check(client, (name, size, sha256), future, self._window))
        if self._worker is None:
            self._worker = asyncio.create_task(self._drain())
        result = await future
        self._validate(client)
        return result

    async def _drain(self) -> None:
        try:
            while not self._queue.empty():
                if not self._queue.full():
                    await asyncio.sleep(COLLECT_SECONDS)
                # Freeze membership before the first page. Late arrivals must also see
                # any photos that have already been examined in this pass.
                batch = [self._queue.get_nowait() for _ in range(self._queue.qsize())]
                try:
                    await self._check_batch(batch)
                finally:
                    for request in batch:
                        self._queue.task_done()
                        if not request.future.done():
                            request.future.cancel()
        finally:
            self._worker = None

    async def _check_batch(self, batch: list[_Check]) -> None:
        client = self._current()
        valid = []
        for request in batch:
            if request.future.done():
                continue
            if request.client is not client:
                request.future.set_exception(AuthExpiredError("Session changed", http_status=401))
                continue
            throttle = request.window.throttle
            if throttle and throttle[0] is client:
                request.future.set_exception(throttle[1])
                continue
            valid.append(request)
        if not valid:
            return
        answers: dict[_Key, str | PermanentAssetError] = {}
        failure = None
        try:
            await asyncio.to_thread(self._scan, client, {r.key for r in valid}, answers)
        except Exception as exc:
            # A failed page must never be mistaken for an exhausted catalog.
            failure = exc
            if isinstance(exc, TransientNetworkError) and exc.http_status in (421, 429, 503):
                # Give all existing callers the same backoff, including blocked puts.
                # The engine schedules future attempts after the shared cooldown.
                self._window.throttle = client, exc
                self._window = _Window()
        for request in valid:
            if not request.future.done():
                answer = answers.get(request.key, failure)
                if isinstance(answer, Exception):
                    request.future.set_exception(answer)
                else:
                    request.future.set_result(answer)

    def _scan(
        self,
        client: Any,
        keys: set[_Key],
        answers: dict[_Key, str | PermanentAssetError],
    ) -> None:
        self._validate(client)
        remaining: dict[tuple[str, int], set[str]] = {}
        for name, size, sha256 in keys:
            remaining.setdefault((name, size), set()).add(sha256)
        for photo in self._candidates(client, remaining):
            self._validate(client)
            pair = (photo.filename, photo.size)
            wanted = remaining.get(pair)
            if not wanted:
                continue
            try:
                # Apple's checksum is opaque. Hash each candidate once, without staging.
                url = photo.download_url("original")
                if not url:
                    continue
                digest = self._hash_stream(client, url, photo.size)
                asset_id = getattr(photo, "id", None) or getattr(photo, "asset_id", None)
                if digest not in wanted or not isinstance(asset_id, str) or not asset_id.strip():
                    continue
                answers[(*pair, digest)] = asset_id
                wanted.remove(digest)
            except PermanentAssetError as exc:
                # A broken original must not quarantine other filenames in the batch.
                for digest in wanted:
                    answers[(*pair, digest)] = exc
                wanted.clear()
            if not wanted:
                del remaining[pair]
            if not remaining:
                break
