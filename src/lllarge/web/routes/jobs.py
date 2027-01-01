"""Task state, queue operations and streaming reports."""

from __future__ import annotations

import asyncio
import secrets
from collections import Counter
from itertools import chain
from time import monotonic
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, StrictBool
from starlette.background import BackgroundTask

from lllarge.i18n import localized_error, tr
from lllarge.models import JobRecord, PaginatedItems
from lllarge.web.catalog import CloudCatalog
from lllarge.web.context import AppContext


class RemovalRequest(BaseModel):
    word: str


class RemovalConfirmation(BaseModel):
    challenge: str


class RetryFailedRequest(BaseModel):
    item_ids: list[int] | None = None
    confirm_resend: StrictBool = False


def build_router(ctx: AppContext, cloud: CloudCatalog, job_actions: Counter[str]) -> APIRouter:
    router = APIRouter()

    @router.get("/api/jobs")
    async def list_jobs() -> dict[str, Any]:
        jobs = await asyncio.to_thread(ctx.store.list_jobs)
        return {
            "jobs": [
                {
                    **j.model_dump(),
                    "runtime": ctx.engine.get_runtime_stats(j.id),
                }
                for j in jobs
            ]
        }

    @router.get("/api/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, Any]:
        job = ctx.store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=tr("msg.task_not_found"))
        return {**job.model_dump(), "runtime": ctx.engine.get_runtime_stats(job_id)}

    @router.post(
        "/api/jobs/{job_id}/start",
        response_model=JobRecord,
    )
    async def start_job(
        job_id: str, deep: bool = False, smart_revision: str | None = None
    ) -> JobRecord:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail=tr("msg.task_not_found"))
        try:
            await ctx.engine.start_job(job_id, deep=deep, smart_revision=smart_revision)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        job = ctx.store.get_job(job_id)
        assert job is not None
        return job

    @router.post(
        "/api/jobs/{job_id}/pause",
        response_model=JobRecord,
    )
    async def pause_job(job_id: str) -> JobRecord:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail=tr("msg.task_not_found"))
        await ctx.engine.pause_job(job_id)
        cloud.after_pause()
        job = ctx.store.get_job(job_id)
        assert job is not None
        return job

    @router.post(
        "/api/jobs/{job_id}/cancel",
        response_model=JobRecord,
    )
    async def cancel_job(job_id: str) -> JobRecord:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail=tr("msg.task_not_found"))
        await ctx.engine.cancel_job(job_id)
        job = ctx.store.get_job(job_id)
        assert job is not None
        return job

    # In-memory, session-scoped challenges. No confirmation survives a restart.
    removals: dict[str, tuple[str, str, float]] = {}

    def removable_job(job_id: str) -> JobRecord:
        job = ctx.store.get_job(job_id)
        if not job:
            raise HTTPException(404, tr("msg.task_not_found"))
        if job_actions[job_id] > 1 or ctx.engine.is_running(job_id):
            raise HTTPException(409, tr("msg.wait_task"))
        if job.status not in ("completed", "cancelled"):
            raise HTTPException(409, tr("msg.finish_task"))
        return job

    @router.post("/api/jobs/{job_id}/close/prepare")
    async def prepare_close(job_id: str, req: RemovalRequest) -> dict[str, str]:
        job = removable_job(job_id)
        removals.pop(job_id, None)
        if req.word not in ("DELETE", "УДАЛИТЬ"):
            raise HTTPException(400, tr("msg.confirm_remove"))
        challenge = secrets.token_urlsafe(24)
        removals[job_id] = (challenge, job.updated_at, monotonic())
        return {"challenge": challenge}

    @router.post("/api/jobs/{job_id}/close")
    async def close_job(job_id: str, req: RemovalConfirmation | None = None) -> dict[str, bool]:
        job = removable_job(job_id)
        approval = removals.get(job_id)
        if (
            not req
            or not approval
            or req.challenge != approval[0]
            or approval[1] != job.updated_at
            or not 5 <= monotonic() - approval[2] < 120
        ):
            raise HTTPException(409, tr("msg.confirm_remove"))
        del removals[job_id]
        try:
            ctx.engine.close_job(job_id)
        except KeyError:
            raise HTTPException(404, tr("msg.task_not_found")) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"closed": True}

    @router.post("/api/jobs/{job_id}/retry-failed")
    async def retry_failed(job_id: str, req: RetryFailedRequest | None = None) -> dict[str, int]:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail=tr("msg.task_not_found"))
        ids = req.item_ids if req else None
        try:
            requeued = await ctx.engine.retry_failed(
                job_id, ids, confirm_resend=bool(req and req.confirm_resend)
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"requeued": requeued}

    @router.get(
        "/api/jobs/{job_id}/items",
        response_model=PaginatedItems,
    )
    async def list_job_items(
        job_id: str,
        tab: str | None = Query(default=None, pattern="^(queue|pending|skips|quarantine)$"),
        reason: str | None = None,
        search: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> PaginatedItems:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail=tr("msg.task_not_found"))
        page = ctx.store.list_items(
            job_id,
            tab=tab,
            reason=reason,
            search=search,
            limit=limit,
            offset=offset,
        )
        for item in page.items:
            if item.last_error_user_message:
                item.last_error_user_message = localized_error(item.last_error_user_message)
        return page

    @router.get("/api/jobs/{job_id}/exclusions")
    def list_exclusions(
        job_id: str,
        reason: str = Query(pattern="^(system_file|excluded_format|still_only|smart_[a-z_]+)$"),
        search: str = "",
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail=tr("msg.task_not_found"))
        return ctx.store.list_exclusions(job_id, reason, search, limit, offset)

    @router.get("/api/jobs/{job_id}/report")
    def export_report(
        job_id: str,
        fmt: str = Query(default="json", alias="format", pattern="^(json|csv)$"),
    ) -> Response:
        try:
            chunks = ctx.store.iter_job_report(job_id, fmt=fmt)
            # Prime in the worker so an unknown task returns 404 before the headers.
            first = next(chunks)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=tr("msg.task_not_found")) from exc
        media = "text/csv; charset=utf-8" if fmt == "csv" else "application/json; charset=utf-8"
        headers = {"Content-Disposition": f'attachment; filename="lllarge-report-{job_id}.{fmt}"'}
        return StreamingResponse(
            chain((first,), chunks),
            media_type=media,
            headers=headers,
            background=BackgroundTask(chunks.close),
        )

    return router
