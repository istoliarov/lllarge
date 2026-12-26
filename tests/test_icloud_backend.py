"""Unit tests for ICloudPhotosBackend using fake pyicloud objects and streaming HTTP mocks."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudConnectionException,
    PyiCloudServiceNotActivatedException,
)
from pyicloud.services.photos.exceptions import PhotosApiError, PhotosAuthError, PhotosRateLimited

from lllarge.backends.icloud_photos import ICloudPhotosBackend, _classify_icloud_exception
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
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
    ):
        self.last_headers = dict(headers or {})
        if "Range" in self.last_headers:
            offset = int(self.last_headers["Range"].split("=")[1].rstrip("-"))
            size = len(self.payload)
            return _FakeResponse(206, self.payload[offset:], {
                "Content-Range": f"bytes {offset}-{size - 1}/{size}"
            })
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
        _classify_icloud_exception(PyiCloud2FARequiredException("https://auth", None)),  # type: ignore[arg-type]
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
    svc.photos.session = SimpleNamespace(
        get=lambda *a, **kw: response
    )
    backend = ICloudPhotosBackend(tmp_path / "s", service_factory=lambda *a, **kw: svc)
    backend._api = svc
    backend._asset_cache["p-1"] = svc._photo

    with pytest.raises(expected_exc):
        await backend.download_asset("p-1", tmp_path / "x.part")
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


def test_typed_photos_errors_and_session_retry_after():
    assert isinstance(_classify_icloud_exception(PhotosAuthError("PCS")), AuthExpiredError)
    assert isinstance(_classify_icloud_exception(PhotosApiError("down", status=503)),
                      TransientNetworkError)
    assert isinstance(_classify_icloud_exception(requests.exceptions.ChunkedEncodingError()),
                      TransientNetworkError)
    response = requests.Response()
    response.headers["Retry-After"] = "600"
    response._content = b""
    for exc in (
        PyiCloudAPIResponseException("private", "421", response),
        PhotosRateLimited("private", retry_after=600),
    ):
        normalized = _classify_icloud_exception(exc)
        assert isinstance(normalized, RateLimitError)
        assert normalized.retry_after == 600
        assert "private" not in str(normalized)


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
    service._photo.master_record = SimpleNamespace(model_dump=lambda **kwargs: {
        "fields": {
            "resOriginalRes": {"value": {"fileChecksum": "still-1"}},
            "resOriginalVidComplRes": {"value": {"fileChecksum": "video-1"}},
        }
    })
    versions = []
    service._photo.download_url = lambda version: versions.append(version) or "mock://original"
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
        meta.remote_asset_id, part, live_video=True,
        expected_fingerprint="video-1", resume_offset=19,
    )
    assert result == len(payload) and part.read_bytes() == payload
    assert versions == ["original_video"]
    assert max(chunks) <= 65536 and sum(chunks) == len(payload) - 19
