"""Pace the file body that pyicloud passes to its requests session."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

import requests

from lllarge.backends.bandwidth import BandwidthLimiter
from lllarge.backends.base import ProgressCallback

UPLOAD_BLOCK = 64 * 1024


@dataclass(frozen=True)
class _Upload:
    path: Path
    size: int
    limiter: BandwidthLimiter
    progress: ProgressCallback | None


_current: ContextVar[_Upload | None] = ContextVar("lllarge_upload", default=None)
_mount_lock = threading.Lock()


class _Reader:
    def __init__(self, body: BinaryIO, upload: _Upload):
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
