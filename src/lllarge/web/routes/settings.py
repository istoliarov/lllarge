"""User preferences and catalog storage."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Response

from lllarge.config import UserSettings, save_settings
from lllarge.web.catalog import CloudCatalog
from lllarge.web.context import AppContext


def build_router(ctx: AppContext, cloud: CloudCatalog) -> APIRouter:
    router = APIRouter()

    @router.get("/api/settings", response_model=UserSettings)
    async def get_settings() -> UserSettings:
        return ctx.settings

    @router.get("/api/storage")
    async def storage(response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        result = await asyncio.to_thread(ctx.store.catalog_storage, ctx.backend.service_name)
        return {
            **result,
            "database_bytes": ctx.paths.db_size_bytes(),
            **cloud.status(ctx.settings.warm_cloud_catalog),
        }

    @router.put("/api/settings", response_model=UserSettings)
    async def put_settings(updated: UserSettings) -> UserSettings:
        merged = ctx.settings.model_copy(update=updated.model_dump(exclude_unset=True))
        warm_changed = merged.warm_cloud_catalog != ctx.settings.warm_cloud_catalog
        ctx.settings = save_settings(ctx.paths, merged)
        if warm_changed:
            cloud.restart_timer()
            ctx.events.publish("catalog_idle", {})
        ctx.engine.update_settings(ctx.settings)
        ctx.updater.repo = ctx.settings.update_repo
        return ctx.settings

    return router
