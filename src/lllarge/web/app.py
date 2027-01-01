"""Local FastAPI server (127.0.0.1) bridging the Web UI with TransferEngine and StateStore."""

from __future__ import annotations

import asyncio
import secrets
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from datetime import UTC, datetime
from threading import Event
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from lllarge import __version__
from lllarge.backends.base import CloudBackend
from lllarge.config import AppPaths, load_settings
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.errors import LLLargeError
from lllarge.i18n import Language, render_ui, tr, use_language
from lllarge.journal import Journal
from lllarge.updater import GitHubUpdater, UpdateInfo
from lllarge.web.audit import UploadAudit
from lllarge.web.catalog import CloudCatalog
from lllarge.web.context import AppContext
from lllarge.web.routes import auth, diagnostics, jobs, planning, smart_switch
from lllarge.web.routes import installation as installs
from lllarge.web.routes import settings as preferences
from lllarge.web.routes.gallery import Gallery
from lllarge.web.templates import STATIC_DIR, ui_template


class LanguageMiddleware:
    """Bind requests, streaming responses and lifespan tasks to this app's settings."""

    def __init__(self, app: ASGIApp, language: Callable[[], Language]) -> None:
        self.app = app
        self.language = language

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with use_language(self.language):
            await self.app(scope, receive, send)


STARTUP_CHECK_DELAY = 2.0


def _native_pick_dialog(mode: str) -> list[str]:
    """Open the system picker on a worker thread. Only journal export can save."""
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            if mode == "journal":
                chosen = filedialog.asksaveasfilename(
                    parent=root,
                    title=tr("msg.export_log"),
                    initialfile=f"lllarge-journal-{datetime.now():%Y-%m-%d_%H-%M-%S}.json",
                    defaultextension=".json",
                    filetypes=[(tr("msg.json_log"), "*.json")],
                    confirmoverwrite=False,
                )
                return [chosen] if chosen else []
            if mode == "files":
                chosen = filedialog.askopenfilenames(title=tr("msg.select_media"))
                return list(chosen) if chosen else []
            folder = filedialog.askdirectory(title=tr("msg.select_folder"))
            return [folder] if folder else []
        finally:
            root.destroy()
    except Exception:
        if mode == "journal":
            raise HTTPException(500, tr("msg.log_dialog")) from None
        return []


def create_app(
    *,
    paths: AppPaths,
    backend: CloudBackend,
    store: StateStore | None = None,
    updater: GitHubUpdater | None = None,
    session_token: str | None = None,
    engine_kwargs: dict[str, Any] | None = None,
    auto_check_on_startup: bool = False,
    on_request_exit: Callable[[], None] | None = None,
    window_ready: Event | None = None,
) -> FastAPI:
    """Build configured FastAPI application with token guard and lifecycle management."""
    paths.ensure()
    db = store or StateStore(paths.db_path)
    recovered = db.recover_interrupted_jobs()
    pending_at_start = frozenset(db.pending_upload_states(backend.service_name))
    settings = load_settings(paths)
    journal_started_at = datetime.now(UTC)
    journal = Journal(paths, db, demo=backend.service_name == "mock", recovered=recovered)
    gallery = Gallery()

    def observe(event: str, data: dict[str, Any]) -> None:
        if event == "auth_expired":
            gallery.reset()
        journal.observe(event, data)

    events = EventBus(observer=observe)
    engine = TransferEngine(
        store=db,
        backend=backend,
        events=events,
        settings=settings,
        **(engine_kwargs or {}),
    )
    offline_demo = backend.service_name == "mock" and updater is None
    upd = updater or GitHubUpdater(
        repo=settings.update_repo,
        updates_dir=paths.updates_dir,
    )
    token = session_token or secrets.token_urlsafe(24)

    ctx = AppContext(
        paths=paths,
        store=db,
        backend=backend,
        events=events,
        engine=engine,
        settings=settings,
        updater=upd,
        session_token=token,
        on_request_exit=on_request_exit,
    )

    install_lock = asyncio.Lock()
    check_lock = asyncio.Lock()
    active_changes = 0
    account_change = False
    copy_requests = 0
    job_actions: Counter[str] = Counter()
    cloud = CloudCatalog(
        db,
        backend,
        events,
        enabled=lambda: (
            ctx.settings.warm_cloud_catalog
            and not account_change
            and not ctx.restarting
            and not ctx.engine.has_running_jobs()
            and not install_lock.locked()
        ),
        idle=lambda: not active_changes and (window_ready is None or window_ready.is_set()),
        service_wait=engine.service_wait,
        on_throttle=engine.defer_requests,
    )

    audit = UploadAudit(cloud, engine.set_review_deadline, engine.preflight_changed)
    engine.audit = audit.run
    cloud.busy = engine.has_running_jobs
    catalog_request = False
    engine.catalog_busy = lambda: cloud.running or catalog_request

    def _request_restart() -> None:
        # Wake idle SSE subscribers before Uvicorn starts draining connections.
        ctx.events.publish("restarting", {})
        if ctx.on_request_exit is not None:
            asyncio.get_running_loop().call_later(0.4, ctx.on_request_exit)

    def _check_install_allowed(*, automatic: bool) -> None:
        if ctx.engine.has_running_jobs():
            raise HTTPException(status_code=409, detail=tr("msg.pause_install"))
        # A manual POST counts as one active change. Startup has no request.
        if (
            active_changes > (0 if automatic else 1)
            or install_lock.locked()
            or check_lock.locked()
            or ctx.restarting
            or ctx.updater.last_info.state in {"downloading", "applying"}
        ):
            raise HTTPException(status_code=409, detail=tr("msg.busy"))

    async def _tray_exit(confirmed: bool) -> str:
        # Runs on the server loop. Seal the queue before allowing the window to close.
        if ctx.restarting:
            return "closing"
        if active_changes or install_lock.locked():
            return "busy"
        if ctx.engine.has_running_jobs() and not confirmed:
            return "confirm"
        ctx.exiting = True
        try:
            await ctx.engine.pause_all()
        except Exception:
            ctx.exiting = False
            return "failed"
        _request_restart()
        return "closing"

    async def _download_update(*, automatic: bool) -> dict[str, Any]:
        _check_install_allowed(automatic=automatic)
        async with install_lock:
            if ctx.pending_update is not None:
                raise HTTPException(409, tr("msg.already_downloaded"))
            try:
                downloaded = await ctx.updater.download_update(
                    on_progress=lambda d, t: ctx.events.publish(
                        "update_progress", {"bytes_done": d, "total_bytes": t}
                    )
                )
            except LLLargeError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=500, detail=tr("msg.download_error")) from exc

            info = ctx.updater.last_info
            if info.is_frozen:
                ctx.pending_update = downloaded
                info.state = "ready"
                ctx.events.publish("update_status", info.model_dump())
            return {
                "status": "downloaded",
                "downloaded_path": str(downloaded),
                "will_restart": False,
                "confirm": info.is_frozen,
                "info": info.model_dump(),
            }

    async def _apply_update(action: str, version: str) -> dict[str, Any]:
        downloaded = ctx.pending_update
        if downloaded is None:
            raise HTTPException(409, tr("msg.download_first"))
        info = ctx.updater.last_info
        if info.state != "ready" or not version or version != info.latest_version:
            raise HTTPException(409, tr("msg.version_changed"))
        if action in {"on_exit", "cancel"}:
            info.install_on_exit = action == "on_exit"
            ctx.events.publish("update_status", info.model_dump())
            return {
                "status": "scheduled" if info.install_on_exit else "ready",
                "will_restart": False,
                "info": info.model_dump(),
            }
        if action != "restart":
            raise HTTPException(400, tr("msg.confirm_update"))
        _check_install_allowed(automatic=False)
        async with install_lock:
            ctx.pending_update = None
            ctx.updater.last_info.install_on_exit = False
            # The helper must acknowledge startup before we commit to closing.
            # Only lifespan shuts down the engine, backend and database, in order.
            try:
                will_restart = await asyncio.to_thread(ctx.updater.launch_self_replace, downloaded)
            except Exception as exc:
                detail = str(exc) if isinstance(exc, LLLargeError) else (tr("msg.start_update"))
                ctx.updater.last_info.state = "error"
                ctx.updater.last_info.error = detail
                raise HTTPException(status_code=500, detail=detail) from exc
            finally:
                ctx.events.publish("update_status", ctx.updater.last_info.model_dump())

            if will_restart:
                ctx.restart_after_update = True
                _request_restart()
            return {
                "status": "applying" if will_restart else "downloaded",
                "downloaded_path": str(downloaded),
                "will_restart": will_restart,
            }

    async def _check_updates() -> UpdateInfo:
        if ctx.pending_update is not None:
            return ctx.updater.last_info
        if check_lock.locked():
            raise HTTPException(status_code=409, detail=tr("msg.check_running"))
        async with check_lock:
            info = await ctx.updater.check_for_updates()
            ctx.events.publish("update_status", info.model_dump())
            return info

    async def _run_startup_update_check() -> None:
        while window_ready is not None and not window_ready.is_set():
            await asyncio.sleep(0.1)
        await asyncio.sleep(STARTUP_CHECK_DELAY)
        if (
            not ctx.settings.auto_check_updates
            or ctx.restarting
            or install_lock.locked()
            or ctx.updater.last_info.state in {"downloading", "applying"}
        ):
            return
        try:
            info = await _check_updates()
            if (
                info.update_available
                and ctx.settings.auto_install_updates
                and not await asyncio.to_thread(ctx.updater.previous_apply_failed)
            ):
                await _download_update(automatic=True)
        except Exception:
            ctx.events.publish("update_status", ctx.updater.last_info.model_dump())

    async def _stop_startup_check(task: asyncio.Task[None]) -> None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        _app.state.loop = asyncio.get_running_loop()
        _app.state.tray_exit = _tray_exit
        async with AsyncExitStack() as cleanup:
            if store is None:
                cleanup.callback(ctx.store.close)
            cleanup.push_async_callback(ctx.backend.close)
            cleanup.push_async_callback(ctx.engine.shutdown)
            warm_task = asyncio.create_task(cloud.run())
            cleanup.push_async_callback(cloud.stop, warm_task)
            if auto_check_on_startup and not offline_demo:
                bg_check = asyncio.create_task(_run_startup_update_check())
                cleanup.push_async_callback(_stop_startup_check, bg_check)
            yield
        ctx.shutdown_complete = True

    app = FastAPI(title="lllarge", version=__version__, lifespan=lifespan)
    app.add_middleware(LanguageMiddleware, language=lambda: ctx.settings.language)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.state.ctx = ctx

    async def verify_token(
        request: Request,
        x_lllarge_token: str | None = Header(default=None),
        token_q: str | None = Query(default=None, alias="token"),
    ) -> AsyncIterator[None]:
        nonlocal active_changes, account_change, copy_requests
        provided = x_lllarge_token
        if not request.url.path.startswith("/api/gallery/"):
            provided = provided or token_q
        if not provided or not secrets.compare_digest(
            provided.encode(), ctx.session_token.encode()
        ):
            raise HTTPException(status_code=401, detail="Invalid local session token")
        if request.method == "GET":
            yield
            return
        # Count in-flight scans, sign-ins and job starts, including time spent
        # awaiting a worker before a transfer becomes visible to the engine.
        if install_lock.locked() or ctx.restarting:
            raise HTTPException(status_code=409, detail=tr("msg.wait_install"))
        # A catalog refresh from the previous account must not finish after
        # logout has cleared the index. Also serialize job starts with login.
        changing = request.url.path.startswith("/api/auth/")
        copying = request.url.path.startswith(("/api/jobs/", "/api/remote/"))
        if changing and (account_change or copy_requests):
            raise HTTPException(status_code=409, detail=tr("msg.busy"))
        if copying and account_change:
            raise HTTPException(status_code=409, detail=tr("msg.wait_auth"))
        nonlocal catalog_request
        indexing = request.url.path in (
            "/api/remote/duplicates",
            "/api/remote/sync-index",
            "/api/jobs/dry-run/upload",
        )
        if indexing and (catalog_request or engine.has_running_jobs()):
            raise HTTPException(409, tr("msg.pause_verify"))
        if indexing:
            catalog_request = True
        if changing:
            gallery.reset()
            account_change = True
        if copying:
            copy_requests += 1
        job_id = request.path_params.get("job_id")
        if job_id:
            job_actions[job_id] += 1
        active_changes += 1
        try:
            if changing:
                # Let a background request finish its current page before changing sessions.
                async with cloud.lock:
                    cloud.reset()
            yield
        finally:
            if indexing:
                catalog_request = False
            active_changes -= 1
            if job_id:
                job_actions[job_id] -= 1
                if not job_actions[job_id]:
                    del job_actions[job_id]
            if changing:
                account_change = False
                cloud.restart_timer()
                events.publish("catalog_idle", {})
            if copying:
                copy_requests -= 1

    # ------------------------------------------------------------------
    # Static UI entry
    # ------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def serve_ui() -> HTMLResponse:
        content = render_ui(ui_template(), ctx.settings.language)
        injected = content.replace("__LLLARGE_SESSION_TOKEN__", ctx.session_token)
        nonce = secrets.token_urlsafe(20)
        return HTMLResponse(
            content=injected.replace("<script", f'<script nonce="{nonce}"'),
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    f"default-src 'self'; script-src 'nonce-{nonce}'; "
                    "style-src 'self' 'unsafe-inline'; img-src 'self' blob:; worker-src 'self'; "
                    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
                ),
            },
        )

    @app.get("/gallery-worker.js")
    async def gallery_worker() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "gallery-worker.js",
            media_type="text/javascript",
            headers={"Cache-Control": "no-store", "Content-Security-Policy": "default-src 'self'"},
        )

    @app.get("/icon.png")
    async def serve_icon() -> FileResponse:
        icon_path = STATIC_DIR / "icon.png"
        if not icon_path.exists():
            raise HTTPException(status_code=404, detail="Icon not found")
        return FileResponse(icon_path, media_type="image/png")

    for router in (
        gallery.router(ctx, lambda: account_change),
        diagnostics.build_router(
            ctx,
            journal,
            journal_started_at,
            pending_at_start,
            lambda mode: _native_pick_dialog(mode),
        ),
        auth.build_router(ctx, journal),
        planning.build_router(ctx, journal, cloud, audit),
        smart_switch.build_router(ctx, cloud),
        jobs.build_router(ctx, cloud, job_actions),
        preferences.build_router(ctx, cloud),
        installs.build_router(
            ctx,
            install_lock,
            offline_demo,
            _request_restart,
            _check_install_allowed,
            _check_updates,
            _download_update,
            _apply_update,
        ),
    ):
        app.include_router(router, dependencies=[Depends(verify_token)])

    # ------------------------------------------------------------------
    # Real-time SSE Stream
    # ------------------------------------------------------------------
    @app.get("/api/events", dependencies=[Depends(verify_token)])
    async def sse_events() -> StreamingResponse:
        async def _stream():
            yield 'event: connected\ndata: {"ok": true}\n\n'
            if not ctx.restarting:
                async with aclosing(ctx.events.subscribe()) as stream:
                    async for chunk in stream:
                        if ctx.restarting:
                            break
                        yield chunk
            # Even a late connection or a subscriber with older events queued
            # should receive the signal that stops EventSource reconnecting.
            yield "event: restarting\ndata: {}\n\n"

        return StreamingResponse(_stream(), media_type="text/event-stream")

    return app
