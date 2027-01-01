"""Synthetic Smart Switch registrations, clipped bodies and library operations."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
import requests

from lllarge.backends.base import AlbumBackend, FavoriteBackend, UploadReceipt
from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.mock import FaultRule, MockFaultInjectionBackend
from lllarge.backends.photos_api import PhotosAPI
from lllarge.backends.smart_switch import UploadMetadata, smart_capabilities
from lllarge.backends.upload_stream import UPLOAD_BLOCK
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    RequestDeferred,
    TransientNetworkError,
)

_TIME = "2023-01-01T00:00:00.123Z"
_STAMP = 1672531200123
_CLIP = b"video" * 60_001
_SOURCE = b"head" + _CLIP + b"trailer"
_META = UploadMetadata(_TIME, 330, 4, len(_CLIP), "clip.mp4")


def _backend(tmp_path, photos):
    backend = ICloudPhotosBackend(tmp_path / "synthetic")
    backend._api = SimpleNamespace(photos=photos, requires_2fa=False, is_trusted_session=True)
    return backend


def _client(session):
    endpoint = {"url": "https://mock.icloud.com"}
    return PhotosAPI(
        session=session,
        params={},
        webservices={"photosupload": endpoint, "ckdatabasews": endpoint},
    )


def test_capabilities_only_advertise_verified_transport_operations(tmp_path):
    cloud = _backend(tmp_path, object())
    mock = MockFaultInjectionBackend()
    assert smart_capabilities(cloud) == {
        "dates": True,
        "clips": True,
        "favorites": True,
        "albums": True,
        "live_photo": False,
        "live_pair": True,
    }
    assert smart_capabilities(mock)["albums"]
    assert smart_capabilities(mock)["live_pair"] and not smart_capabilities(mock)["live_photo"]
    assert not any(smart_capabilities(object()).values())
    assert isinstance(mock, AlbumBackend) and isinstance(cloud, AlbumBackend)
    assert isinstance(mock, FavoriteBackend) and isinstance(cloud, FavoriteBackend)


async def test_real_requests_body_only_sends_the_selected_range(tmp_path):
    path = tmp_path / "source.jpg"
    path.write_bytes(_SOURCE)
    stat = path.stat()
    progress = []
    routes = []

    class Wire(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            route = urlparse(request.url).path.rsplit("/", 1)[1]
            routes.append(route)
            if route == "createUploadUrl":
                assets = json.loads(request.body)["assets"]
                assert list(assets.values()) == [len(_CLIP)]
                body = {"uploadUrls": {next(iter(assets)): "https://mock.icloud.com/bytes"}}
            elif route == "bytes":
                assert int(request.headers["Content-Length"]) == len(_CLIP)
                assert "Transfer-Encoding" not in request.headers
                chunks = list(iter(lambda: request.body.read(1024 * 1024), b""))
                assert max(map(len, chunks)) <= UPLOAD_BLOCK
                assert b"".join(chunks) == _CLIP
                assert request.body.tell() == len(_CLIP)
                assert not request.body.read()
                body = {"singleFile": {"size": len(_CLIP)}}
            elif route == "putAsset":
                payload = json.loads(request.body)
                assert payload["files"] == [
                    {
                        "fileName": "clip.mp4",
                        "lastModDate": _STAMP,
                        "timeZoneOffset": -330,
                        "singleFileUploadRequest": {"size": len(_CLIP)},
                    }
                ]
                assert payload["localTimeZoneId"] == "UTC+05:30"
                body = [{"cplMaster": "m", "cplAsset": "a"}]
            else:
                assert route == "lookup"
                body = {
                    "records": [
                        {
                            "recordName": "m",
                            "recordType": "CPLMaster",
                            "fields": {
                                "resOriginalRes": {"type": "ASSETID", "value": {"size": len(_CLIP)}}
                            },
                        },
                        {
                            "recordName": "a",
                            "recordType": "CPLAsset",
                            "fields": {
                                "masterRef": {"type": "REFERENCE", "value": {"recordName": "m"}},
                                "isDeleted": {"type": "INT64", "value": 0},
                            },
                        },
                    ]
                }
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(body).encode()
            return response

        def close(self):
            pass

    with requests.Session() as session:
        session.trust_env = False
        session.adapters.clear()
        session.mount("https://", Wire())
        result = await _backend(tmp_path, _client(session)).upload_file(
            path, metadata=_META, on_progress=lambda n, total: progress.append((n, total))
        )
    assert result.remote_asset_id == "a" and result.remote_size_bytes == len(_CLIP)
    assert routes == ["createUploadUrl", "bytes", "putAsset", "lookup"]
    assert progress[0] == (0, len(_CLIP)) and progress[-1] == (len(_CLIP), len(_CLIP))
    assert all(0 <= n <= total == len(_CLIP) for n, total in progress)
    assert path.stat().st_mtime_ns == stat.st_mtime_ns and path.read_bytes() == _SOURCE


def test_deferred_receipt_bound_to_time_and_exact_clip(tmp_path, monkeypatch):
    path = tmp_path / "still.jpg"
    path.write_bytes(b"headabc123end")
    api = _client(None)
    clips = []
    registered = []

    def post(url, *, stage, **kwargs):
        if stage == "reserve":
            key = next(iter(kwargs["json"]["assets"]))
            return {"uploadUrls": {key: "https://mock.icloud.com/bytes"}}
        if stage == "upload":
            clips.append(kwargs["data"].read())
            return {"singleFile": {"size": 3}}
        fields = kwargs["json"]["files"][0]
        registered.append(fields["lastModDate"])
        if len(registered) == 1:
            raise RequestDeferred("Local cooldown")
        return UploadReceipt("m", "a")

    monkeypatch.setattr(api, "_post", post)
    clip = replace(_META, length=3)
    with pytest.raises(RequestDeferred):
        api.upload_file(path, metadata=clip)
    api.upload_file(path, metadata=replace(clip, offset=7))
    api.upload_file(path, metadata=replace(clip, captured_at="2023-01-01T00:00:00.124Z"))
    assert api.upload_file(path, metadata=clip).reused_upload
    assert clips == [b"abc", b"123", b"abc"]
    assert registered == [_STAMP, _STAMP, _STAMP + 1, _STAMP]


@pytest.mark.parametrize(
    "metadata",
    [
        UploadMetadata("2024-01-01T12:00:00"),
        UploadMetadata("2024-02-31T12:00:00Z"),
        UploadMetadata(_TIME, 900),
        UploadMetadata(offset=2),
        UploadMetadata(offset=-1, length=1),
        UploadMetadata(offset=2, length=0),
        UploadMetadata(offset=1, length=10),
        UploadMetadata(offset=True, length=3),
        UploadMetadata(offset=1, length=2, filename="clip.jpg"),
        UploadMetadata(filename="../unsafe.jpg"),
    ],
)
async def test_malformed_metadata_never_reserves_or_sends(tmp_path, metadata):
    path = tmp_path / "source.jpg"
    path.write_bytes(b"0123456789")
    with pytest.raises(PermanentAssetError):
        _client(None).upload_file(path, metadata=metadata)
    mock = MockFaultInjectionBackend()
    with pytest.raises(PermanentAssetError):
        await mock.upload_file(path, metadata=metadata)
    assert not mock.upload_calls


async def test_mock_range_and_utc_date(tmp_path):
    path = tmp_path / "still.jpg"
    path.write_bytes(_SOURCE)
    mock = MockFaultInjectionBackend()
    result = await mock.register_upload(path, metadata=_META)
    asset = await mock.verify_asset(result.remote_asset_id)
    assert mock.remote_payloads[asset.remote_asset_id] == _CLIP
    assert asset.checksum == hashlib.sha256(_CLIP).hexdigest()
    assert asset.filename == "clip.mp4" and asset.media_type == "video"
    assert asset.created_at == "2023-01-01T00:00:00.123+00:00"
    assert mock.max_chunk_seen <= UPLOAD_BLOCK
    local = UploadMetadata("2022-12-31T19:00:00.123", -300)
    result = await mock.upload_file(path, metadata=local)
    assert (await mock.verify_asset(result.remote_asset_id)).created_at == asset.created_at
    assert mock.remote_payloads[result.remote_asset_id] == _SOURCE


async def test_mock_library_retries_after_lost_replies_are_additive():
    mock = MockFaultInjectionBackend()
    mock.seed_remote_asset(asset_id="a", filename="still.jpg", payload=b"data")
    for operation in ("create_album", "add_to_album", "mark_favorite"):
        mock.add_fault(f"after_{operation}", FaultRule("transient"))
    with pytest.raises(TransientNetworkError):
        await mock.create_album("Camera", "one")
    assert await mock.find_created_album("missing") is None
    album = await mock.create_album("Camera", "one")
    assert await mock.find_created_album("one") == album
    assert await mock.list_albums() == {album: "Camera"}
    with pytest.raises(PermanentAssetError):
        await mock.create_album("Renamed", "one")
    with pytest.raises(TransientNetworkError):
        await mock.add_to_album(album, "a")
    await mock.add_to_album(album, "a")
    assert await mock.album_contains(album, "a")
    with pytest.raises(TransientNetworkError):
        await mock.mark_favorite("a")
    await mock.mark_favorite("a")
    assert await mock.is_favorite("a")
    assert mock.library_writes == ["create_album", "add_to_album", "mark_favorite"]
    second = await mock.create_album("Camera", "two")
    assert second != album and not await mock.album_contains(second, "a")
    await mock.add_to_album(second, "a")
    assert await mock.album_contains(second, "a") and await mock.album_contains(album, "a")
    with pytest.raises(PermanentAssetError):
        await mock.add_to_album(album, "missing")
    await mock.logout()
    with pytest.raises(AuthExpiredError):
        await mock.list_albums()


class _Photos:
    """A single eligible asset and a server that can lose a reply after committing."""

    def __init__(self, failure=None):
        self.failure = failure
        self.steps = []
        self.record = {
            "recordName": "a",
            "recordType": "CPLAsset",
            "recordChangeTag": "v1",
            "fields": {
                key: {"type": "INT64", "value": 0}
                for key in ("isHidden", "isDeleted", "isFavorite")
            },
        }

    def cloudkit(self, path, payload):
        self.steps.append(path)
        assert payload["zoneID"]["zoneName"] == "PrimarySync"
        if path == "/records/lookup":
            assert payload["records"] == [{"recordName": "a"}]
            return {"records": [self.record]}
        assert path == "/records/modify"
        assert payload["atomic"] is True
        assert payload["operations"] == [
            {
                "operationType": "update",
                "record": {
                    "recordName": "a",
                    "recordType": "CPLAsset",
                    "recordChangeTag": "v1",
                    "fields": {"isFavorite": {"value": 1}},
                },
            }
        ]
        if self.failure == "conflict":
            return {"records": [{"serverErrorCode": "CONFLICT"}]}
        if self.failure == "throttle":
            return {"records": [{"serverErrorCode": "THROTTLED", "retryAfter": "4"}]}
        if self.failure != "ignored":
            self.record["fields"]["isFavorite"]["value"] = 1
        if self.failure == "lost":
            raise requests.Timeout("after write")
        return {"records": [self.record]}


@pytest.mark.parametrize("lose_reply", [False, True])
async def test_favorite_first_reads_version_then_rereads_without_replay(tmp_path, lose_reply):
    photos = _Photos("lost" if lose_reply else None)
    backend = _backend(tmp_path, photos)
    if lose_reply:
        with pytest.raises(TransientNetworkError):
            await backend.mark_favorite("a")
    await backend.mark_favorite("a")
    assert photos.steps == ["/records/lookup", "/records/modify", "/records/lookup"]
    assert await backend.is_favorite("a")
    await backend.mark_favorite("a")
    assert photos.steps.count("/records/modify") == 1


async def test_favorite_wire_account_and_field_scope(tmp_path):
    photos = _Photos()

    class Wire(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            prefix = "/database/1/com.apple.photos.cloud/production/private"
            path = urlparse(request.url).path
            assert path.startswith(prefix)
            path = path.removeprefix(prefix)
            mime = "application/json" if path == "/records/modify" else "text/plain"
            assert request.method == "POST" and request.headers["Content-Type"] == mime
            body = photos.cloudkit(path, json.loads(request.body))
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(body).encode()
            return response

        def close(self):
            pass

    with requests.Session() as session:
        session.trust_env = False
        session.adapters.clear()
        session.mount("https://", Wire())
        await _backend(tmp_path, _client(session)).mark_favorite("a")
    assert photos.steps == ["/records/lookup", "/records/modify", "/records/lookup"]


@pytest.mark.parametrize(
    "change",
    [
        {"recordType": "CPLMaster"},
        {"recordName": "another"},
        {"zoneID": {"zoneName": "other"}},
        {"recordChangeTag": ""},
        {"deleted": True},
        {"isFavorite": None},
        {"isFavorite": 2},
        {"isFavorite": False},
        {"isFavorite": "0"},
        {"isHidden": 1},
        {"isDeleted": 1},
        {"isHidden": None},
    ],
)
async def test_favorite_does_not_write_unknown_or_ineligible_records(tmp_path, change):
    photos = _Photos()
    for key, value in change.items():
        if key in photos.record["fields"]:
            if value is None:
                del photos.record["fields"][key]
            else:
                photos.record["fields"][key]["value"] = value
        else:
            photos.record[key] = value
    with pytest.raises(PermanentAssetError):
        await _backend(tmp_path, photos).mark_favorite("a")
    assert photos.steps == ["/records/lookup"]


@pytest.mark.parametrize("failure", ["conflict", "ignored", "throttle"])
async def test_favorite_conflict_and_unconfirmed_writes(tmp_path, failure):
    photos = _Photos(failure)
    backend = _backend(tmp_path, photos)
    if failure == "throttle":
        with pytest.raises(RateLimitError) as error:
            await backend.mark_favorite("a")
        assert error.value.retry_after == 4
    else:
        with pytest.raises(PermanentAssetError):
            await backend.mark_favorite("a")
    assert photos.steps.count("/records/modify") == 1
    assert not await backend.is_favorite("a")


async def test_favorite_session_replaced_mid_read(tmp_path):
    photos = _Photos()
    backend = _backend(tmp_path, photos)
    real_request = photos.cloudkit

    def switch_session(path, payload):
        backend._api = None
        return real_request(path, payload)

    photos.cloudkit = switch_session
    with pytest.raises(AuthExpiredError):
        await backend.mark_favorite("a")
    assert photos.steps == ["/records/lookup"]


async def test_private_album_pages_are_read_only(tmp_path):
    def album(key, name, kind=0):
        return {
            "recordName": key,
            "fields": {
                "albumNameEnc": {"value": base64.b64encode(name.encode()).decode()},
                "albumType": {"value": kind},
            },
        }

    def read(path, payload):
        assert path == "/records/query"
        query = payload["query"]
        filters = {
            row["fieldName"]: row["fieldValue"]["value"] for row in query.get("filterBy", [])
        }
        assert query["recordType"] == "CPLAlbumByPositionLive"
        if filters.get("parentId") == "folder":
            return {"records": [album("nested", "Лето"), album("folder", "cycle", 3)]}
        if payload.get("continuationMarker") == "next":
            return {"records": [album("first", "Лето"), album("second", "Лето")]}
        return {"records": [album("folder", "Год", 3)], "continuationMarker": "next"}

    backend = _backend(tmp_path, SimpleNamespace(cloudkit=read))
    assert await backend.list_albums() == {"first": "Лето", "second": "Лето", "nested": "Год/Лето"}
