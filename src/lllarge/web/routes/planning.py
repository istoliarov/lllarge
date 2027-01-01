"""Cloud index and upload/download plans."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, StrictBool

from lllarge.backends.smart_switch import smart_capabilities
from lllarge.errors import AuthExpiredError, LLLargeError, format_error
from lllarge.i18n import tr
from lllarge.journal import Journal
from lllarge.models import DryRunSummary
from lllarge.scanner.catalog import CatalogInterrupted, UploadCatalog
from lllarge.scanner.discovery import prepare_catalog, run_download_dry_run, run_upload_dry_run
from lllarge.scanner.smart_plan import SmartOptions
from lllarge.web.audit import UploadAudit
from lllarge.web.catalog import CloudCatalog
from lllarge.web.context import AppContext


class UploadDryRunRequest(BaseModel):
    smart_switch: SmartOptions | None = None
    paths: list[str] = Field(min_length=1)
    check_remote: bool = True
    verify_content: StrictBool = False
    preview: bool = False


class DownloadDryRunRequest(BaseModel):
    catalog_revision: str | None = None
    target_dir: str = Field(pattern=r"\S")
    preview: bool = False
    search: str | None = None
    remote_asset_ids: list[str] | None = None
    album: str | None = None
    year: str | None = None
    media_type: str | None = None


def build_router(
    ctx: AppContext, journal: Journal, cloud: CloudCatalog, audit: UploadAudit
) -> APIRouter:
    router = APIRouter()

    def _check_catalog_wait() -> None:
        seconds = math.ceil(ctx.engine.service_wait())
        if seconds:
            raise HTTPException(
                503,
                detail=tr("msg.verify_later", seconds),
                headers={"Retry-After": str(seconds)},
            )

    async def _refresh(
        account: str,
        catalog: UploadCatalog | None = None,
        verify_content: bool = False,
    ) -> int:
        try:
            return await cloud.refresh(account, catalog, verify_content)
        except AuthExpiredError as exc:
            journal.record("auth_expired", http=exc.http_status)
            raise HTTPException(status_code=401, detail=format_error(exc).user_message) from exc
        except (CatalogInterrupted, LLLargeError, OSError, sqlite3.Error) as exc:
            _check_catalog_wait()
            raise HTTPException(
                status_code=503,
                detail=tr("msg.verify_failed"),
            ) from exc

    @router.post("/api/remote/sync-index")
    async def sync_remote_index() -> dict[str, Any]:
        _check_catalog_wait()
        auth = await ctx.backend.get_auth_state(include_quota=False)
        if not auth.authenticated or not auth.account_key:
            raise HTTPException(status_code=401, detail=tr("msg.sign_in"))
        if cloud.lock.locked():
            raise HTTPException(409, tr("msg.updating_catalog"))
        total = await _refresh(auth.account_key)
        facets = ctx.store.get_remote_facets(ctx.backend.service_name)
        return {"indexed": total, "facets": facets}

    @router.post("/api/remote/duplicates")
    async def duplicates(
        job_id: str | None = None,
        deep: bool = False,
        offset: int = Query(default=0, ge=0),
    ) -> dict:
        _check_catalog_wait()
        auth = await ctx.backend.get_auth_state(include_quota=False)
        if not auth.authenticated or not auth.account_key:
            raise HTTPException(401, tr("msg.sign_in"))
        job = ctx.store.get_job(job_id) if job_id else None
        if job_id and (
            not job
            or job.service != ctx.backend.service_name
            or job.direction != "upload"
            or json.loads(job.config_json).get("account_key") != auth.account_key
        ):
            raise HTTPException(404, tr("msg.unknown_task"))
        try:
            return await audit.report(auth.account_key, job, deep, offset)
        except AuthExpiredError as exc:
            raise HTTPException(401, tr("msg.sign_in_again")) from exc
        except (CatalogInterrupted, LLLargeError, OSError, sqlite3.Error) as exc:
            raise HTTPException(503, tr("msg.incomplete")) from exc

    @router.get("/api/remote/browse")
    async def browse_remote(
        album: str | None = None,
        year: str | None = None,
        media_type: str | None = None,
        search: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        revision = ctx.store.catalog_revision(ctx.backend.service_name)
        total, items = ctx.store.browse_remote_index(
            ctx.backend.service_name,
            album=album,
            year=year,
            media_type=media_type,
            search=search,
            limit=limit,
            offset=offset,
        )
        facets = ctx.store.get_remote_facets(ctx.backend.service_name)
        return {
            "catalog_revision": revision,
            "total": total,
            "limit": limit,
            "offset": offset,
            "facets": facets,
            "items": [i.model_dump() for i in items],
        }

    @router.post(
        "/api/jobs/dry-run/upload",
        response_model=DryRunSummary,
    )
    async def dry_run_upload(req: UploadDryRunRequest) -> DryRunSummary:
        source_paths = [Path(p) for p in req.paths]
        missing = [str(p) for p in source_paths if not p.exists()]
        if missing:
            journal.record("read_error")
            raise HTTPException(
                status_code=400, detail=tr("msg.path_not_found", ", ".join(missing))
            )

        options = ctx.settings.model_copy()
        check_remote = (
            req.check_remote if "check_remote" in req.model_fields_set else options.check_remote
        )
        if req.verify_content and not check_remote:
            raise HTTPException(status_code=409, detail=tr("msg.enable_cloud"))
        if check_remote:
            _check_catalog_wait()
        auth = await ctx.backend.get_auth_state(include_quota=not check_remote)
        if not auth.authenticated or not auth.account_key:
            raise HTTPException(status_code=401, detail=tr("msg.analysis_sign_in"))

        def _on_progress(step: int, label: str, pct: float, detail: str) -> None:
            ctx.events.publish(
                "dry_run_progress",
                {"step": step, "label": label, "percent": pct, "detail": detail},
            )

        try:
            prepared = None
            capabilities = smart_capabilities(ctx.backend)
            smart_options = {}
            if req.smart_switch:
                req.smart_switch.check(capabilities, check_remote)
                smart_options = req.smart_switch.model_dump(mode="json", exclude_none=True)
            if check_remote:
                prepared = await asyncio.to_thread(
                    prepare_catalog, source_paths, options, smart_options
                )
                await _refresh(auth.account_key, prepared[1], req.verify_content)
                current = await ctx.backend.get_auth_state()
                if not current.authenticated or current.account_key != auth.account_key:
                    raise HTTPException(status_code=401, detail=tr("msg.account_changed"))
                auth = current
            _, summary = await asyncio.to_thread(
                run_upload_dry_run,
                store=ctx.store,
                sources=source_paths,
                service=ctx.backend.service_name,
                settings=options,
                prepared=prepared,
                quota_available_bytes=auth.quota.available_bytes if auth.quota else None,
                account_key=auth.account_key,
                check_remote=check_remote,
                preview=req.preview,
                on_progress=_on_progress,
                smart_options=smart_options,
                smart_capabilities=capabilities,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except OSError as exc:
            journal.record("read_error")
            raise HTTPException(
                status_code=400, detail=tr("msg.read_path", exc.filename or exc)
            ) from exc
        journal.plan(summary)
        return summary

    @router.post(
        "/api/jobs/dry-run/download",
        response_model=DryRunSummary,
    )
    async def dry_run_download(req: DownloadDryRunRequest) -> DryRunSummary:
        target = Path(req.target_dir)
        if target.exists() and not target.is_dir():
            raise HTTPException(status_code=400, detail=tr("msg.destination"))
        auth = await ctx.backend.get_auth_state(include_quota=False)
        if not auth.authenticated or not auth.account_key:
            raise HTTPException(status_code=401, detail=tr("msg.download_sign_in"))

        def verify_selection() -> None:
            if (
                req.catalog_revision is not None
                and req.catalog_revision != ctx.store.catalog_revision(ctx.backend.service_name)
            ):
                raise HTTPException(409, tr("msg.refresh_selection"))

        verify_selection()
        _, summary = await asyncio.to_thread(
            run_download_dry_run,
            store=ctx.store,
            service=ctx.backend.service_name,
            target_dir=target,
            account_key=auth.account_key,
            settings=ctx.settings,
            remote_asset_ids=req.remote_asset_ids,
            preview=req.preview,
            album=req.album,
            year=req.year,
            media_type=req.media_type,
            search=req.search,
        )
        verify_selection()
        journal.plan(summary)
        return summary

    return router
