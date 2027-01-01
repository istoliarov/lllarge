"""Offline gallery and streaming integration tests using a disposable catalog."""

import asyncio
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from lllarge.backends.base import VideoVariant
from lllarge.backends.mock import FaultRule, MockFaultInjectionBackend
from lllarge.web.app import create_app

GALLERY = "/api/gallery"
TOKEN = "synthetic-session"
MEDIUM = b"0123456789abcdef"
POSTER = b"\xff\xd8poster\xff\xd9"


@pytest.fixture
def gallery(app_paths):
    backend = MockFaultInjectionBackend(require_2fa_on_login=False)
    backend.seed_remote_asset(
        asset_id="live",
        filename="photo.heic",
        payload=b"photo-original",
        live_video=b"motion-original",
        album="private-album",
        created_at="2026-07-18",
    )
    backend.seed_remote_asset(
        asset_id="clip",
        filename="movie.mov",
        payload=b"video-original",
        media_type="video",
        duration_seconds=766,
        created_at="2026-06-02",
    )
    backend.previews.update({"live": b"\xff\xd8thumb\xff\xd9", "clip": POSTER})
    backend.large_previews["live"] = b"\xff\xd8preview\xff\xd9"
    backend.videos["clip"] = {"medium": MEDIUM, "small": b"small"}
    app = create_app(paths=app_paths, backend=backend, session_token=TOKEN)
    ctx = app.state.ctx
    ctx.settings.warm_cloud_catalog = False
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.headers["X-LLLarge-Token"] = TOKEN
        assert client.post("/api/remote/sync-index").json()["indexed"] == 2
        yield client, backend, {"asset_id": "clip", "revision": ctx.store.catalog_revision("mock")}


def _stream(client, clip, quality="medium"):
    versions = client.get(f"{GALLERY}/video", params=clip)
    versions.raise_for_status()
    key = next(v["id"] for v in versions.json() if v["quality"] == quality)
    return f"{GALLERY}/stream?id={key}"


def _private_response(response):
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_gallery_requires_session_header_even_with_a_valid_stream_id(gallery, monkeypatch):
    client, backend, clip = gallery
    stream = _stream(client, clip)
    del client.headers["X-LLLarge-Token"]
    blocked = Mock(side_effect=AssertionError("Missing token must fail before cloud access"))
    monkeypatch.setattr(backend, "get_auth_state", blocked)
    for route in ("page", "months", "video", "preview"):
        url = f"{GALLERY}/{route}"
        assert client.get(url, params=clip).status_code == 401
        assert client.get(url, params={**clip, "token": TOKEN}).status_code == 401
    assert client.get(stream).status_code == 401
    assert client.get(stream + "&token=" + TOKEN).status_code == 401
    assert client.get(stream, headers={"X-LLLarge-Token": "wrong"}).status_code == 401
    blocked.assert_not_called()


def test_player_worker_has_no_embedded_session(gallery):
    client, _, _ = gallery
    del client.headers["X-LLLarge-Token"]
    worker = client.get("/gallery-worker.js")
    assert worker.status_code == 200 and TOKEN not in worker.text
    assert worker.headers["content-type"].startswith("text/javascript")
    assert worker.headers["cache-control"] == "no-store"
    assert "default-src 'self'" in worker.headers["content-security-policy"]


def test_gallery_page_and_previews_use_derivatives_only(gallery, monkeypatch):
    client, backend, clip = gallery
    revision = {"revision": clip["revision"]}
    blocked = Mock(side_effect=AssertionError("Opening a gallery must not read video bytes"))
    monkeypatch.setattr(backend, "video_variants", blocked)
    monkeypatch.setattr(backend, "video_chunks", blocked)
    page = client.get(f"{GALLERY}/page", params={"limit": 1})
    _private_response(page)
    data = page.json()
    assert data["revision"] == clip["revision"]
    assert data["has_after"] and not data["has_before"]
    assert len(data["items"]) == 1 and data["items"][0]["is_live_photo"]
    assert not {"album", "checksum", "live_video_checksum"} & data["items"][0].keys()
    assert "private-album" not in page.text
    second = client.get(f"{GALLERY}/page", params={**revision, "after": "live"}).json()
    assert second["items"][0]["duration_seconds"] == 766
    assert not second["has_after"] and second["has_before"]
    assert client.get(f"{GALLERY}/months", params=revision).json() == ["2026-07", "2026-06"]
    for params in (
        {"after": "live"},
        {"limit": 97},
        {"month": "2026-13"},
        {**revision, "after": "live", "before": "clip"},
    ):
        assert client.get(f"{GALLERY}/page", params=params).status_code == 422

    url = f"{GALLERY}/preview"
    photo = {**revision, "asset_id": "live"}
    assert client.get(url, params=photo).content == backend.previews["live"]
    assert (
        client.get(url, params={**photo, "large": True}).content == backend.large_previews["live"]
    )
    poster = client.get(url, params=clip)
    assert poster.headers["content-type"] == "image/jpeg" and poster.content == POSTER
    _private_response(poster)
    assert client.get(f"{GALLERY}/video", params=photo).status_code == 404
    assert client.get(url, params={**revision, "asset_id": "not-in-catalog"}).status_code == 409
    for bad in (b"not-a-jpeg", b"\xff\xd8" + bytes(512 << 10)):
        backend.previews["clip"] = bad
        assert client.get(url, params=clip).status_code == 404
    del backend.previews["clip"]
    assert client.get(url, params=clip).status_code == 404
    blocked.assert_not_called()
    assert not backend.download_calls and not backend.hash_calls
    assert not client.app.state.ctx.store.list_jobs()


def test_video_variants_do_not_leak_resource_identity(gallery):
    client, backend, clip = gallery
    backend.videos["clip"].update({"small": b"", "unknown": b"other"})
    response = client.get(f"{GALLERY}/video", params=clip)
    _private_response(response)
    variants = response.json()
    assert {v["quality"] for v in variants} == {"medium", "original"}
    assert all(set(v) == {"id", "quality", "size", "mime"} for v in variants)
    assert backend.remote_assets["clip"].checksum not in response.text
    assert client.get(f"{GALLERY}/stream?id=unknown").status_code == 404
    for version in variants:
        payload = MEDIUM if version["quality"] == "medium" else b"video-original"
        assert version["size"] == len(payload)
        result = client.get(f"{GALLERY}/stream", params={"id": version["id"]})
        assert result.status_code == 200 and result.content == payload
        assert "content-range" not in result.headers
        _private_response(result)
    assert not backend.download_calls and not backend.hash_calls


def test_stream_range_headers_and_invalid_requests(gallery, monkeypatch):
    client, backend, clip = gallery
    stream = _stream(client, clip)
    for value, start, end in (
        ("1-3", 1, 3),
        ("15-", 15, 15),
        ("-4", 12, 15),
        ("-99", 0, 15),
        ("9-999", 9, 15),
    ):
        result = client.get(stream, headers={"Range": "bytes=" + value})
        assert result.status_code == 206 and result.content == MEDIUM[start : end + 1]
        _private_response(result)
        assert result.headers["content-type"] == "video/mp4"
        assert result.headers["accept-ranges"] == "bytes"
        assert result.headers["content-length"] == str(end - start + 1)
        assert result.headers["content-range"] == f"bytes {start}-{end}/16"
    blocked = Mock(side_effect=AssertionError("Bad Range must fail locally"))
    monkeypatch.setattr(backend, "video_chunks", blocked)
    for value in ("bytes=16-", "bytes=5-2", "bytes=-", "bytes=-0", "bytes=0-1,3-4", "bits=0-"):
        result = client.get(stream, headers={"Range": value})
        assert result.status_code == 416
        assert result.headers["content-range"] == "bytes */16"
    blocked.assert_not_called()


def test_seek_into_large_video_reads_only_requested_blocks(gallery, monkeypatch):
    client, backend, clip = gallery
    size = 50 * 1024**3
    expected = VideoVariant("original", size, "video/mp4", "synthetic-version")
    reads = []

    async def variants(asset):
        return [expected]

    async def chunks(asset, variant, start, end):
        assert variant == expected and end - start + 1 == 1024
        reads.append(start)
        yield b"a" * 512
        yield b"b" * 512

    monkeypatch.setattr(backend, "video_variants", variants)
    monkeypatch.setattr(backend, "video_chunks", chunks)
    stream = _stream(client, clip, "original")
    offsets = [size * 9 // 10, 0]
    for offset in offsets:
        result = client.get(stream, headers={"Range": f"bytes={offset}-{offset + 1023}"})
        assert result.status_code == 206
        assert result.headers["content-range"] == f"bytes {offset}-{offset + 1023}/{size}"
        assert result.content == b"a" * 512 + b"b" * 512
    assert reads == offsets and not backend.download_calls


def test_rejected_first_block_does_not_commit_206(gallery, monkeypatch):
    client, backend, clip = gallery
    stream = _stream(client, clip)
    headers = {"Range": "bytes=4-7"}
    backend.videos["clip"]["medium"] = b"x" * len(MEDIUM)
    assert client.get(stream, headers=headers).status_code == 404
    closed = []

    async def chunks(asset, variant, start, end):
        try:
            yield MEDIUM  # Simulate an ignored Range.
        finally:
            closed.append(True)

    monkeypatch.setattr(backend, "video_chunks", chunks)
    result = client.get(stream, headers=headers)
    assert result.status_code == 502 and "content-range" not in result.headers
    assert closed and MEDIUM not in result.content


@pytest.mark.parametrize("status", [421, 429, 503])
def test_media_throttling_blocks_reads_but_not_local_pages(gallery, status):
    client, backend, clip = gallery
    stream = _stream(client, clip)
    rule = FaultRule("rate_limit", http_status=status, retry_after=90, message="private-error")
    backend.add_fault("clip", rule)
    first = client.get(stream, headers={"Range": "bytes=0-1"})
    assert first.status_code == 503 and "private-error" not in first.text
    assert int(first.headers["retry-after"]) >= 90
    assert client.app.state.ctx.engine.service_wait() > 0
    for route in ("preview", "video"):
        paused = client.get(f"{GALLERY}/{route}", params=clip)
        assert paused.status_code == 503 and int(paused.headers["retry-after"]) > 0
    assert client.get(f"{GALLERY}/page").status_code == 200


def test_replaced_catalog_rejects_old_media_and_pages(gallery):
    client, backend, clip = gallery
    stream = _stream(client, clip)
    backend.remote_assets["clip"].filename = "another.mov"
    client.post("/api/remote/sync-index").raise_for_status()
    assert client.get(stream).status_code == 409
    for route in ("page", "months", "preview", "video"):
        assert client.get(f"{GALLERY}/{route}", params=clip).status_code == 409


@pytest.mark.parametrize("invalidate,status", [("session", 401), ("catalog", 409)])
def test_invalidation_during_read_discards_thumbnail(gallery, monkeypatch, invalidate, status):
    client, backend, clip = gallery

    async def invalidated(asset, *, large):
        ctx = client.app.state.ctx
        if invalidate == "session":
            ctx.events.publish("auth_expired", {})
        else:
            ctx.store.clear_remote_index("mock")
        return POSTER

    monkeypatch.setattr(backend, "preview", invalidated)
    result = client.get(f"{GALLERY}/preview", params=clip)
    assert result.status_code == status and POSTER not in result.content


def test_expiry_and_account_change_revoke_playback(gallery):
    client, backend, clip = gallery
    stream = _stream(client, clip)
    backend.add_fault("clip", FaultRule("auth_expired"))
    assert client.get(f"{GALLERY}/preview", params=clip).status_code == 401
    assert client.get(f"{GALLERY}/page").status_code == 401
    client.post("/api/auth/2fa", json={"code": "123456"}).raise_for_status()
    assert client.get(stream).status_code == 404
    stream = _stream(client, clip)
    client.post("/api/auth/logout").raise_for_status()
    assert client.get(stream).status_code == 401
    client.post(
        "/api/auth/login", json={"apple_id": "second@example.invalid", "password": "synthetic"}
    ).raise_for_status()
    assert client.get(stream).status_code == 404
    assert client.get(f"{GALLERY}/page").json()["items"] == []
    assert client.get(f"{GALLERY}/video", params=clip).status_code == 409


@pytest.mark.parametrize("during", ["opening", "headers", "sending", "reading"])
async def test_player_disconnect_closes_upstream(gallery, monkeypatch, during):
    client, backend, clip = gallery
    stream = _stream(client, clip)
    path, query = stream.split("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "path": path,
        "query_string": query.encode(),
        "method": "GET",
        "headers": [(b"host", b"127.0.0.1"), (b"x-lllarge-token", TOKEN.encode())],
    }
    disconnect = asyncio.Event()
    closed = asyncio.Event()

    async def chunks(asset, variant, start, end):
        try:
            if during == "opening":
                disconnect.set()
                await asyncio.Event().wait()
            yield MEDIUM[:4]
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if during == "opening":
            if message["type"] == "http.response.start":
                assert message["status"] == 499
            return
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            if during != "headers":
                return
        else:
            assert message["body"] == MEDIUM[:4]
        disconnect.set()
        if during != "reading":
            await asyncio.Event().wait()

    monkeypatch.setattr(backend, "video_chunks", chunks)
    await asyncio.wait_for(client.app(scope, receive, send), timeout=3)
    assert disconnect.is_set() and closed.is_set()
