"""Gallery transport tests. Only synthetic CloudKit records and lazy byte sources."""

from __future__ import annotations

import asyncio
from collections import deque
from copy import deepcopy
from threading import Event
from types import SimpleNamespace

import pytest
import requests

from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.media import CHUNK_BYTES, PREVIEW_LIMIT, THUMB_LIMIT
from lllarge.backends.photos_api import PhotosAPI
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    RequestDeferred,
    TransientNetworkError,
)
from lllarge.models import RemoteAsset

BASE = "https://example.icloud-content.com/"
JPEG = b"\xff\xd8\xff\xe0synthetic\xff\xd9"


def resource(name: str, size: int = len(JPEG)) -> dict:
    return {"value": {"fileChecksum": name, "size": size, "downloadURL": BASE + name}}


class Response:
    def __init__(self, status: int, data: bytes | int = b"", **headers):
        self.status_code = status
        self.data = data
        self.headers = headers
        self.read = 0
        self.closed = Event()

    def iter_content(self, chunk_size):
        assert chunk_size == CHUNK_BYTES
        if isinstance(self.data, bytes):
            self.read += len(self.data)
            yield self.data
            return
        while self.read < self.data:
            n = min(chunk_size, self.data - self.read)
            self.read += n
            yield b"x" * n

    def close(self):
        self.closed.set()


def segment(first: int, last: int, size: int) -> Response:
    count = last - first + 1
    return Response(
        206,
        count,
        **{"Content-Range": f"bytes {first}-{last}/{size}", "Content-Length": str(count)},
    )


class Photos(PhotosAPI):
    def __init__(self):
        super().__init__(session=self, webservices={}, params={})
        self.assets = {}
        self.calls = []
        self.responses = deque()
        self.lookups = []

    def add(self, name="clip", *, size=1024, kind="video") -> RemoteAsset:
        movie = kind == "video"
        filename = name + (".MOV" if movie else ".HEIC")
        self.assets[name] = {
            "recordName": name,
            "recordType": "CPLAsset",
            "fields": {"masterRef": {"value": {"recordName": name + "-master"}}},
        }
        self.assets[name + "-master"] = {
            "recordName": name + "-master",
            "recordType": "CPLMaster",
            "fields": {
                "filenameEnc": {"type": "STRING", "value": filename},
                "resOriginalRes": resource("original", size),
                "resOriginalFileType": {"value": "com.apple.quicktime-movie" if movie else "heic"},
            },
        }
        return RemoteAsset(
            remote_asset_id=name,
            filename=filename,
            size_bytes=size,
            checksum="original",
            media_type=kind,
            is_live_photo=kind == "live_photo",
        )

    def cloudkit(self, path, payload):
        assert path == "/records/lookup"
        names = [r["recordName"] for r in payload["records"]]
        keys = payload["desiredKeys"]
        self.lookups.append((names, keys))
        records = []
        for name in reversed(names):
            if name not in self.assets:
                records.append({"recordName": name, "serverErrorCode": "NOT_FOUND"})
                continue
            record = deepcopy(self.assets[name])
            record["fields"] = {k: v for k, v in record["fields"].items() if k in keys}
            records.append(record)
        return {"records": records}

    def get(self, url, *, headers, stream, allow_redirects, timeout):
        assert stream and not allow_redirects and headers["Accept-Encoding"] == "identity"
        self.calls.append((url, headers.get("Range")))
        return self.responses.popleft()


@pytest.fixture
def client(tmp_path):
    photos = Photos()
    backend = ICloudPhotosBackend(tmp_path)
    backend._api = SimpleNamespace(photos=photos, requires_2fa=False, is_trusted_session=True)
    return backend, photos


async def test_still_batch_uses_edited_record_then_master_and_never_video(client, tmp_path):
    backend, photos = client
    photo = photos.add("photo", kind="photo")
    video = photos.add()
    live = photos.add("live", kind="live_photo")
    photos.assets["photo"]["fields"]["resJPEGThumbRes"] = resource("adjusted")
    photos.assets["photo-master"]["fields"]["resJPEGThumbRes"] = resource("old")
    photos.assets["live-master"]["fields"]["resJPEGThumbRes"] = resource("live-preview")
    photos.assets["clip"]["fields"]["resVidSmallRes"] = resource("not-a-jpeg")
    photos.assets["clip-master"]["fields"]["resJPEGThumbRes"] = resource("cover")
    photos.assets["photo"]["fields"]["resJPEGLargeRes"] = resource("large")
    photos.responses.extend(Response(200, JPEG) for _ in range(4))
    async with backend._media_reader() as reader:
        results = await asyncio.gather(*(reader.preview(a, False) for a in [photo, video, live]))
    assert results == [JPEG] * 3
    assert sorted(photos.calls) == [
        (BASE + name, None) for name in ("adjusted", "cover", "live-preview")
    ]
    assert await backend.preview(photo, large=True) == JPEG
    assert photos.calls[-1] == (BASE + "large", None)
    assert len(photos.lookups) == 2
    assert all(
        "resVidSmallRes" not in keys and "resOriginalRes" not in keys for _, keys in photos.lookups
    )
    assert not list(tmp_path.iterdir())


async def test_missing_or_oversized_preview_never_falls_back_to_original(client):
    backend, photos = client
    asset = photos.add()
    photos.assets["clip"]["fields"].update(
        resVidSmallRes=resource("video"), resJPEGThumbRes=resource("thumb", THUMB_LIMIT + 1)
    )
    with pytest.raises(FileNotFoundError):
        await backend.preview(asset)
    large = photos.add("large", kind="photo")
    photos.assets["large"]["fields"]["resJPEGLargeRes"] = resource("huge", PREVIEW_LIMIT + 1)
    with pytest.raises(FileNotFoundError):
        await backend.preview(large, large=True)
    hidden = photos.add("hidden", kind="photo")
    photos.assets["hidden"]["fields"].update(isHidden={"value": 1}, resJPEGThumbRes=resource("x"))
    with pytest.raises(FileNotFoundError):
        await backend.preview(hidden)
    del photos.assets["large"]
    with pytest.raises(FileNotFoundError):
        await backend.preview(large.model_copy(update={"checksum": "changed"}))
    assert not photos.calls
    assert await backend.video_variants(large) == []


@pytest.mark.parametrize("body", [b"X" * len(JPEG), JPEG[:-1], JPEG + b"x"])
async def test_invalid_jpeg_rejected(client, body):
    backend, photos = client
    asset = photos.add()
    photos.assets["clip"]["fields"]["resJPEGThumbRes"] = resource("thumb")
    response = Response(200, body)
    photos.responses.append(response)
    with pytest.raises((TransientNetworkError, PermanentAssetError)):
        await backend.preview(asset)
    assert response.closed.is_set()


async def test_preview_refreshes_once_and_checks_new_url(client):
    backend, photos = client
    asset = photos.add()
    photos.assets["clip"]["fields"]["resJPEGThumbRes"] = resource("thumb")
    old = Response(403, 500000)
    photos.responses.extend([old, Response(200, JPEG)])
    assert await backend.preview(asset) == JPEG
    assert len(photos.lookups) == 4 and not old.read and old.closed.is_set()
    photos.responses.extend([Response(410), Response(403)])
    with pytest.raises(AuthExpiredError):
        await backend.preview(asset)
    assert len(photos.calls) == 4


async def test_duration_versions_and_exact_range_on_selected_encode(client):
    backend, photos = client
    asset = photos.add()
    photos.assets["clip"]["fields"].update(
        duration={"value": 62_184.0}, resVidMedRes=resource("edited", 600)
    )
    photos.assets["clip-master"]["fields"].update(
        resVidMedRes=resource("plain", 605), resVidSmallRes=resource("small", 200)
    )
    assert (await backend.verify_asset("clip")).duration_seconds == 62
    assert "resVidMedRes" not in photos.lookups[0][1]
    variants = await backend.video_variants(asset)
    assert [(v.quality, v.size, v.mime) for v in variants] == [
        ("medium", 600, "video/mp4"),
        ("small", 200, "video/mp4"),
        ("original", 1024, "video/quicktime"),
    ]
    assert not photos.calls and BASE not in repr(variants)
    photos.responses.extend([segment(0, 3, 600), segment(4, 9, 600)])
    assert [len(b) async for b in backend.video_chunks(asset, variants[0], 0, 9)] == [4, 6]
    assert photos.calls == [(BASE + "edited", "bytes=0-9"), (BASE + "edited", "bytes=4-9")]


@pytest.mark.parametrize("size", [10**9, 20 * 10**9, 50 * 10**9])
async def test_seek_large_video_reads_only_requested_range_and_stops(client, tmp_path, size):
    backend, photos = client
    asset = photos.add(size=size)
    (variant,) = await backend.video_variants(asset)
    offset = size * 9 // 10
    response = segment(offset, size - 1, size)
    photos.responses.extend([response, segment(3, 6, size)])
    stream = backend.video_chunks(asset, variant, offset, size - 1)
    assert len(await anext(stream)) == CHUNK_BYTES
    await stream.aclose()
    assert response.read == CHUNK_BYTES and response.closed.is_set()
    assert [b async for b in backend.video_chunks(asset, variant, 3, 6)] == [b"xxxx"]
    assert photos.calls == [
        (BASE + "original", f"bytes={offset}-{size - 1}"),
        (BASE + "original", "bytes=3-6"),
    ]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "status,headers",
    [
        (200, {}),
        (416, {}),
        (206, {}),
        (206, {"Content-Range": "bytes 3-9/1024"}),
        (206, {"Content-Range": "bytes 4-9/1023"}),
        (206, {"Content-Range": "bytes 4-10/1024"}),
        (206, {"Content-Range": "bytes 4-9/1024", "Content-Length": "10"}),
        (206, {"Content-Range": "bytes 4-9/1024", "Content-Encoding": "gzip"}),
    ],
)
async def test_bad_ranges_never_consume_body(client, status, headers):
    backend, photos = client
    asset = photos.add()
    (variant,) = await backend.video_variants(asset)
    response = Response(status, 1024, **headers)
    photos.responses.append(response)
    with pytest.raises((TransientNetworkError, PermanentAssetError)):
        await anext(backend.video_chunks(asset, variant, 4, 9))
    assert not response.read and response.closed.is_set()


@pytest.mark.parametrize("changed", [True, False])
async def test_short_lived_video_link_must_still_match_version(client, changed):
    backend, photos = client
    asset = photos.add()
    photos.assets["clip"]["fields"]["resVidMedRes"] = resource("v1", 800)
    variant = (await backend.video_variants(asset))[0]
    refreshed = resource("v2", 800)
    if not changed:
        refreshed["value"]["fileChecksum"] = "v1"
    photos.assets["clip"]["fields"]["resVidMedRes"] = refreshed
    expired = Response(410)
    photos.responses.extend([expired, segment(4, 9, 800)])
    stream = backend.video_chunks(asset, variant, 4, 9)
    if changed:
        with pytest.raises(PermanentAssetError):
            await anext(stream)
        assert len(photos.calls) == 1
    else:
        assert [chunk async for chunk in stream] == [b"x" * 6]
        assert photos.calls[-1] == (BASE + "v2", "bytes=4-9")
    assert expired.closed.is_set() and not expired.read


async def test_redirect_validation_and_request_redaction(client, monkeypatch):
    backend, photos = client
    asset = photos.add()
    (variant,) = await backend.video_variants(asset)
    photos.responses.append(Response(302, Location="https://icloud.com.invalid/secret"))
    with pytest.raises(PermanentAssetError):
        await anext(backend.video_chunks(asset, variant, 0, 9))
    assert len(photos.calls) == 1

    def fail(*args, **kwargs):
        raise requests.ConnectionError("private-url")

    monkeypatch.setattr(photos, "get", fail)
    with pytest.raises(TransientNetworkError) as caught:
        await anext(backend.video_chunks(asset, variant, 0, 9))
    assert "private-url" not in str(caught.value)


async def test_gallery_respects_service_cooldown_and_shared_limiter(client, monkeypatch):
    backend, photos = client
    asset = photos.add()
    (variant,) = await backend.video_variants(asset)
    calls = []

    async def wait(n):
        calls.append(n)

    monkeypatch.setattr(backend.bandwidth, "wait_async", wait)
    photos.responses.extend([segment(0, 1, 1024), Response(429, **{"Retry-After": "23"})])
    assert [b async for b in backend.video_chunks(asset, variant, 0, 1)] == [b"xx"]
    assert calls == [2]
    with pytest.raises(RateLimitError) as limited:
        await anext(backend.video_chunks(asset, variant, 0, 1))
    assert limited.value.retry_after == 23
    with pytest.raises(RequestDeferred):
        await anext(backend.video_chunks(asset, variant, 0, 1))
    assert len(photos.calls) == 2


async def test_session_change_stops_in_flight_stream(client):
    backend, photos = client
    size = 2 * CHUNK_BYTES
    asset = photos.add(size=size)
    (variant,) = await backend.video_variants(asset)
    response = segment(0, size - 1, size)
    photos.responses.append(response)
    stream = backend.video_chunks(asset, variant, 0, size - 1)
    assert len(await anext(stream)) == CHUNK_BYTES
    await backend.close()
    with pytest.raises(AuthExpiredError):
        await anext(stream)
    assert backend._media is None and response.read == CHUNK_BYTES and response.closed.is_set()
    with pytest.raises(AuthExpiredError):
        await backend.preview(asset)


async def test_cancel_while_opening_closes_late_response(client, monkeypatch):
    backend, photos = client
    asset = photos.add()
    (variant,) = await backend.video_variants(asset)
    response = segment(0, 9, 1024)
    opened = Event()
    release = Event()

    def slow(*args, **kwargs):
        opened.set()
        release.wait(2)
        return response

    monkeypatch.setattr(photos, "get", slow)
    stream = backend.video_chunks(asset, variant, 0, 9)
    task = asyncio.create_task(anext(stream))
    try:
        assert await asyncio.to_thread(opened.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert await asyncio.to_thread(response.closed.wait, 2)
    assert not response.read
