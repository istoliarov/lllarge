"""Read-only, account-scoped gallery. Only the backend knows upstream media URLs."""

from __future__ import annotations

import asyncio
import math
import re
import secrets
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from lllarge.backends.base import VideoVariant
from lllarge.errors import AuthExpiredError, LLLargeError, TransientNetworkError
from lllarge.i18n import tr
from lllarge.models import RemoteAsset
from lllarge.web.context import AppContext

NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
FIELDS = {
    "remote_asset_id",
    "filename",
    "created_at",
    "media_type",
    "is_live_photo",
    "size_bytes",
    "duration_seconds",
}


@dataclass(frozen=True, slots=True)
class Playback:
    account: str
    revision: str
    asset_id: str
    variant: VideoVariant


def byte_range(value: str | None, size: int) -> tuple[int, int]:
    """Resolve one inclusive range, including suffixes, without reading any bytes."""
    if value is None:
        return 0, size - 1
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value.strip(), re.I)
    if match:
        left, right = match.groups()
        if left or right:
            start = int(left) if left else max(0, size - int(right))
            end = min(size - 1, int(right)) if left and right else size - 1
            if start <= end:
                return start, end
    raise HTTPException(416, headers={**NO_STORE, "Content-Range": f"bytes */{size}"})


async def _while_connected[T](request: Request, operation: Awaitable[T]) -> T:
    """Cancel slow upstream reads if a tile or seek is abandoned before headers."""

    async def disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    read = asyncio.ensure_future(operation)
    closed = asyncio.create_task(disconnected())
    try:
        await asyncio.wait((read, closed), return_when=asyncio.FIRST_COMPLETED)
        if closed.done():
            raise HTTPException(499)
        return await read
    finally:
        closed.cancel()
        read.cancel()
        await asyncio.gather(read, closed, return_exceptions=True)


class PlaybackResponse(StreamingResponse):
    def __init__(
        self, content: AsyncIterator[bytes], *, chunks: AsyncGenerator[bytes], **kwargs: Any
    ) -> None:
        super().__init__(content, **kwargs)
        self.chunks = chunks

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Cancellation can happen in send(), before the body is even entered.
        async with aclosing(self.chunks):
            await super().__call__(scope, receive, send)


class Gallery:
    def __init__(self) -> None:
        self.generation = 0
        self.playback: dict[str, Playback] = {}
        self.previews = asyncio.Semaphore(4)

    def reset(self) -> None:
        self.generation += 1
        self.playback.clear()

    def router(self, ctx: AppContext, changing: Callable[[], bool]) -> APIRouter:
        service = ctx.backend.service_name

        async def check_session(request: Request, response: Response) -> None:
            response.headers.update(NO_STORE)
            if changing() or ctx.restarting:
                raise HTTPException(401, tr("msg.sign_in"))
            generation = self.generation
            auth = await ctx.backend.get_auth_state(include_quota=False)
            if not auth.authenticated or not auth.account_key:
                self.reset()
                raise HTTPException(401, tr("msg.sign_in"))
            request.state.account = auth.account_key
            request.state.generation = generation
            check_current(request)

        router = APIRouter(prefix="/api/gallery", dependencies=[Depends(check_session)])

        def check_current(request: Request) -> None:
            if request.state.generation != self.generation or changing() or ctx.restarting:
                raise HTTPException(401, tr("msg.sign_in"))

        async def asset_for(request: Request, revision: str, asset_id: str) -> RemoteAsset:
            check_current(request)
            asset = await asyncio.to_thread(
                ctx.store.gallery_asset, service, request.state.account, revision, asset_id
            )
            check_current(request)
            if asset is None:
                raise HTTPException(409, tr("ui.gallery_changed"))
            return asset

        @asynccontextmanager
        async def media_read(request: Request) -> AsyncIterator[None]:
            check_current(request)
            try:
                seconds = ctx.engine.service_wait()
                if seconds:
                    raise HTTPException(
                        503,
                        tr("msg.verify_later", math.ceil(seconds)),
                        headers={"Retry-After": str(math.ceil(seconds))},
                    )
                yield
                check_current(request)
            except AuthExpiredError as exc:
                ctx.events.publish("auth_expired", {})
                raise HTTPException(401, tr("msg.sign_in")) from exc
            except TransientNetworkError as exc:
                headers = {}
                if exc.http_status in (421, 429, 503) or exc.retry_after:
                    delay = ctx.engine.defer_requests(exc)
                    headers["Retry-After"] = str(max(1, math.ceil(delay)))
                raise HTTPException(503, tr("ui.gallery_unavailable"), headers=headers) from exc
            except (OSError, LLLargeError, StopAsyncIteration) as exc:
                raise HTTPException(404, tr("ui.gallery_unavailable")) from exc

        @router.get("/page")
        async def page(
            request: Request,
            revision: str = "",
            month: str = Query("", pattern=r"^(?:[0-9]{4}-(?:0[1-9]|1[0-2])|undated)?$"),
            anchor: str = "",
            after: str = "",
            before: str = "",
            limit: int = Query(96, ge=1, le=96),
        ) -> dict[str, Any]:
            if sum(map(bool, (after, before, month or anchor))) > 1 or (
                (after or before) and not revision
            ):
                raise HTTPException(422, tr("ui.invalid_input"))
            result = await asyncio.to_thread(
                ctx.store.gallery_page,
                service,
                request.state.account,
                revision=revision,
                month=month,
                keep_id=anchor,
                after=after,
                before=before,
                limit=limit,
            )
            check_current(request)
            if result is None:
                if revision:
                    raise HTTPException(409, tr("ui.gallery_changed"))
                return {"revision": "", "items": []}
            result["items"] = [item.model_dump(include=FIELDS) for item in result["items"]]
            return result

        @router.get("/months")
        async def months(request: Request, revision: str) -> list[str]:
            result = await asyncio.to_thread(
                ctx.store.gallery_months, service, request.state.account, revision
            )
            check_current(request)
            if result is None:
                raise HTTPException(409, tr("ui.gallery_changed"))
            return result

        @router.get("/preview")
        async def preview(
            request: Request, revision: str, asset_id: str, large: bool = False
        ) -> Response:
            async with self.previews, media_read(request):
                asset = await asset_for(request, revision, asset_id)
                if await request.is_disconnected():
                    raise HTTPException(499)
                data = await _while_connected(request, ctx.backend.preview(asset, large=large))
                await asset_for(request, revision, asset_id)
                if not data.startswith(b"\xff\xd8") or len(data) > (
                    4 << 20 if large else 512 << 10
                ):
                    raise HTTPException(404, tr("ui.gallery_unavailable"))
            return Response(data, media_type="image/jpeg", headers=NO_STORE)

        @router.get("/video")
        async def video(request: Request, revision: str, asset_id: str) -> list[dict[str, Any]]:
            asset = await asset_for(request, revision, asset_id)
            if asset.media_type != "video":
                raise HTTPException(404)
            async with media_read(request):
                variants = await _while_connected(request, ctx.backend.video_variants(asset))
                await asset_for(request, revision, asset_id)
            result = []
            for variant in variants:
                if variant.size <= 0 or variant.quality not in ("medium", "small", "original"):
                    continue
                # Neither the URL nor the version fingerprint crosses the transport boundary.
                key = secrets.token_urlsafe(18)
                self.playback[key] = Playback(request.state.account, revision, asset_id, variant)
                if len(self.playback) > 24:
                    del self.playback[next(iter(self.playback))]
                result.append(
                    {
                        "id": key,
                        "quality": variant.quality,
                        "size": variant.size,
                        "mime": variant.mime,
                    }
                )
            return result

        @router.get("/stream")
        async def stream(request: Request, id: str) -> StreamingResponse:
            source = self.playback.get(id)
            if not source or source.account != request.state.account:
                raise HTTPException(404)
            asset = await asset_for(request, source.revision, source.asset_id)
            variant = source.variant
            value = request.headers.get("range")
            start, end = byte_range(value, variant.size)
            headers = {**NO_STORE, "Accept-Ranges": "bytes", "Content-Length": str(end - start + 1)}
            if value is not None:
                headers["Content-Range"] = f"bytes {start}-{end}/{variant.size}"
            chunks = ctx.backend.video_chunks(asset, variant, start, end)
            # Validate upstream headers and the first block before committing a local 206.
            try:
                async with media_read(request):
                    first = await _while_connected(request, anext(chunks))
                    await asset_for(request, source.revision, source.asset_id)
                    if not first or len(first) > end - start + 1:
                        raise HTTPException(502)
            except BaseException:
                await chunks.aclose()
                raise

            async def body() -> AsyncIterator[bytes]:
                remaining = end - start + 1 - len(first)
                try:
                    async with media_read(request):
                        yield first
                        if not remaining:
                            return
                        async for block in chunks:
                            check_current(request)
                            if len(block) > remaining:
                                return
                            yield block
                            remaining -= len(block)
                            if not remaining:
                                break
                except HTTPException:
                    # The status is already sent. Never send an error page as video bytes.
                    return

            return PlaybackResponse(
                body(),
                chunks=chunks,
                status_code=206 if value is not None else 200,
                media_type=variant.mime,
                headers=headers,
            )

        return router
