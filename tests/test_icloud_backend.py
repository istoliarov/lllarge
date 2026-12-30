"""Unit tests for ICloudPhotosBackend using fake icloudpd objects and streaming HTTP mocks."""

from __future__ import annotations

import hashlib
import tracemalloc
import weakref
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from pyicloud_ipd.exceptions import (
    PyiCloud2SARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudConnectionException,
    PyiCloudServiceNotActivatedException,
)

from lllarge.backends.icloud_photos import (
    ASSET_CACHE_LIMIT,
    ICloudPhotosBackend,
    _classify_icloud_exception,
)
from lllarge.backends.photos_api import PhotosAPI, _registration
from lllarge.backends.photos_http import get_original, parse_retry_after, trusted_url
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    ServiceUnavailableError,
    TransientNetworkError,
)


class _FakeResponse:
    def __init__(self, status_code: int, body: bytes, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {"Content-Length": str(len(body))}
        self.closed = False

    def iter_content(self, chunk_size: int = 8192):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i : i + chunk_size]

    def close(self) -> None:
        self.closed = True


class _FakeSession:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.last_headers: dict[str, str] = {}

    def get(
        self,
        url: str,
        stream: bool = True,
        headers: dict[str, str] | None = None,
        timeout=None,
        allow_redirects=False,
    ):
        self.last_headers = dict(headers or {})
        if "Range" in self.last_headers:
            offset = int(self.last_headers["Range"].split("=")[1].rstrip("-"))
            size = len(self.payload)
            return _FakeResponse(
                206, self.payload[offset:], {"Content-Range": f"bytes {offset}-{size - 1}/{size}"}
            )
        return _FakeResponse(200, self.payload)


class _FakePhoto:
    def __init__(self, pid: str, filename: str, payload: bytes, is_live: bool = False) -> None:
        self.id = pid
        self.filename = filename
        self.size = len(payload)
        self.created = datetime(2023, 8, 27, 11, 57, tzinfo=UTC)
        self.item_type = "image"
        self.is_live_photo = is_live
        self.master_record = {
            "fields": {"resOriginalRes": {"value": {"fileChecksum": f"ck-{pid}"}}}
        }

    def download_url(self, version: str = "original") -> str:
        return f"https://cvws.icloud-content.com/{self.id}/{version}"


class _FakePyiCloudService:
    def __init__(self, apple_id: str, password: str | None = None, **kwargs: Any) -> None:
        self.apple_id = apple_id
        self.requires_2fa = password is not None
        self.is_trusted_session = not self.requires_2fa
        self.two_factor_delivery_method = "trusted_device"
        self.trusted_called = False
        self.logged_out = False
        self.webservices = {"ckdatabasews": {"url": "https://p61-ckdatabasews.icloud.com"}}

        usage = SimpleNamespace(
            total_storage_in_bytes=2_000_000_000_000,
            used_storage_in_bytes=500_000_000_000,
            available_storage_in_bytes=1_500_000_000_000,
            quota_over=False,
            quota_almost_full=False,
        )
        self.account = SimpleNamespace(storage=SimpleNamespace(usage=usage))

        self.sample_payload = b"ORIGINAL-ICLOUD-BYTES-0123456789" * 10
        self.session_obj = _FakeSession(self.sample_payload)
        self.uploaded_paths: list[str] = []
        self._photo = _FakePhoto("p-1", "IMG_0001.HEIC", self.sample_payload, is_live=True)

        def _upload(path: str, album=None):
            self.uploaded_paths.append(path)
            asset_id = "up-mov" if Path(path).suffix == ".mov" else "up-99"
            return SimpleNamespace(id=asset_id, size=Path(path).stat().st_size)

        self.photos = SimpleNamespace(
            all=[self._photo],
            upload=_upload,
            session=self.session_obj,
        )

    def request_2fa_code(self) -> bool:
        return self.requires_2fa

    def validate_2fa_code(self, code: str) -> bool:
        if code == "654321":
            self.requires_2fa = False
            return True
        return False

    def trust_session(self) -> None:
        self.trusted_called = True
        self.is_trusted_session = True

    def logout(self) -> None:
        self.logged_out = True


async def test_bounded_catalog_and_evicted_download(tmp_path):
    service = _FakePyiCloudService("synthetic")
    backend = ICloudPhotosBackend(tmp_path / "sessions")
    backend._api = service
    alive = weakref.WeakSet()

    def album():
        for i in range(14000):
            photo = _FakePhoto(str(i), f"test{i}.jpg", service.sample_payload)
            alive.add(photo)
            yield photo

    service.photos.all = album()
    count = 0
    async for _ in backend.iter_remote_assets():
        count += 1
        assert len(alive) <= ASSET_CACHE_LIMIT
    assert count == 14000
    assert len(backend._asset_cache) == ASSET_CACHE_LIMIT
    assert "0" not in backend._asset_cache
    service.photos.all = {"0": _FakePhoto("0", "test0.jpg", service.sample_payload)}
    target = tmp_path / "test.part"
    await backend.download_asset("0", target)
    assert target.read_bytes() == service.sample_payload
    assert len(backend._asset_cache) == ASSET_CACHE_LIMIT


async def test_catalog_cursor_checks_changes_without_downloading(tmp_path):
    service = _FakePyiCloudService("synthetic")
    backend = ICloudPhotosBackend(tmp_path / "sessions")
    backend._api = service
    assert await backend.catalog_cursor() is None
    service.photos.sync_cursor = lambda: "cursor"
    assert await backend.catalog_cursor() == "cursor"
    service.photos.iter_changes = lambda since: iter(()) if since == "cursor" else iter([1])
    assert await backend.catalog_unchanged("cursor")
    assert not await backend.catalog_unchanged("other")

    def expired(*, since):
        raise ValueError("expired")

    service.photos.iter_changes = expired
    assert not await backend.catalog_unchanged("expired")
    assert not service.session_obj.last_headers


@pytest.mark.parametrize("route", ["cursor", "changes"])
@pytest.mark.parametrize("status,delay", [(503, 1800), (429, 3600), (421, 2100)])
async def test_catalog_probe_preserves_server_pause(tmp_path, route, status, delay):
    def post(url, **opts):
        assert url.endswith("/zones/list" if route == "cursor" else "/changes/zone")
        response = requests.Response()
        response.status_code = status
        response.headers["Retry-After"] = str(delay if status == 429 else 100)
        response._content = (
            b"maintenance" if status == 429 else (f'{{"retryAfter": {delay}}}').encode()
        )
        return nullcontext(response)

    backend = ICloudPhotosBackend(tmp_path / "sessions")
    backend._api = _FakePyiCloudService("synthetic")
    backend._api.photos = PhotosAPI(
        session=SimpleNamespace(post=post),
        params={},
        webservices={"ckdatabasews": {"url": "https://mock.icloud.com"}},
    )
    error = ServiceUnavailableError if status == 503 else RateLimitError
    with pytest.raises(error) as caught:
        if route == "cursor":
            await backend.catalog_cursor()
        else:
            await backend.catalog_unchanged("synthetic")
    assert caught.value.http_status == status and caught.value.retry_after == delay


async def test_incomplete_listing_must_not_look_like_empty_library(tmp_path):
    class TruncatedAlbum(list):
        def __len__(self):
            return 15

    service = _FakePyiCloudService("synthetic")
    backend = ICloudPhotosBackend(tmp_path / "sessions")
    backend._api = service
    service.photos.all = TruncatedAlbum()
    with pytest.raises(TransientNetworkError):
        _ = [item async for item in backend.iter_remote_assets()]


async def test_optional_verification_uses_stream_and_checks_length(tmp_path):
    service = _FakePyiCloudService("synthetic")
    backend = ICloudPhotosBackend(tmp_path / "sessions")
    backend._api = service
    data = b"demo" * 100000
    service.photos.all = [_FakePhoto("id", "sample.jpg", data)]
    [asset] = [item async for item in backend.iter_remote_assets()]
    service.session_obj.payload = data
    assert await backend.hash_original(asset) == hashlib.sha256(data).hexdigest()
    assert service.session_obj.last_headers == {"Accept-Encoding": "identity"}
    for wrong in (data[:-1], data + b"x"):
        service.session_obj.payload = wrong
        with pytest.raises(TransientNetworkError):
            await backend.hash_original(asset)
    assert not service.uploaded_paths


async def test_recovery_hashes_original_and_rejects_incomplete_response(tmp_path):
    service = _FakePyiCloudService("synthetic")
    backend = ICloudPhotosBackend(tmp_path / "sessions")
    backend._api = service
    payload = b"synthetic" * 20000
    service.photos.all = [_FakePhoto("id", "test.mov", payload)]
    digest = hashlib.sha256(payload).hexdigest()
    service.session_obj.payload = b"X" * len(payload)
    assert await backend.find_uploaded_file("test.mov", len(payload), digest) is None
    service.session_obj.payload = payload[:-1]
    with pytest.raises(TransientNetworkError):
        await backend.find_uploaded_file("test.mov", len(payload), digest)
    service.session_obj.payload = payload
    assert await backend.find_uploaded_file("test.mov", len(payload), digest) == "id"
    assert service.uploaded_paths == []


async def test_large_original_verification_is_streamed(tmp_path):
    service = _FakePyiCloudService("synthetic")
    backend = ICloudPhotosBackend(tmp_path / "sessions")
    backend._api = service
    size = 256 * 1024 * 1024
    chunk = b"x" * 65536
    digest = hashlib.sha256()
    for _ in range(size // len(chunk)):
        digest.update(chunk)

    class Stream(_FakeResponse):
        def iter_content(self, chunk_size):
            assert chunk_size == len(chunk)
            for _ in range(size // chunk_size):
                yield b"x" * chunk_size

    response = Stream(200, b"", {"Content-Length": str(size)})
    service.session_obj.get = lambda *a, **kw: response
    service._photo.size = size
    service._photo.filename = "large.mov"
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        assert await backend.find_uploaded_file("large.mov", size, digest.hexdigest()) == "p-1"
        if not tracing:
            peak = tracemalloc.get_traced_memory()[1]
            print("256 MiB verification, peak traced bytes", peak)
            assert peak < 8 * 1024 * 1024
    finally:
        if not tracing:
            tracemalloc.stop()
    assert response.closed


async def test_lost_registration_response_requires_check(tmp_path, monkeypatch):
    service = _FakePyiCloudService("synthetic")
    backend = ICloudPhotosBackend(tmp_path / "sessions")
    backend._api = service
    source = tmp_path / "fake.jpg"
    source.write_bytes(b"sample")

    def lose_response(path):
        from lllarge.backends.upload_stream import _current

        upload = _current.get()
        upload.progress(upload.size, upload.size)
        raise requests.Timeout()

    monkeypatch.setattr(service.photos, "upload", lose_response)
    with pytest.raises(TransientNetworkError) as error:
        await backend.upload_file(source)
    assert error.value.upload_uncertain


async def test_catalog_auth_check_skips_quota_request(tmp_path, monkeypatch):
    backend = ICloudPhotosBackend(tmp_path / "sessions")
    backend._api = _FakePyiCloudService("synthetic")
    backend._account_hint = "synthetic"
    calls = []
    monkeypatch.setattr(backend, "_extract_quota_sync", lambda api: calls.append(api))
    state = await backend.get_auth_state(include_quota=False)
    assert state.authenticated and state.account_key and state.quota is None
    assert calls == []
    await backend.get_auth_state()
    assert calls == [backend._api]


@pytest.mark.asyncio
async def test_icloud_backend_auth_quota_upload_and_range_download(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    created_services: list[_FakePyiCloudService] = []

    def _factory(apple_id: str, password: str | None = None, **kwargs: Any):
        svc = _FakePyiCloudService(apple_id, password, **kwargs)
        created_services.append(svc)
        return svc

    backend = ICloudPhotosBackend(sessions, service_factory=_factory)

    # 1. Login requires 2FA and NEVER persists password on disk
    st1 = await backend.login("user@icloud.com", "super-secret-password")
    assert st1.authenticated is False
    assert st1.requires_2fa is True
    for f in sessions.rglob("*"):
        if f.is_file():
            assert "super-secret-password" not in f.read_text(encoding="utf-8", errors="ignore")

    # 2. Invalid 2FA rejected
    with pytest.raises(AuthExpiredError):
        await backend.submit_2fa_code("000000")

    # 3. Valid 2FA trusts session and exposes iCloud+ quota
    st2 = await backend.submit_2fa_code("654321")
    assert st2.authenticated is True
    assert st2.web_access_ok is True
    assert st2.quota is not None
    assert st2.quota.available_bytes == 1_500_000_000_000
    assert created_services[-1].trusted_called is True

    # 4. Iterate remote assets
    assets = [a async for a in backend.iter_remote_assets()]
    assert len(assets) == 1
    assert assets[0].remote_asset_id == "p-1"
    assert assets[0].checksum == "ck-p-1"
    assert assets[0].is_live_photo is True

    # 5. Upload file & Live Photo pair
    f1 = tmp_path / "test.heic"
    f2 = tmp_path / "test.mov"
    f1.write_bytes(b"heic-bytes")
    f2.write_bytes(b"mov-bytes")
    res = await backend.upload_live_photo_pair(f1, f2, content_identifier="CID-1")
    assert res.remote_asset_id == "up-99"
    assert res.companion_remote_asset_id == "up-mov"
    assert len(created_services[-1].uploaded_paths) == 2

    # 6. Streaming Range download (simulate partial .part file already having 20 bytes)
    part = tmp_path / "out.heic.lllarge.part"
    expected = created_services[-1].sample_payload
    part.write_bytes(expected[:20])
    written = await backend.download_asset("p-1", part, resume_offset=20)
    assert written == len(expected)
    assert created_services[-1].session_obj.last_headers.get("Range") == "bytes=20-"
    assert part.read_bytes() == expected

    # 7. Logout clears state
    await backend.logout()
    st3 = await backend.get_auth_state()
    assert st3.authenticated is False


def test_icloud_exception_classification() -> None:
    assert isinstance(
        _classify_icloud_exception(PyiCloud2SARequiredException("private")),
        AuthExpiredError,
    )
    assert isinstance(
        _classify_icloud_exception(PyiCloudServiceNotActivatedException("no web")),
        AuthExpiredError,
    )
    assert isinstance(
        _classify_icloud_exception(PyiCloudConnectionException("net")),
        TransientNetworkError,
    )
    assert isinstance(
        _classify_icloud_exception(PyiCloudAPIResponseException("throttled", 429)),
        RateLimitError,
    )
    assert isinstance(
        _classify_icloud_exception(PyiCloudAPIResponseException("srv", 503)),
        TransientNetworkError,
    )
    assert isinstance(
        _classify_icloud_exception(PyiCloudAPIResponseException("bad asset", 400)),
        PermanentAssetError,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_exc"),
    [
        (401, AuthExpiredError),
        (429, RateLimitError),
        (503, TransientNetworkError),
        (404, PermanentAssetError),
    ],
)
async def test_icloud_download_http_error_mapping(
    tmp_path: Path, status: int, expected_exc: type[Exception]
) -> None:
    svc = _FakePyiCloudService("user@icloud.com", password=None)
    response = _FakeResponse(status, b"", headers={"Retry-After": "5"})
    svc.photos.session = SimpleNamespace(get=lambda *a, **kw: response)
    backend = ICloudPhotosBackend(tmp_path / "s", service_factory=lambda *a, **kw: svc)
    backend._api = svc
    backend._asset_cache["p-1"] = svc._photo

    with pytest.raises(expected_exc) as raised:
        await backend.download_asset("p-1", tmp_path / "x.part")
    if status == 503:
        assert raised.value.retry_after == 5 and raised.value.http_status == 503
    assert response.closed


@pytest.mark.parametrize("asset", [None, SimpleNamespace(size=4), SimpleNamespace(id="a", size=3)])
async def test_icloud_never_invents_upload_confirmation(tmp_path: Path, asset):
    svc = _FakePyiCloudService("test@example.invalid")
    svc.photos.upload = lambda path: asset
    backend = ICloudPhotosBackend(tmp_path / "session")
    backend._api = svc
    source = tmp_path / "test.heic"
    source.write_bytes(b"data")
    with pytest.raises(PermanentAssetError):
        await backend.upload_file(source)
    assert backend._asset_cache == {}


@pytest.mark.parametrize("content_range", ["", "bytes 0-5/6", "bytes 2-4/6", "bytes 2-6/7"])
async def test_range_mismatch_preserves_partial_file(tmp_path: Path, content_range: str):
    svc = _FakePyiCloudService("test@example.invalid")
    svc._photo.size = 6
    response = _FakeResponse(206, b"cdef", headers={"Content-Range": content_range})
    svc.photos.session = SimpleNamespace(get=lambda *a, **kw: response)
    backend = ICloudPhotosBackend(tmp_path / "s")
    backend._api = svc
    part = tmp_path / "image.part"
    part.write_bytes(b"ab")
    with pytest.raises(TransientNetworkError):
        await backend.download_asset("p-1", part, resume_offset=2)
    assert response.closed
    assert part.read_bytes() == b"ab"


@pytest.mark.parametrize(
    "status, span, length",
    [
        (200, "bytes 1-5/6", "6"),
        (206, "bytes 2-3/6", "3"),
        (206, "bytes 2-6/6", "5"),
    ],
)
async def test_inconsistent_response_never_truncates_prefix(tmp_path, status, span, length):
    svc = _FakePyiCloudService("test@example.invalid")
    svc._photo.size = 6
    response = _FakeResponse(status, b"abcdef", {"Content-Range": span, "Content-Length": length})
    svc.photos.session = SimpleNamespace(get=lambda *a, **kw: response)
    backend = ICloudPhotosBackend(tmp_path / "s")
    backend._api = svc
    part = tmp_path / "image.part"
    part.write_bytes(b"ab")
    with pytest.raises(TransientNetworkError):
        await backend.download_asset("p-1", part, resume_offset=2)
    assert response.closed and part.read_bytes() == b"ab"


async def test_short_ranges_resume_until_full_size(tmp_path):
    svc = _FakePyiCloudService("test@example.invalid")
    svc._photo.size = 8
    responses = [
        _FakeResponse(206, b"cd", {"Content-Range": "bytes 2-3/8", "Content-Length": "2"}),
        _FakeResponse(206, b"ef", {"Content-Range": "bytes 4-5/8"}),
        _FakeResponse(206, b"gh", {"Content-Range": "bytes 6-7/8"}),
    ]
    ranges = []

    def get(url, headers, **kw):
        ranges.append(headers["Range"])
        return responses[len(ranges) - 1]

    svc.photos.session = SimpleNamespace(get=get)
    backend = ICloudPhotosBackend(tmp_path / "s")
    backend._api = svc
    part = tmp_path / "image.part"
    part.write_bytes(b"ab")
    assert await backend.download_asset("p-1", part, resume_offset=2) == 8
    assert ranges == ["bytes=2-", "bytes=4-", "bytes=6-"]
    assert part.read_bytes() == b"abcdefgh" and all(r.closed for r in responses)


@pytest.mark.parametrize("status", [421, 429, 503])
@pytest.mark.parametrize("wrapped", [True, False])
def test_photos_retry_after_from_http_error(status, wrapped):
    response = requests.Response()
    response.status_code = status
    response.headers["Retry-After"] = "75"
    error = requests.HTTPError("private URL", response=response)
    if wrapped:
        outer = PyiCloudAPIResponseException("private body")
        outer.__cause__ = error
        error = outer
    normalized = _classify_icloud_exception(error)
    assert isinstance(normalized, ServiceUnavailableError if status == 503 else RateLimitError)
    assert normalized.http_status == status and normalized.retry_after == 75
    assert "private" not in str(normalized)


def test_photos_network_failure_and_header_date(monkeypatch):
    assert isinstance(
        _classify_icloud_exception(requests.exceptions.ChunkedEncodingError()),
        TransientNetworkError,
    )
    monkeypatch.setattr("lllarge.backends.photos_http.time.time", lambda: 60)
    assert parse_retry_after("Thu, 01 Jan 1970 00:11:00 GMT") == 600
    for invalid in ("nan", "inf", "bad date", "-5", ""):
        assert parse_retry_after(invalid) is None


def test_put_asset_individual_503():
    reply = {"response": {"status": 503, "errorMessage": "private body", "retryAfter": 17}}
    with pytest.raises(ServiceUnavailableError) as caught:
        _registration([reply])
    assert caught.value.retry_after == 17 and "private" not in str(caught.value)


@pytest.mark.parametrize(
    "payload", [None, [], [{"response": None}], [{"response": {"status": 409}}], [{}, {}]]
)
def test_never_infer_success_from_invalid_registration(payload):
    with pytest.raises(PermanentAssetError) as caught:
        _registration(payload)
    assert caught.value.upload_uncertain


@pytest.mark.parametrize(
    "url",
    [
        "https://noticloud.com/",
        "https://apple.com.example.invalid/path",
        "https://example.invalid@apple.com/",
        "https://apple.com:123/",
        "https://example.invalid\\@icloud.com/",
        "http://icloud.com/",
    ],
)
def test_untrusted_media_host(url):
    with pytest.raises(PermanentAssetError):
        trusted_url(url)


@pytest.mark.parametrize("offset", [0, 19])
def test_redirected_original_preserves_range_and_closes_intermediate_responses(offset):
    first = "https://mock.icloud.com/original"
    last = "https://cdn.icloud-content.com/file?token=synthetic"
    responses = [
        _FakeResponse(302, b"", {"Location": "/mirror"}),
        _FakeResponse(307, b"", {"Location": last}),
        _FakeResponse(206 if offset else 200, b"test"),
    ]
    seen = []

    def get(url, **opts):
        assert opts["allow_redirects"] is False and opts["stream"]
        assert opts["headers"].get("Range") == (f"bytes={offset}-" if offset else None)
        assert opts["headers"]["Accept-Encoding"] == "identity"
        seen.append(url)
        return responses[len(seen) - 1]

    result = get_original(SimpleNamespace(get=get), first, offset=offset)
    assert result is responses[2] and not result.closed
    assert responses[0].closed and responses[1].closed
    assert seen == [first, "https://mock.icloud.com/mirror", last]
    result.close()


@pytest.mark.parametrize(
    "location",
    [
        "https://external.invalid/private",
        "//external.invalid/file",
        "http://mock.icloud.com/plain",
        "/original",
        "",
        "https://[invalid",
    ],
)
def test_bad_redirect_never_starts_second_get(location):
    response = _FakeResponse(302, b"", {"Location": location})

    def get(url, **opts):
        assert not response.closed
        return response

    with pytest.raises(PermanentAssetError):
        get_original(SimpleNamespace(get=get), "https://mock.icloud.com/original")
    assert response.closed


def test_redirect_count_is_bounded():
    responses = []

    def get(url, **opts):
        response = _FakeResponse(308, b"", {"Location": f"/next/{len(responses)}"})
        responses.append(response)
        assert len(responses) <= 6
        return response

    with pytest.raises(PermanentAssetError):
        get_original(SimpleNamespace(get=get), "https://mock.icloud.com/original")
    assert len(responses) == 6 and all(r.closed for r in responses)


@pytest.mark.parametrize("cached", [False, True])
async def test_restore_without_password_lookup(tmp_path: Path, cached: bool):
    calls = []

    def factory(apple_id, **kwargs):
        assert kwargs["authenticate"] is False and kwargs["password"] is None
        service = _FakePyiCloudService(apple_id)
        service.session = SimpleNamespace(data={"session_token": "fake"} if cached else {})
        service.authenticate = lambda **opts: calls.append(opts)
        return service

    backend = ICloudPhotosBackend(tmp_path / "sessions", service_factory=factory)
    backend._save_account_hint("account@example.invalid")
    state = await backend.get_auth_state()
    assert state.authenticated is cached
    assert calls == ([{"pause_2fa": True}] if cached else [])


async def test_live_video_resource_and_stale_plan(tmp_path: Path, monkeypatch):
    service = _FakePyiCloudService("synthetic@example.invalid")
    payload = b"synthetic-movie" * 8192
    service._photo.resources = {
        "original_video": SimpleNamespace(size=len(payload), checksum="video-1")
    }
    service._photo.master_record = SimpleNamespace(
        model_dump=lambda **kwargs: {
            "fields": {
                "resOriginalRes": {"value": {"fileChecksum": "still-1"}},
                "resOriginalVidComplRes": {"value": {"fileChecksum": "video-1"}},
            }
        }
    )
    versions = []
    service._photo.download_url = lambda version: (
        versions.append(version) or "https://mock.icloud.com/original"
    )
    service.photos.session = _FakeSession(payload)
    backend = ICloudPhotosBackend(tmp_path / "session")
    backend._api = service
    [meta] = [asset async for asset in backend.iter_remote_assets()]
    assert meta.live_video_checksum == "video-1" and meta.checksum == "still-1"
    assert meta.live_video_size_bytes == len(payload)
    part = tmp_path / "live.MOV.lllarge.part"
    part.write_bytes(payload[:19])
    with pytest.raises(PermanentAssetError):
        await backend.download_asset(
            meta.remote_asset_id, part, live_video=True, expected_fingerprint="previous"
        )
    assert not versions and part.read_bytes() == payload[:19]
    chunks = []
    monkeypatch.setattr(backend.bandwidth, "wait", chunks.append)
    result = await backend.download_asset(
        meta.remote_asset_id,
        part,
        live_video=True,
        expected_fingerprint="video-1",
        resume_offset=19,
    )
    assert result == len(payload) and part.read_bytes() == payload
    assert versions == ["original_video"]
    assert max(chunks) <= 65536 and sum(chunks) == len(payload) - 19
