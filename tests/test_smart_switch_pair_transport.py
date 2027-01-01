"""Two separate Photos registrations backed by one synthetic Motion Photo."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
import requests

from lllarge.backends.base import UploadReceipt
from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.backends.photos_catalog import _photo
from lllarge.backends.smart_switch import UploadMetadata
from lllarge.backends.upload_stream import UPLOAD_BLOCK, open_upload
from lllarge.errors import PermanentAssetError, RequestDeferred
from lllarge.scanner.live_conversion import plan_live_photo
from lllarge.scanner.smart_media import probe_media
from synthetic_motion import motion_jpeg
from test_smart_switch_cloud import _backend, _client


def _pair(tmp_path):
    data = motion_jpeg()
    path = tmp_path / "motion.jpg"
    path.write_bytes(data)
    probe = probe_media(path, len(data))
    plan = plan_live_photo(
        path,
        probe.motion,
        source_sha256=hashlib.sha256(data).hexdigest(),
        motion_time_us=probe.motion_time_us,
    )
    return path, plan


def _metadata(resource):
    return UploadMetadata(
        captured_at="2023-01-01T00:00:00.123Z",
        filename="shot" + resource.suffix,
        resource=resource,
        resource_sha256=resource.sha256(),
    )


async def test_two_registrations_with_real_generated_jpeg_mov_and_http_progress(tmp_path):
    path, pair = _pair(tmp_path)
    before = path.stat()
    files = []
    uploads = []

    class Wire(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            route = urlparse(request.url).path.rsplit("/", 1)[1]
            if route == "createUploadUrl":
                assets = json.loads(request.body)["assets"]
                (key,) = assets
                self.size = assets[key]
                body = {"uploadUrls": {key: "https://mock.icloud.com/bytes"}}
            elif route == "bytes":
                assert int(request.headers["Content-Length"]) == self.size
                assert "Transfer-Encoding" not in request.headers
                assert request.body.read(0) == b""
                assert request.body.tell() == 0
                data = b"".join(iter(lambda: request.body.read(13), b""))
                assert request.body.tell() == self.size == len(data)
                uploads.append(data)
                body = {"singleFile": {"size": len(data)}}
            else:
                assert route == "putAsset"
                (file,) = json.loads(request.body)["files"]
                assert file["lastModDate"] == 1672531200123
                assert file["singleFileUploadRequest"]["size"] == self.size
                files.append(file["fileName"])
                body = [{"cplMaster": f"m-{len(files)}", "cplAsset": f"a-{len(files)}"}]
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
        backend = _backend(tmp_path, _client(session))
        receipts = []
        for resource in (pair.still, pair.movie):
            progress = []
            result = await backend.register_upload(
                path,
                metadata=_metadata(resource),
                on_progress=lambda n, total, log=progress: log.append((n, total)),
            )
            receipts.append(result)
            assert progress[0] == (0, resource.length)
            assert progress[-1] == (resource.length, resource.length)
            assert (13, resource.length) in progress
            assert uploads[-1] == b"".join(resource.chunks())
            assert pair.identifier.encode() in uploads[-1]
    assert receipts == [UploadReceipt("m-1", "a-1"), UploadReceipt("m-2", "a-2")]
    assert files == ["shot.jpg", "shot.mov"]
    assert path.stat().st_mtime_ns == before.st_mtime_ns and path.read_bytes() == motion_jpeg()
    assert list(tmp_path.rglob("*.mov")) == []
    assert list(tmp_path.rglob("*.jpg")) == [path]
    returned = _photo(
        {"recordName": "a-2", "fields": {"masterRef": {"value": {"recordName": "m-2"}}}},
        {
            "recordName": "m-2",
            "fields": {
                "filenameEnc": {"value": files[1], "type": "STRING"},
                "resOriginalRes": {"value": {"size": pair.movie.length}},
            },
        },
    )
    assert returned.item_type == "movie" and not returned.is_live_photo


async def test_mock_pair_produces_distinct_objects(tmp_path):
    backend = MockFaultInjectionBackend()
    path, pair = _pair(tmp_path)
    for kind, resource in (("photo", pair.still), ("video", pair.movie)):
        result = await backend.upload_file(path, metadata=_metadata(resource))
        assert result.remote_checksum == resource.sha256()
        assert result.remote_size_bytes == resource.length
        asset = await backend.verify_asset(result.remote_asset_id)
        assert asset.media_type == kind and not asset.is_live_photo
        assert asset.created_at == "2023-01-01T00:00:00.123+00:00"
    assert len(backend.remote_assets) == 2
    assert backend.upload_calls == ["shot.jpg", "shot.mov"]


@pytest.mark.parametrize(
    "changes",
    [
        {"filename": None},
        {"filename": "bad.jpg"},
        {"length": 2},
        {"offset": 1},
        {"resource_sha256": "wrong"},
    ],
)
def test_reject_invalid_pair_metadata_before_any_request(tmp_path, changes):
    path, pair = _pair(tmp_path)
    with pytest.raises(PermanentAssetError):
        _client(None).upload_file(path, metadata=replace(_metadata(pair.movie), **changes))


def test_resource_stream_is_bounded_and_closed_after_interruption(tmp_path):
    path, pair = _pair(tmp_path)
    state = []

    def chunks(chunk_size):
        try:
            while True:
                state.append("read")
                yield b"x" * chunk_size
        finally:
            state.append("closed")

    resource = SimpleNamespace(suffix=".mov", length=5 * 1024**3, chunks=chunks)
    metadata = UploadMetadata(filename="test.mov", resource=resource)
    with pytest.raises(TimeoutError), open_upload(path, path.stat(), metadata) as body:
        assert state == [] and len(body) == resource.length
        assert body.read(1) == b"x"
        assert len(body.read(2**32)) == UPLOAD_BLOCK
        assert state == ["read", "read"]
        raise TimeoutError
    assert state[-1] == "closed"
    metadata = _metadata(pair.movie)
    stat = path.stat()
    path.write_bytes(b"changed")
    with pytest.raises(PermanentAssetError), open_upload(path, stat, metadata):
        pytest.fail("Should reject the changed source")


@pytest.mark.parametrize("blocks", [(b"short",), (b"too long",), (b"123456", b"x")])
def test_inconsistent_stream_never_completes_the_body(tmp_path, blocks):
    path, _ = _pair(tmp_path)
    resource = SimpleNamespace(suffix=".heic", length=6, chunks=lambda _: iter(blocks))
    metadata = UploadMetadata(filename="still.HEIC", resource=resource)
    with open_upload(path, path.stat(), metadata) as body, pytest.raises(PermanentAssetError):
        body.read()


async def test_checksum_mismatch_and_stale_recipe_do_not_register(tmp_path):
    path, pair = _pair(tmp_path)
    backend = MockFaultInjectionBackend()
    meta = _metadata(pair.movie)
    with pytest.raises(PermanentAssetError):
        await backend.upload_file(path, metadata=replace(meta, resource_sha256="0" * 64))
    path.write_bytes(b"new source")
    with pytest.raises(PermanentAssetError):
        await backend.upload_file(path, metadata=meta)
    assert not backend.remote_assets


def test_deferred_registrations_only_reuse_the_exact_resource(tmp_path, monkeypatch):
    path, pair = _pair(tmp_path)
    api = _client(None)
    bodies = []
    names = []

    def post(url, *, stage, **kwargs):
        if stage == "reserve":
            key = next(iter(kwargs["json"]["assets"]))
            return {"uploadUrls": {key: "https://mock.icloud.com/bytes"}}
        if stage == "upload":
            bodies.append(kwargs["data"].read())
            return {"singleFile": {"size": len(bodies[-1])}}
        names.append(kwargs["json"]["files"][0]["fileName"])
        if len(names) == 1:
            raise RequestDeferred("Cooling down")
        return UploadReceipt("m", "a")

    monkeypatch.setattr(api, "_post", post)
    with pytest.raises(RequestDeferred):
        api.upload_file(path, metadata=_metadata(pair.movie))
    assert not api.upload_file(path, metadata=_metadata(pair.still)).reused_upload
    assert api.upload_file(path, metadata=_metadata(pair.movie)).reused_upload
    assert names == ["shot.mov", "shot.jpg", "shot.mov"]
    assert len(bodies) == 2
