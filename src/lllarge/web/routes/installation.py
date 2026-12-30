"""Windows installation and update commands."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from lllarge import __version__
from lllarge.i18n import localized_error, tr
from lllarge.platform import installation as installer
from lllarge.updater import UpdateInfo
from lllarge.web.context import AppContext


class InstallationStatus(BaseModel):
    available: bool = False
    installed: bool = False
    running_installed: bool = False
    will_restart: bool = False
    path: str | None = None


def build_router(
    ctx: AppContext,
    install_lock: asyncio.Lock,
    offline_demo: bool,
    _request_restart: Callable[[], None],
    _check_install_allowed: Callable[..., None],
    _check_updates: Callable[[], Awaitable[UpdateInfo]],
    _download_update: Callable[..., Awaitable[dict[str, Any]]],
    _apply_update: Callable[[str, str], Awaitable[dict[str, Any]]],
) -> APIRouter:
    router = APIRouter()

    # Only the running standalone EXE can be installed. The client supplies no paths.
    @router.get("/api/installation")
    async def installation_status() -> InstallationStatus:
        if ctx.backend.service_name == "mock":
            return InstallationStatus()
        try:
            result = await asyncio.to_thread(installer.install_status)
        except installer.InstallationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return InstallationStatus(**result, will_restart=ctx.restart_after_install)

    @router.post("/api/installation/install")
    async def install_application() -> InstallationStatus:
        if ctx.updater.last_info.install_on_exit:
            raise HTTPException(409, tr("msg.finish_install"))
        if ctx.backend.service_name == "mock":
            raise HTTPException(status_code=409, detail=tr("msg.demo_install"))
        _check_install_allowed(automatic=False)
        async with install_lock:
            try:
                result = await asyncio.to_thread(installer.install_for_current_user)
            except installer.InstallationError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            status = InstallationStatus(**result)
            if not status.installed:
                raise HTTPException(status_code=409, detail=tr("msg.check_install"))
            if not status.running_installed and ctx.on_request_exit is not None:
                ctx.restart_after_install = status.will_restart = True
                _request_restart()
            return status

    # ------------------------------------------------------------------
    # GitHub Releases Updater & Self-Update
    # ------------------------------------------------------------------
    @router.get(
        "/api/updates/status",
        response_model=UpdateInfo,
    )
    async def update_status() -> UpdateInfo:
        if offline_demo:
            return UpdateInfo(current_version=__version__, state="disabled")
        info = ctx.updater.get_status()
        if info.error:
            return info.model_copy(update={"error": localized_error(info.error)})
        return info

    def require_updates() -> None:
        if offline_demo:
            raise HTTPException(status_code=409, detail=tr("msg.demo_updates"))

    @router.post(
        "/api/updates/check",
        response_model=UpdateInfo,
    )
    async def update_check() -> UpdateInfo:
        require_updates()
        return await _check_updates()

    @router.post("/api/updates/install")
    async def update_install() -> dict[str, Any]:
        require_updates()
        return await _download_update(automatic=False)

    @router.post("/api/updates/apply")
    async def update_apply(
        action: Literal["restart", "on_exit", "cancel"], version: str
    ) -> dict[str, Any]:
        require_updates()
        return await _apply_update(action, version)

    return router
