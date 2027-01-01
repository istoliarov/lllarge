"""On-demand iCloud derivatives and verified, pull-based video ranges."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager
from urllib.parse import quote

import requests

from lllarge.backends.bandwidth import BandwidthLimiter
from lllarge.backends.base import VideoVariant
from lllarge.backends.photos_api import PhotosAPI
from lllarge.backends.photos_http import check_status, get_original, parse_retry_after, trusted_url
from lllarge.errors import AuthExpiredError, PermanentAssetError, TransientNetworkError
from lllarge.models import RemoteAsset

THUMB_LIMIT = 512 * 1024
PREVIEW_LIMIT = 4 * 1024 * 1024
CHUNK_BYTES = 64 * 1024
_CACHE_LIMIT = 64
_LINK_TTL = 120
_BATCH_LIMIT = 32
_COMMON = ["masterRef", "isDeleted", "isHidden"]
_JPEG = ["resJPEGLarge", "resJPEGMed", "resJPEGThumb"]
_VIDEO = {"medium": "resVidMed", "small": "resVidSmall", "original": "resOriginal"}
_PREVIEW_KEYS = [*_COMMON, *(key + "Res" for key in _JPEG)]
_VIDEO_KEYS = [
    *_COMMON,
    "resOriginalRes",
    "resVidSmallRes",
    "resVidMedRes",
    *(key + suffix for key in _VIDEO.values() for suffix in ("FileType", "Fingerprint")),
]
_EXPIRED = (401, 403, 404, 410)
_Records = tuple[dict, dict]


def _value(record: dict, field: str):
    entry = record["fields"].get(field)
    return entry.get("value") if isinstance(entry, dict) else None


def _url(resource: dict, asset: RemoteAsset) -> str:
    return trusted_url(resource["downloadURL"].replace("${f}", quote(asset.filename, safe="")))


def _resource(record: dict, key: str) -> dict | None:
    token = _value(record, key + "Res")
    if not isinstance(token, dict) or not isinstance(token.get("downloadURL"), str):
        return None
    size = token.get("size")
    if token["downloadURL"] and type(size) is int and 0 < size < 2**63:
        return token
    return None


def _still(records: _Records, large: bool) -> dict:
    # A video's resVidSmall is itself a video. Never fall back to it, or an original.
    limit = PREVIEW_LIMIT if large else THUMB_LIMIT
    for record in records:
        for key in _JPEG if large else ("resJPEGThumb", "resJPEGMed"):
            if (token := _resource(record, key)) and token["size"] <= limit:
                return token
    raise FileNotFoundError("No gallery preview")


def _variants(records: _Records, asset: RemoteAsset) -> dict[VideoVariant, str]:
    variants = {}
    for quality, key in _VIDEO.items():
        for record in records:
            token = _resource(record, key)
            if not token:
                continue
            url = _url(token, asset)
            if quality == "original" and (
                token["size"] != asset.size_bytes
                or (asset.checksum and token.get("fileChecksum") != asset.checksum)
            ):
                continue
            # Without a checksum or revision tag, bind to this exact signed URL.
            # A renewed URL then requires reopening instead of splicing two encodes.
            identity = (
                token.get("fileChecksum")
                or _value(record, key + "Fingerprint")
                or record.get("recordChangeTag")
                or url
            )
            digest = hashlib.sha256(f"{asset.remote_asset_id}:{key}:{identity}".encode())
            kind = _value(record, key + "FileType")
            mov = kind in ("com.apple.quicktime-movie", "video/quicktime") or (
                not kind and quality == "original" and asset.filename.lower().endswith(".mov")
            )
            mime = "video/quicktime" if mov else "video/mp4"
            variants[VideoVariant(quality, token["size"], mime, digest.hexdigest())] = url
            break
    return variants


def _check_headers(response: requests.Response, expected: int) -> None:
    length = response.headers.get("Content-Length")
    if length is not None and length != str(expected):
        raise TransientNetworkError("Unexpected media length")
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise TransientNetworkError("Unexpected media encoding")


def _range_end(response: requests.Response, start: int, end: int, size: int) -> int:
    # Never consume a 200 and skip bytes locally, including for a request at zero.
    match = re.fullmatch(
        r"bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})",
        response.headers.get("Content-Range", ""),
        re.IGNORECASE,
    )
    if response.status_code != 206 or not match:
        raise PermanentAssetError("Video range unavailable")
    first, last, total = map(int, match.groups())
    if first != start or total != size or not first <= last <= end:
        raise TransientNetworkError("Unexpected video range")
    _check_headers(response, last - first + 1)
    return last


def _close_late(task: asyncio.Task[requests.Response]) -> None:
    # Cancelling a coroutine cannot interrupt a blocking requests.get in a worker.
    if not task.cancelled() and task.exception() is None:
        task.result().close()


class MediaReader:
    """One instance per login. Only cache a small working set of expiring links in RAM."""

    def __init__(
        self, photos: PhotosAPI, bandwidth: BandwidthLimiter, current: Callable[[], bool]
    ) -> None:
        self._photos = photos
        self._bandwidth = bandwidth
        self._current = current
        self._links: OrderedDict[tuple, tuple[float, _Records]] = OrderedDict()
        self._pending: list[tuple[str, asyncio.Future[_Records]]] = []
        self._loader: asyncio.Task[None] | None = None

    def invalidate(self) -> None:
        self._links.clear()

    def _check_session(self) -> None:
        if not self._current():
            self._links.clear()
            raise AuthExpiredError("Gallery session ended", http_status=401)

    async def _load_previews(self) -> None:
        # Coalesce concurrent tile requests into one asset and one master lookup.
        # A cancelled waiter drops out before issuing any media GET.
        while self._pending:
            await asyncio.sleep(0.008)
            waiting, self._pending = self._pending[:_BATCH_LIMIT], self._pending[_BATCH_LIMIT:]
            names = list(dict.fromkeys(name for name, waiter in waiting if not waiter.done()))
            if not names:
                continue
            try:
                self._check_session()
                result = await asyncio.to_thread(
                    self._photos.all.media_records, names, _PREVIEW_KEYS
                )
            except Exception as exc:
                for _, waiter in waiting:
                    if not waiter.done():
                        waiter.set_exception(exc)
                continue
            for name, waiter in waiting:
                if not waiter.done():
                    if name in result:
                        waiter.set_result(result[name])
                    else:
                        waiter.set_exception(FileNotFoundError("No gallery asset"))

    async def _resolve(self, asset: RemoteAsset, *, video: bool, refresh: bool) -> _Records:
        self._check_session()
        name = asset.remote_asset_id
        key = (name, asset.checksum, asset.size_bytes, video)
        loop = asyncio.get_running_loop()
        entry = self._links.pop(key, None)
        if entry and not refresh and loop.time() < entry[0]:
            self._links[key] = entry
            return entry[1]
        if video:
            result = await asyncio.to_thread(self._photos.all.media_records, [name], _VIDEO_KEYS)
            if name not in result:
                raise FileNotFoundError("No gallery video")
            records = result[name]
        else:
            waiter = loop.create_future()
            self._pending.append((name, waiter))
            if self._loader is None or self._loader.done():
                self._loader = asyncio.create_task(self._load_previews())
            records = await waiter
        self._check_session()
        self._links[key] = (loop.time() + _LINK_TTL, records)
        if len(self._links) > _CACHE_LIMIT:
            self._links.popitem(last=False)
        return records

    @asynccontextmanager
    async def _response(
        self, url: str, start: int = 0, end: int | None = None, *, renewed: bool
    ) -> AsyncIterator[requests.Response | None]:
        self._check_session()
        task = asyncio.create_task(
            asyncio.to_thread(
                get_original,
                self._photos.session,
                url,
                offset=start,
                end=end,
                stage="gallery",
                pacer=self._photos.pacer,
            )
        )
        try:
            response = await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(_close_late)
            raise
        try:
            self._check_session()
            if not renewed and response.status_code in _EXPIRED:
                yield None
                return
            check_status(
                response.status_code, parse_retry_after(response.headers.get("Retry-After"))
            )
            yield response
        finally:
            # Schedule close even when the surrounding streaming response was cancelled.
            await asyncio.shield(asyncio.get_running_loop().run_in_executor(None, response.close))

    async def _body(self, response: requests.Response, length: int) -> AsyncIterator[bytes]:
        chunks = response.iter_content(chunk_size=CHUNK_BYTES)
        while True:
            self._check_session()
            chunk = await asyncio.to_thread(next, chunks, None)
            if chunk is None:
                if length:
                    raise TransientNetworkError("Incomplete gallery response")
                return
            if not chunk:
                continue
            length -= len(chunk)
            if length < 0:
                raise TransientNetworkError("Oversized gallery response")
            await self._bandwidth.wait_async(len(chunk))
            self._check_session()
            yield chunk

    async def preview(self, asset: RemoteAsset, large: bool) -> bytes:
        for refresh in (False, True):
            records = await self._resolve(asset, video=False, refresh=refresh)
            token = _still(records, large)
            async with self._response(_url(token, asset), renewed=refresh) as response:
                if response is None:
                    continue
                _check_headers(response, token["size"])
                if response.status_code != 200:
                    raise TransientNetworkError("Partial gallery image")
                data = bytearray()
                async with aclosing(self._body(response, token["size"])) as chunks:
                    async for chunk in chunks:
                        data.extend(chunk)
                if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
                    raise PermanentAssetError("Invalid gallery JPEG")
                return bytes(data)
        raise FileNotFoundError("No gallery preview")

    async def video_variants(self, asset: RemoteAsset) -> list[VideoVariant]:
        if asset.media_type != "video":
            return []
        records = await self._resolve(asset, video=True, refresh=False)
        return list(_variants(records, asset))

    async def video_chunks(
        self, asset: RemoteAsset, variant: VideoVariant, start: int, end: int
    ) -> AsyncIterator[bytes]:
        if asset.media_type != "video" or not 0 <= start <= end < variant.size:
            raise PermanentAssetError("Invalid gallery range", http_status=416)
        records = await self._resolve(asset, video=True, refresh=False)
        renewed = False
        while start <= end:
            url = _variants(records, asset).get(variant)
            if not url:
                raise PermanentAssetError("Video version changed")
            async with self._response(url, start, end, renewed=renewed) as response:
                if response is not None:
                    last = _range_end(response, start, end, variant.size)
                    async with aclosing(self._body(response, last - start + 1)) as chunks:
                        async for chunk in chunks:
                            yield chunk
                    start = last + 1
                    continue
            records = await self._resolve(asset, video=True, refresh=True)
            renewed = True
