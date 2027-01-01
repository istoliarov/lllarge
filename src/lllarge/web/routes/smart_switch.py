"""Authenticated Smart Switch previews, plan details and metadata verification."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from lllarge.backends.smart_switch import smart_capabilities
from lllarge.errors import AuthExpiredError, LLLargeError
from lllarge.i18n import tr
from lllarge.platform.paths import to_os_path
from lllarge.scanner.catalog import CatalogInterrupted
from lllarge.scanner.smart_plan import SmartOptions, checked_source
from lllarge.scanner.smart_switch import ScanCancelled, scan_smart_switch
from lllarge.web.catalog import CloudCatalog
from lllarge.web.context import AppContext
from lllarge.web.live_export import UnsafeTarget, export_live_photos
from lllarge.web.smart_review import review_smart


class SourceRequest(BaseModel):
    paths: list[str] = Field(min_length=1)
    smart_switch: SmartOptions | None = None


class LiveRequest(SourceRequest):
    target_dir: str = Field(min_length=1)


class PlannedLiveRequest(BaseModel):
    target_dir: str = Field(min_length=1)
    file_id: int | None = Field(default=None, ge=1)


async def _until_disconnect(request: Request, work):
    stop = threading.Event()
    pending = asyncio.create_task(asyncio.to_thread(work, stop.is_set))
    try:
        while not pending.done():
            await asyncio.wait({pending}, timeout=0.15)
            if not pending.done() and await request.is_disconnected():
                stop.set()
        return await pending
    except UnsafeTarget as exc:
        raise HTTPException(400, tr("msg.live_target")) from exc
    except ScanCancelled as exc:
        raise HTTPException(409, tr("msg.smart_changed")) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(400, tr("msg.smart_changed")) from exc
    finally:
        stop.set()
        if not pending.done():
            await asyncio.gather(pending, return_exceptions=True)


def _local_preview(ctx: AppContext, job_id: str, file_id: int):
    row = ctx.store.get_item(file_id)
    if (
        not row
        or row.job_id != job_id
        or not row.smart_json
        or row.item_kind not in ("file", "motion_still")
    ):
        raise HTTPException(404)
    path = Path(row.primary_path)
    limit = 12 * 1024 * 1024
    info = json.loads(row.smart_json)
    if info["source_size"] > limit or path.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
        raise HTTPException(415)
    try:
        checked_source(path, info)
        with to_os_path(path).open("rb") as f:
            data = f.read(limit + 1)
        if len(data) != info["source_size"]:
            raise OSError
    except OSError as exc:
        raise HTTPException(409, tr("msg.smart_changed")) from exc
    if data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    else:
        raise HTTPException(415)
    return Response(
        data,
        media_type=mime,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def build_router(ctx: AppContext, cloud: CloudCatalog) -> APIRouter:
    router = APIRouter()
    checking = asyncio.Lock()
    exporting = asyncio.Lock()
    previews = asyncio.Semaphore(2)

    async def account_key():
        auth = await ctx.backend.get_auth_state(include_quota=False)
        if not auth.authenticated or not auth.account_key:
            raise HTTPException(401, tr("msg.sign_in"))
        return auth.account_key

    async def task(job_id: str):
        job = await asyncio.to_thread(ctx.store.get_job, job_id)
        if not job:
            raise HTTPException(404, tr("msg.task_not_found"))
        cfg = json.loads(job.config_json)
        if not cfg.get("smart_switch"):
            raise HTTPException(404, tr("msg.task_not_found"))
        if job.service != ctx.backend.service_name or cfg.get("account_key") != await account_key():
            raise HTTPException(403, tr("msg.wrong_account"))
        return job, cfg

    def options(req: SourceRequest):
        opts = (req.smart_switch or SmartOptions()).model_dump(mode="json", exclude_none=True)
        opts.update(
            allowed_extensions=ctx.settings.allowed_extensions,
            ignore_system_files=ctx.settings.ignore_system_files,
        )
        return opts

    @router.post("/api/upload/sources")
    async def sources(req: SourceRequest, request: Request):
        opts = dict(options(req), include_ordinary=True)
        scan = await _until_disconnect(
            request,
            lambda stop: scan_smart_switch([Path(p) for p in req.paths], opts, should_stop=stop),
        )
        return {
            "backups": scan.backups,
            "ordinary_count": len(scan.ordinary),
            "capabilities": smart_capabilities(ctx.backend),
        }

    async def export(request: Request, target: str, **kwargs):
        if exporting.locked():
            raise HTTPException(409, tr("msg.live_busy"))
        async with exporting:
            try:
                return await _until_disconnect(
                    request, lambda stop: export_live_photos(Path(target), stop, **kwargs)
                )
            except KeyError as exc:
                raise HTTPException(404, tr("msg.task_not_found")) from exc

    @router.post("/api/upload/live-photos")
    async def local_export(req: LiveRequest, request: Request):
        return await export(
            request, req.target_dir, paths=[Path(p) for p in req.paths], options=options(req)
        )

    @router.post("/api/jobs/{job_id}/smart-switch/live-photos")
    async def planned_export(job_id: str, req: PlannedLiveRequest, request: Request):
        await task(job_id)
        return await export(
            request, req.target_dir, store=ctx.store, job_id=job_id, file_id=req.file_id
        )

    @router.get("/api/upload/albums")
    async def albums():
        await account_key()
        if not smart_capabilities(ctx.backend)["albums"]:
            raise HTTPException(409, tr("msg.smart_unavailable"))
        try:
            return {"albums": await ctx.backend.list_albums()}
        except LLLargeError as exc:
            raise HTTPException(503, tr("msg.incomplete")) from exc

    @router.get("/api/jobs/{job_id}/smart-switch")
    async def details(
        job_id: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=200),
        filter: Literal[
            "all",
            "dates",
            "origins",
            "favorites",
            "clips",
            "motion",
            "conflicts",
            "issues",
            "photos",
            "videos",
            "undated",
        ] = "all",
        search: str = Query("", max_length=500),
    ):
        _, cfg = await task(job_id)
        page = await asyncio.to_thread(ctx.store.smart_page, job_id, filter, search, offset, limit)
        return {**page, "summary": cfg["smart_switch"]}

    @router.get("/api/jobs/{job_id}/smart-switch/preview")
    async def preview(job_id: str, file_id: int):
        await task(job_id)
        async with previews:
            return await asyncio.to_thread(_local_preview, ctx, job_id, file_id)

    @router.post("/api/jobs/{job_id}/smart-switch/recheck")
    async def recheck(job_id: str, retry_actions: bool = False):
        if checking.locked() or ctx.engine.has_running_jobs() or cloud.lock.locked():
            raise HTTPException(409, tr("msg.wait_verification"))
        async with checking:
            job, cfg = await task(job_id)
            if job.status != "completed":
                raise HTTPException(409, tr("msg.finish_task"))
            if retry_actions:
                with ctx.store.transaction() as conn:
                    if not conn.execute(
                        "SELECT 1 FROM smart_plans WHERE job_id=? AND confirmed=1", (job_id,)
                    ).fetchone():
                        raise HTTPException(409, tr("msg.smart_confirm"))
            try:
                await cloud.refresh(cfg["account_key"])
                await review_smart(
                    cloud, job, cfg["account_key"], asyncio.Event(), write=retry_actions
                )
            except AuthExpiredError as exc:
                raise HTTPException(401, tr("msg.sign_in")) from exc
            except (LLLargeError, OSError, CatalogInterrupted) as exc:
                raise HTTPException(503, tr("msg.incomplete")) from exc
            _, cfg = await task(job_id)
            return {"summary": cfg["smart_switch"]}

    @router.get("/api/smart-switch/collections")
    async def collections(
        offset: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=200),
        filter: Literal["all", "origins", "favorites", "issues"] = "all",
        search: str = Query("", max_length=500),
    ):
        return await asyncio.to_thread(
            ctx.store.smart_collections, await account_key(), filter, search, offset, limit
        )

    @router.delete("/api/smart-switch/collections")
    async def clear_collections():
        key = await account_key()
        with ctx.store.transaction() as conn:
            count = conn.execute("DELETE FROM smart_collections WHERE account=?", (key,)).rowcount
        return {"cleared": count}

    return router
