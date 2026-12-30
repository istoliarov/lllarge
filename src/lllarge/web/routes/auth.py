"""Account sign-in and two-factor verification."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from lllarge.config import save_settings
from lllarge.errors import AuthExpiredError, LLLargeError
from lllarge.i18n import tr
from lllarge.journal import Journal
from lllarge.models import AuthState
from lllarge.web.context import AppContext


class LoginRequest(BaseModel):
    apple_id: str
    password: str
    remember: bool | None = None


class TwoFactorRequest(BaseModel):
    code: str


def build_router(ctx: AppContext, journal: Journal) -> APIRouter:
    router = APIRouter()

    @router.get("/api/auth/status", response_model=AuthState)
    async def auth_status() -> AuthState:
        state = await ctx.backend.get_auth_state()
        journal.account(
            authenticated=state.authenticated,
            requires_2fa=state.requires_2fa,
            web_access_ok=state.web_access_ok,
        )
        return state

    def auth_failure(exc: LLLargeError) -> HTTPException:
        journal.record("auth_error", http=exc.http_status)
        status = exc.http_status or (401 if isinstance(exc, AuthExpiredError) else 503)
        return HTTPException(status_code=status, detail=exc.user_message)

    @router.post("/api/auth/login", response_model=AuthState)
    async def auth_login(req: LoginRequest) -> AuthState:
        if ctx.engine.has_running_jobs():
            raise HTTPException(status_code=409, detail=tr("msg.pause_first"))
        try:
            remember = req.remember if req.remember is not None else ctx.settings.remember_login
            state = await ctx.backend.login(req.apple_id, req.password, remember=remember)
            if ctx.settings.remember_login != remember:
                ctx.settings.remember_login = remember
                save_settings(ctx.paths, ctx.settings)
            ctx.store.clear_remote_index(ctx.backend.service_name)
            if state.authenticated and state.account_key:
                await ctx.engine.resume_paused_auth_jobs(state.account_key)
            ctx.events.publish("auth_updated", state.model_dump())
            return state
        except LLLargeError as exc:
            raise auth_failure(exc) from exc

    @router.post("/api/auth/2fa/resend")
    async def auth_resend() -> AuthState:
        try:
            state = await ctx.backend.resend_2fa_code()
        except LLLargeError as exc:
            raise auth_failure(exc) from exc
        ctx.events.publish("auth_updated", state.model_dump())
        return state

    @router.post("/api/auth/2fa")
    async def auth_2fa(req: TwoFactorRequest) -> dict[str, Any]:
        code = req.code.strip()
        if len(code) != 6 or not code.isascii() or not code.isdigit():
            raise HTTPException(status_code=400, detail=tr("msg.six_digits"))
        try:
            state = await ctx.backend.submit_2fa_code(code)
        except LLLargeError as exc:
            raise auth_failure(exc) from exc
        resumed = []
        if state.authenticated and state.account_key:
            resumed = await ctx.engine.resume_paused_auth_jobs(state.account_key)
        ctx.events.publish("auth_updated", state.model_dump())
        return {"auth": state.model_dump(), "resumed_jobs": resumed}

    @router.post("/api/auth/logout")
    async def auth_logout() -> dict[str, str]:
        if ctx.engine.has_running_jobs():
            raise HTTPException(status_code=409, detail=tr("msg.pause_first"))
        await ctx.backend.logout()
        ctx.store.clear_remote_index(ctx.backend.service_name)
        ctx.events.publish("auth_updated", {"authenticated": False})
        return {"status": "logged_out"}

    return router
