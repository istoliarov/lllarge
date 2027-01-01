"""Pace the file body that pyicloud passes to its requests session."""

from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

import requests

from lllarge.backends.bandwidth import BandwidthLimiter
from lllarge.backends.base import ProgressCallback
from lllarge.backends.smart_switch import UploadMetadata
from lllarge.errors import PermanentAssetError

UPLOAD_BLOCK = 64 * 1024


class _BoundedBody:
    """A requests body with progress and Content-Length relative to this resource."""

    def __init__(self, path: Path, length: int, read: Callable[[int], bytes]):
        self.name = str(path)  # Match the source used by monitor_upload.
        self._read = read
        self._length = length
        self._position = 0

    def __len__(self) -> int:
        return self._length

    def tell(self) -> int:
        return self._position

    def read(self, size: int = -1) -> bytes:
        limit = UPLOAD_BLOCK if size < 0 else min(UPLOAD_BLOCK, size)
        if not limit or self._position == self._length:
            return b""
        data = self._read(min(limit, self._length - self._position))
        self._position += len(data)
        return data

    def __iter__(self) -> Iterator[bytes]:
        while data := self.read():
            yield data


class _ResourceReader:
    """Bridge generator chunks to arbitrary HTTP reads with one block of lookahead."""

    def __init__(self, chunks: Iterator[bytes], length: int, expected: str | None):
        self.chunks = chunks
        self.pending = memoryview(b"")
        self.remaining = length
        self.expected = expected
        self.digest = hashlib.sha256() if expected else None

    def _next(self) -> bytes | None:
        try:
            return next(self.chunks, None)
        except (ValueError, OSError) as exc:
            raise PermanentAssetError("Cannot read generated resource") from exc

    def read(self, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            if not self.pending:
                block = self._next()
                if not block or len(block) > self.remaining:
                    raise PermanentAssetError("Invalid generated resource length")
                self.pending = memoryview(block)
            take = min(len(self.pending), size - len(data))
            data.extend(self.pending[:take])
            self.pending = self.pending[take:]
            self.remaining -= take
        if self.digest:
            self.digest.update(data)
        if not self.remaining:
            # Exhaust the generator before handing over the last bytes, even if
            # the HTTP client stops at Content-Length without an extra read.
            if self._next() is not None:
                raise PermanentAssetError("Oversized generated resource")
            if self.digest and self.expected and self.digest.hexdigest() != self.expected.lower():
                raise PermanentAssetError("Generated resource changed")
        return bytes(data)


def _check_version(before: os.stat_result, after: os.stat_result) -> None:
    if (
        not os.path.samestat(before, after)
        or before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
    ):
        raise PermanentAssetError("Upload source changed")


@contextmanager
def open_upload(
    path: Path, stat: os.stat_result, metadata: UploadMetadata | None
) -> Iterator[BinaryIO | _BoundedBody]:
    if metadata is not None and metadata.resource is not None:
        size = metadata.size(stat.st_size)
        metadata.name(path)
        _check_version(stat, path.stat())
        chunks = metadata.resource.chunks(UPLOAD_BLOCK)
        try:
            reader = _ResourceReader(chunks, size, metadata.resource_sha256)
            yield _BoundedBody(path, size, reader.read)
            _check_version(stat, path.stat())
        finally:
            close = getattr(chunks, "close", None)
            if close:
                close()
        return

    # Avoid buffered read-ahead into data following an embedded clip.
    clip = metadata is not None and metadata.length is not None
    with path.open("rb", buffering=0) if clip else path.open("rb") as source:
        if metadata is None:
            yield source
            return

        _check_version(stat, os.fstat(source.fileno()))
        if metadata.length is None:
            yield source
        else:
            size = metadata.size(stat.st_size)
            source.seek(metadata.offset)
            yield _BoundedBody(path, size, source.read)
        _check_version(stat, os.fstat(source.fileno()))


@dataclass(frozen=True)
class _Upload:
    path: Path
    size: int
    limiter: BandwidthLimiter
    progress: ProgressCallback | None


_current: ContextVar[_Upload | None] = ContextVar("lllarge_upload", default=None)
_mount_lock = threading.Lock()


class _Reader:
    def __init__(self, body: BinaryIO | _BoundedBody, upload: _Upload):
        self.body = body
        self.upload = upload

    def read(self, size: int = -1) -> bytes:
        data = self.body.read(min(size, UPLOAD_BLOCK) if size >= 0 else UPLOAD_BLOCK)
        if data:
            self.upload.limiter.wait(len(data))
            if self.upload.progress:
                self.upload.progress(self.body.tell(), self.upload.size)
        return data

    def __getattr__(self, name: str) -> Any:
        return getattr(self.body, name)


class _MediaAdapter(requests.adapters.BaseAdapter):
    """Preserve the existing adapter, connection pool, auth and TLS settings."""

    def __init__(self, inner: requests.adapters.BaseAdapter):
        self.inner = inner

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        upload = _current.get()
        body = request.body
        name = getattr(body, "name", None)
        if upload is None or not isinstance(name, str) or Path(name) != upload.path:
            return self.inner.send(request, **kwargs)
        # The original file has already supplied Content-Length to requests.
        request.body = _Reader(body, upload)
        try:
            return self.inner.send(request, **kwargs)
        finally:
            request.body = body

    def close(self) -> None:
        self.inner.close()


@contextmanager
def monitor_upload(
    session: requests.Session,
    path: Path,
    size: int,
    limiter: BandwidthLimiter,
    progress: ProgressCallback | None,
) -> Iterator[None]:
    # Session-local, installed once. A ContextVar isolates simultaneous uploads.
    if isinstance(session, requests.Session):
        with _mount_lock:
            adapter = session.adapters["https://"]
            if not isinstance(adapter, _MediaAdapter):
                session.mount("https://", _MediaAdapter(adapter))
    token = _current.set(_Upload(path, size, limiter, progress))
    try:
        yield
    finally:
        _current.reset(token)
