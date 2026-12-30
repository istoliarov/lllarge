"""Lost receipt recovery against synthetic Photos pages and byte streams only."""

import asyncio
import hashlib
from threading import Event
from types import SimpleNamespace

import pytest

from lllarge.backends import reconciliation
from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    ServiceUnavailableError,
)


def photo(asset_id, name="sample.mov", size=4):
    return SimpleNamespace(
        id=asset_id,
        filename=name,
        size=size,
        download_url=lambda version: f"https://mock.icloud-content.com/{asset_id}",
    )


class Library:
    def __init__(self, pages, data):
        self.pages = pages
        self.data = data
        self.scans = 0
        self.reads = []
        self.api = SimpleNamespace(photos=self, requires_2fa=False, is_trusted_session=True)
        self.session = self

    @property
    def all(self):
        self.scans += 1
        return self.pages()

    def get(self, url, **options):
        assert options["stream"] and not options["allow_redirects"]
        asset_id = url.rsplit("/", 1)[-1]
        self.reads.append(asset_id)
        payload = self.data[asset_id]
        if isinstance(payload, Exception):
            raise payload
        return SimpleNamespace(
            status_code=200,
            iter_content=lambda chunk_size: iter([payload]),
            close=lambda: None,
        )


def find(backend, payload, name="sample.mov"):
    return backend.find_uploaded_file(name, len(payload), hashlib.sha256(payload).hexdigest())


async def test_one_scan_for_conflicting_and_duplicate_keys_stops_early(tmp_path):
    def pages():
        yield photo("other", "unrelated.mov")
        yield photo("different_size", size=100)
        yield photo("wrong_bytes")
        yield photo("first")
        yield photo("second")
        raise AssertionError("No more pages should be fetched")

    cloud = Library(pages, {"wrong_bytes": b"xxxx", "first": b"1234", "second": b"5678"})
    backend = ICloudPhotosBackend(tmp_path)
    backend._api = cloud.api
    results = await asyncio.gather(
        find(backend, b"5678"),
        find(backend, b"1234"),
        find(backend, b"1234"),
    )
    assert results == ["second", "first", "first"]
    assert cloud.scans == 1 and cloud.reads == ["wrong_bytes", "first", "second"]
    assert not backend._asset_cache


async def test_overflow_has_one_serial_scan_per_bounded_batch(tmp_path):
    active = peak = 0

    def pages():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        yield photo("other", "unrelated.mov")
        active -= 1

    cloud = Library(pages, {})
    backend = ICloudPhotosBackend(tmp_path)
    backend._api = cloud.api
    count = 2 * reconciliation.MAX_BATCH + 1
    missing = await asyncio.gather(*(find(backend, i.to_bytes(4)) for i in range(count)))
    assert missing == [None] * count
    assert peak == 1 and active == 0 and cloud.scans == 3
    assert not cloud.reads


async def test_broken_original_isolated_and_unfinished_page_reports_server_delay(tmp_path):
    def pages():
        yield photo("broken", "broken.mov")
        yield photo("first")
        raise ServiceUnavailableError("test", retry_after=22)

    cloud = Library(pages, {"broken": PermanentAssetError("test"), "first": b"1234"})
    backend = ICloudPhotosBackend(tmp_path)
    backend._api = cloud.api
    broken, verified, missing = await asyncio.gather(
        find(backend, b"1234", "broken.mov"),
        find(backend, b"1234"),
        find(backend, b"5678"),
        return_exceptions=True,
    )
    assert isinstance(broken, PermanentAssetError)
    assert verified == "first"
    assert isinstance(missing, ServiceUnavailableError) and missing.retry_after == 22
    assert cloud.scans == 1


@pytest.mark.parametrize("switch", [False, True])
async def test_late_request_restarts_at_page_one_and_never_crosses_sessions(tmp_path, switch):
    started, release = Event(), Event()

    def pages():
        yield photo("first", "first.mov")
        started.set()
        assert release.wait(5)
        yield photo("second")

    cloud = Library(pages, {"first": b"1234", "second": b"5678"})
    other = Library(lambda: iter([photo("other", "first.mov")]), {"other": b"1234"})
    backend = ICloudPhotosBackend(tmp_path)
    backend._api = cloud.api
    pending = asyncio.create_task(find(backend, b"5678"))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        if switch:
            backend._api = other.api
        late = asyncio.create_task(find(backend, b"1234", "first.mov"))
        await asyncio.sleep(0)
        assert cloud.scans == 1 and other.scans == 0
    finally:
        release.set()
    if switch:
        with pytest.raises(AuthExpiredError):
            await pending
        assert await late == "other"
        assert cloud.scans == 1 and not cloud.reads and other.scans == 1
    else:
        assert await pending == "second"
        assert await late == "first"
        assert cloud.scans == 2


async def test_cancelled_waiter_does_not_cancel_shared_scan(tmp_path):
    cloud = Library(lambda: iter([photo("first")]), {"first": b"1234"})
    backend = ICloudPhotosBackend(tmp_path)
    backend._api = cloud.api
    cancelled = asyncio.create_task(find(backend, b"1234"))
    other = asyncio.create_task(find(backend, b"1234"))
    await asyncio.sleep(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert await other == "first"
    assert cloud.scans == 1 and cloud.reads == ["first"]


@pytest.mark.parametrize("error", [RateLimitError, ServiceUnavailableError])
async def test_throttle_applies_to_late_waiters_and_blocked_producers(tmp_path, error):
    started, release = Event(), Event()

    def pages():
        started.set()
        assert release.wait(5)
        raise error("test", retry_after=31)

    cloud = Library(pages, {"first": b"1234"})
    backend = ICloudPhotosBackend(tmp_path)
    backend._api = cloud.api
    pending = asyncio.create_task(find(backend, b"1234"))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        late = [
            asyncio.create_task(find(backend, b"1234")) for _ in range(reconciliation.MAX_BATCH + 2)
        ]
        await asyncio.sleep(0)
    finally:
        release.set()
    results = await asyncio.gather(pending, *late, return_exceptions=True)
    assert all(isinstance(exc, error) and exc.retry_after == 31 for exc in results)
    assert cloud.scans == 1 and not cloud.reads
    # A later retry, scheduled separately by the engine, is not part of this group.
    cloud.pages = lambda: iter([photo("first")])
    assert await find(backend, b"1234") == "first"
    assert cloud.scans == 2
