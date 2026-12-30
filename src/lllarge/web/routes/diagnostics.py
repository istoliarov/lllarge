"""Local diagnostics, journal export and file pickers."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from lllarge import __version__
from lllarge.i18n import tr
from lllarge.journal import Journal
from lllarge.platform.paths import reveal_in_file_manager
from lllarge.web.context import AppContext


class RevealPathRequest(BaseModel):
    path: str


class PickPathRequest(BaseModel):
    mode: str = Field(default="folder", pattern="^(folder|files)$")


def build_router(
    ctx: AppContext,
    journal: Journal,
    journal_started_at: datetime,
    pending_at_start: frozenset[int],
    pick: Callable[[str], list[str]],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "version": __version__,
            "platform": sys.platform,
            "backend": ctx.backend.service_name,
            "db_path": str(ctx.paths.db_path),
            "db_size_bytes": ctx.paths.db_size_bytes(),
            "logs_dir": str(ctx.paths.logs_dir),
            "temp_upload_bytes": 0,
            "thumbnail_cache_bytes": 0,
        }

    def journal_snapshot() -> dict[str, Any]:
        report = journal.snapshot()
        report.update(ctx.store.pending_upload_summary(ctx.backend.service_name, pending_at_start))
        return report

    @router.get("/api/journal")
    def get_journal(response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return journal_snapshot()

    @router.post("/api/journal/export")
    def export_journal(response: Response) -> dict[str, str | None]:
        # The native dialog is the only source of the destination. Never accept
        # paths, event text or settings supplied by a page for this export.
        response.headers["Cache-Control"] = "no-store"
        chosen = pick("journal")
        if not chosen:
            return {"path": None}
        target = Path(chosen[0])
        if target.suffix.lower() != ".json":
            raise HTTPException(400, tr("msg.json_name"))
        settings = ctx.settings
        report = {
            "version": __version__,
            "session_started_at": journal_started_at.isoformat(timespec="milliseconds"),
            "exported_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "concurrency": settings.concurrency,
            "speed_limit_mbps": settings.speed_limit_mbps,
            **journal_snapshot(),
        }
        payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        try:
            with target.open("x", encoding="utf-8") as stream:
                stream.write(payload)
        except FileExistsError:
            raise HTTPException(409, tr("msg.name_taken")) from None
        except OSError:
            raise HTTPException(500, tr("msg.save_log")) from None
        return {"path": str(target)}

    @router.post("/api/fs/pick")
    async def fs_pick(req: PickPathRequest) -> dict[str, list[str]]:
        chosen = await asyncio.to_thread(pick, req.mode)
        return {"paths": chosen}

    @router.post("/api/fs/reveal")
    async def fs_reveal(req: RevealPathRequest) -> dict[str, bool]:
        return {"ok": await asyncio.to_thread(reveal_in_file_manager, req.path)}

    return router
