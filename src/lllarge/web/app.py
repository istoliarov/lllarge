"""Local FastAPI server (127.0.0.1) bridging the Web UI with TransferEngine and StateStore."""

from __future__ import annotations

import asyncio
import json
import math
import secrets
import sqlite3
import sys
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field, StrictBool

from lllarge import __version__
from lllarge.backends.base import CloudBackend
from lllarge.config import AppPaths, UserSettings, load_settings, save_settings
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.errors import AuthExpiredError, LLLargeError, format_error
from lllarge.journal import Journal
from lllarge.models import AuthState, DryRunSummary, JobRecord, PaginatedItems
from lllarge.platform import installation
from lllarge.platform.paths import reveal_in_file_manager
from lllarge.scanner.catalog import CatalogInterrupted, UploadCatalog
from lllarge.scanner.discovery import prepare_catalog, run_download_dry_run, run_upload_dry_run
from lllarge.updater import GitHubUpdater, UpdateInfo
from lllarge.web.audit import UploadAudit
from lllarge.web.catalog import CloudCatalog


def _resolve_static_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "lllarge" / "web" / "static"
        if candidate.exists():
            return candidate
    return Path(__file__).parent / "static"


STATIC_DIR = _resolve_static_dir()
STARTUP_CHECK_DELAY = 2.0


class LoginRequest(BaseModel):
    apple_id: str
    password: str
    remember: bool | None = None


class InstallationStatus(BaseModel):
    available: bool = False
    installed: bool = False
    running_installed: bool = False
    will_restart: bool = False
    path: str | None = None


class TwoFactorRequest(BaseModel):
    code: str


class UploadDryRunRequest(BaseModel):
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


class RetryFailedRequest(BaseModel):
    item_ids: list[int] | None = None
    confirm_resend: StrictBool = False


class RevealPathRequest(BaseModel):
    path: str


class PickPathRequest(BaseModel):
    mode: str = Field(default="folder", pattern="^(folder|files)$")


class UpdateTokenRequest(BaseModel):
    token: str | None = None


class AppContext:
    """Holds live runtime dependencies for the local FastAPI instance."""

    def __init__(
        self,
        *,
        paths: AppPaths,
        store: StateStore,
        backend: CloudBackend,
        events: EventBus,
        engine: TransferEngine,
        settings: UserSettings,
        updater: GitHubUpdater,
        session_token: str,
        on_request_exit: Callable[[], None] | None = None,
    ) -> None:
        self.paths = paths
        self.store = store
        self.backend = backend
        self.events = events
        self.engine = engine
        self.settings = settings
        self.updater = updater
        self.session_token = session_token
        self.on_request_exit = on_request_exit
        self.restart_after_install = False
        self.restart_after_update = False
        self.exiting = False
        self.pending_update: Path | None = None
        self.shutdown_complete = False

    @property
    def restarting(self) -> bool:
        return self.restart_after_install or self.restart_after_update or self.exiting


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
                    parent=root, title="Экспорт журнала",
                    initialfile=f"lllarge-journal-{datetime.now():%Y-%m-%d_%H-%M-%S}.json",
                    defaultextension=".json", filetypes=[("Журнал JSON", "*.json")],
                    confirmoverwrite=False,
                )
                return [chosen] if chosen else []
            if mode == "files":
                chosen = filedialog.askopenfilenames(title="Выберите фото и видео")
                return list(chosen) if chosen else []
            folder = filedialog.askdirectory(title="Выберите папку")
            return [folder] if folder else []
        finally:
            root.destroy()
    except Exception:
        if mode == "journal":
            raise HTTPException(500, "Не удалось открыть окно сохранения журнала.") from None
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
    events = EventBus(observer=journal.observe)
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
        db, backend, events,
        enabled=lambda: (
            ctx.settings.warm_cloud_catalog and not account_change and not ctx.restarting
            and not ctx.engine.has_running_jobs() and not install_lock.locked()
        ),
        idle=lambda: not active_changes and (window_ready is None or window_ready.is_set()),
        service_wait=engine.service_wait,
        on_throttle=engine.defer_requests,
    )

    audit = UploadAudit(cloud)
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
            raise HTTPException(status_code=409, detail="Перед установкой приостановите передачу.")
        # A manual POST counts as one active change. Startup has no request.
        if (
            active_changes > (0 if automatic else 1)
            or install_lock.locked() or check_lock.locked() or ctx.restarting
            or ctx.updater.last_info.state in {"downloading", "applying"}
        ):
            raise HTTPException(status_code=409, detail="Дождитесь завершения текущей операции.")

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
                raise HTTPException(409, "Обновление уже скачано.")
            try:
                downloaded = await ctx.updater.download_update(
                    on_progress=lambda d, t: ctx.events.publish(
                        "update_progress", {"bytes_done": d, "total_bytes": t}
                    )
                )
            except LLLargeError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(
                    status_code=500, detail="Ошибка скачивания обновления."
                ) from exc

            info = ctx.updater.last_info
            if info.is_frozen:
                ctx.pending_update = downloaded
                info.state = "ready"
                ctx.events.publish("update_status", info.model_dump())
            return {
                "status": "downloaded", "downloaded_path": str(downloaded),
                "will_restart": False, "confirm": info.is_frozen, "info": info.model_dump(),
            }

    async def _apply_update(action: str, version: str) -> dict[str, Any]:
        downloaded = ctx.pending_update
        if downloaded is None:
            raise HTTPException(409, "Сначала скачайте обновление.")
        info = ctx.updater.last_info
        if info.state != "ready" or not version or version != info.latest_version:
            raise HTTPException(409, "Версия обновления изменилась. Проверьте её ещё раз.")
        if action in {"on_exit", "cancel"}:
            info.install_on_exit = action == "on_exit"
            ctx.events.publish("update_status", info.model_dump())
            return {
                "status": "scheduled" if info.install_on_exit else "ready",
                "will_restart": False, "info": info.model_dump(),
            }
        if action != "restart":
            raise HTTPException(400, "Подтвердите установку обновления.")
        _check_install_allowed(automatic=False)
        async with install_lock:
            ctx.pending_update = None
            ctx.updater.last_info.install_on_exit = False
            # The helper must acknowledge startup before we commit to closing.
            # Only lifespan shuts down the engine, backend and database, in order.
            try:
                will_restart = await asyncio.to_thread(ctx.updater.launch_self_replace, downloaded)
            except Exception as exc:
                detail = str(exc) if isinstance(exc, LLLargeError) else (
                    "Не удалось запустить установку обновления."
                )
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
            raise HTTPException(status_code=409, detail="Проверка обновлений уже идёт.")
        async with check_lock:
            info = await ctx.updater.check_for_updates()
            ctx.events.publish("update_status", info.model_dump())
            return info

    async def _run_startup_update_check() -> None:
        while window_ready is not None and not window_ready.is_set():
            await asyncio.sleep(0.1)
        await asyncio.sleep(STARTUP_CHECK_DELAY)
        if (
            not ctx.settings.auto_check_updates or ctx.restarting or install_lock.locked()
            or ctx.updater.last_info.state in {"downloading", "applying"}
        ):
            return
        try:
            info = await _check_updates()
            if (
                info.update_available and ctx.settings.auto_install_updates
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
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.state.ctx = ctx

    async def verify_token(
        request: Request,
        x_lllarge_token: str | None = Header(default=None),
        token_q: str | None = Query(default=None, alias="token"),
    ) -> AsyncIterator[None]:
        nonlocal active_changes, account_change, copy_requests
        provided = x_lllarge_token or token_q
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
            raise HTTPException(status_code=409, detail="Дождитесь завершения установки.")
        # A catalog refresh from the previous account must not finish after
        # logout has cleared the index. Also serialize job starts with login.
        changing = request.url.path.startswith("/api/auth/")
        copying = request.url.path.startswith(("/api/jobs/", "/api/remote/"))
        if changing and (account_change or copy_requests):
            raise HTTPException(status_code=409, detail="Дождитесь завершения текущей операции.")
        if copying and account_change:
            raise HTTPException(status_code=409, detail="Дождитесь завершения входа или выхода.")
        nonlocal catalog_request
        indexing = request.url.path in (
            "/api/remote/duplicates", "/api/remote/sync-index", "/api/jobs/dry-run/upload"
        )
        if indexing and (catalog_request or engine.has_running_jobs()):
            raise HTTPException(409, "Для сверки приостановите текущую передачу.")
        if indexing:
            catalog_request = True
        if changing:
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
        html_path = STATIC_DIR / "index.html"
        content = html_path.read_text(encoding="utf-8")
        injected = content.replace("__LLLARGE_SESSION_TOKEN__", ctx.session_token)
        nonce = secrets.token_urlsafe(20)
        return HTMLResponse(
            content=injected.replace("<script", f'<script nonce="{nonce}"'),
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    f"default-src 'self'; script-src 'nonce-{nonce}'; "
                    "style-src 'self' 'unsafe-inline'; "
                    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
                ),
            },
        )

    @app.get("/gsap-3.13.0.min.js")
    async def serve_motion_library() -> FileResponse:
        return FileResponse(STATIC_DIR / "gsap-3.13.0.min.js", media_type="text/javascript")

    @app.get("/icon.png")
    async def serve_icon() -> FileResponse:
        icon_path = STATIC_DIR / "icon.png"
        if not icon_path.exists():
            raise HTTPException(status_code=404, detail="Icon not found")
        return FileResponse(icon_path, media_type="image/png")

    # ------------------------------------------------------------------
    # Health & Diagnostics
    # ------------------------------------------------------------------
    @app.get("/api/health", dependencies=[Depends(verify_token)])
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
        report.update(db.pending_upload_summary(backend.service_name, pending_at_start))
        return report

    @app.get("/api/journal", dependencies=[Depends(verify_token)])
    def get_journal(response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return journal_snapshot()

    @app.post("/api/journal/export", dependencies=[Depends(verify_token)])
    def export_journal(response: Response) -> dict[str, str | None]:
        # The native dialog is the only source of the destination. Never accept
        # paths, event text or settings supplied by a page for this export.
        response.headers["Cache-Control"] = "no-store"
        chosen = _native_pick_dialog("journal")
        if not chosen:
            return {"path": None}
        target = Path(chosen[0])
        if target.suffix.lower() != ".json":
            raise HTTPException(400, "Выберите имя файла с расширением .json.")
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
            raise HTTPException(409, "Файл уже существует. Выберите другое имя.") from None
        except OSError:
            raise HTTPException(500, "Не удалось сохранить журнал. Смените папку.") from None
        return {"path": str(target)}

    # ------------------------------------------------------------------
    # Auth & iCloud Session
    # ------------------------------------------------------------------
    @app.get("/api/auth/status", response_model=AuthState, dependencies=[Depends(verify_token)])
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

    @app.post("/api/auth/login", response_model=AuthState, dependencies=[Depends(verify_token)])
    async def auth_login(req: LoginRequest) -> AuthState:
        if ctx.engine.has_running_jobs():
            raise HTTPException(status_code=409, detail="Сначала приостановите передачу.")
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

    @app.post("/api/auth/2fa/resend", dependencies=[Depends(verify_token)])
    async def auth_resend() -> AuthState:
        try:
            state = await ctx.backend.resend_2fa_code()
        except LLLargeError as exc:
            raise auth_failure(exc) from exc
        ctx.events.publish("auth_updated", state.model_dump())
        return state

    @app.post("/api/auth/2fa", dependencies=[Depends(verify_token)])
    async def auth_2fa(req: TwoFactorRequest) -> dict[str, Any]:
        code = req.code.strip()
        if len(code) != 6 or not code.isascii() or not code.isdigit():
            raise HTTPException(status_code=400, detail="Введите шесть цифр кода.")
        try:
            state = await ctx.backend.submit_2fa_code(code)
        except LLLargeError as exc:
            raise auth_failure(exc) from exc
        resumed = []
        if state.authenticated and state.account_key:
            resumed = await ctx.engine.resume_paused_auth_jobs(state.account_key)
        ctx.events.publish("auth_updated", state.model_dump())
        return {"auth": state.model_dump(), "resumed_jobs": resumed}

    @app.post("/api/auth/logout", dependencies=[Depends(verify_token)])
    async def auth_logout() -> dict[str, str]:
        if ctx.engine.has_running_jobs():
            raise HTTPException(status_code=409, detail="Сначала приостановите передачу.")
        await ctx.backend.logout()
        ctx.store.clear_remote_index(ctx.backend.service_name)
        ctx.events.publish("auth_updated", {"authenticated": False})
        return {"status": "logged_out"}

    # ------------------------------------------------------------------
    # Remote iCloud Index & Download Browser
    # ------------------------------------------------------------------
    def _check_catalog_wait() -> None:
        seconds = math.ceil(ctx.engine.service_wait())
        if seconds:
            raise HTTPException(
                503, detail=f"Пауза запросов к iCloud. Повторите проверку через {seconds} с.",
                headers={"Retry-After": str(seconds)},
            )

    async def _refresh(
        account: str, catalog: UploadCatalog | None = None, verify_content: bool = False,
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
                detail="Не удалось завершить сверку с iCloud. Повторите проверку.",
            ) from exc

    @app.post("/api/remote/sync-index", dependencies=[Depends(verify_token)])
    async def sync_remote_index() -> dict[str, Any]:
        _check_catalog_wait()
        auth = await ctx.backend.get_auth_state(include_quota=False)
        if not auth.authenticated or not auth.account_key:
            raise HTTPException(status_code=401, detail="Войдите в аккаунт.")
        if cloud.lock.locked():
            raise HTTPException(409, "Каталог уже обновляется.")
        total = await _refresh(auth.account_key)
        facets = ctx.store.get_remote_facets(ctx.backend.service_name)
        return {"indexed": total, "facets": facets}

    @app.post("/api/remote/duplicates", dependencies=[Depends(verify_token)])
    async def duplicates(
        job_id: str | None = None, deep: bool = False, offset: int = Query(default=0, ge=0),
    ) -> dict:
        _check_catalog_wait()
        auth = await ctx.backend.get_auth_state(include_quota=False)
        if not auth.authenticated or not auth.account_key:
            raise HTTPException(401, "Войдите в аккаунт.")
        job = ctx.store.get_job(job_id) if job_id else None
        if job_id and (not job or job.service != ctx.backend.service_name
                       or job.direction != "upload"
                       or json.loads(job.config_json).get("account_key") != auth.account_key):
            raise HTTPException(404, "Задача не найдена в текущем аккаунте.")
        try:
            return await audit.report(auth.account_key, job, deep, offset)
        except AuthExpiredError as exc:
            raise HTTPException(401, "Повторите вход в iCloud.") from exc
        except (CatalogInterrupted, LLLargeError, OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "Сверка не завершена. Повторите позже.") from exc

    @app.get("/api/remote/browse", dependencies=[Depends(verify_token)])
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

    # ------------------------------------------------------------------
    # Local Filesystem Helpers
    # ------------------------------------------------------------------
    @app.post("/api/fs/pick", dependencies=[Depends(verify_token)])
    async def fs_pick(req: PickPathRequest) -> dict[str, list[str]]:
        chosen = await asyncio.to_thread(_native_pick_dialog, req.mode)
        return {"paths": chosen}

    @app.post("/api/fs/reveal", dependencies=[Depends(verify_token)])
    async def fs_reveal(req: RevealPathRequest) -> dict[str, bool]:
        ok = await asyncio.to_thread(reveal_in_file_manager, req.path)
        return {"ok": ok}

    # ------------------------------------------------------------------
    # Jobs & Dry Run
    # ------------------------------------------------------------------
    @app.get("/api/jobs", dependencies=[Depends(verify_token)])
    async def list_jobs() -> dict[str, Any]:
        jobs = ctx.store.list_jobs()
        return {
            "jobs": [
                {
                    **j.model_dump(),
                    "runtime": ctx.engine.get_runtime_stats(j.id),
                }
                for j in jobs
            ]
        }

    @app.get("/api/jobs/{job_id}", dependencies=[Depends(verify_token)])
    async def get_job(job_id: str) -> dict[str, Any]:
        job = ctx.store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        return {**job.model_dump(), "runtime": ctx.engine.get_runtime_stats(job_id)}

    @app.post(
        "/api/jobs/dry-run/upload",
        response_model=DryRunSummary,
        dependencies=[Depends(verify_token)],
    )
    async def dry_run_upload(req: UploadDryRunRequest) -> DryRunSummary:
        source_paths = [Path(p) for p in req.paths]
        missing = [str(p) for p in source_paths if not p.exists()]
        if missing:
            journal.record("read_error")
            raise HTTPException(
                status_code=400, detail=f"Путь не найден: {', '.join(missing)}"
            )

        options = ctx.settings.model_copy()
        check_remote = (
            req.check_remote
            if "check_remote" in req.model_fields_set
            else options.check_remote
        )
        if req.verify_content and not check_remote:
            raise HTTPException(status_code=409, detail="Сначала включите сверку с iCloud.")
        if check_remote:
            _check_catalog_wait()
        auth = await ctx.backend.get_auth_state(include_quota=not check_remote)
        if not auth.authenticated or not auth.account_key:
            raise HTTPException(status_code=401, detail="Перед анализом войдите в аккаунт.")

        def _on_progress(step: int, label: str, pct: float, detail: str) -> None:
            ctx.events.publish(
                "dry_run_progress",
                {"step": step, "label": label, "percent": pct, "detail": detail},
            )

        try:
            prepared = None
            if check_remote:
                prepared = await asyncio.to_thread(prepare_catalog, source_paths, options)
                await _refresh(auth.account_key, prepared[1], req.verify_content)
                current = await ctx.backend.get_auth_state()
                if not current.authenticated or current.account_key != auth.account_key:
                    raise HTTPException(status_code=401, detail="Аккаунт изменился. Войдите снова.")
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
            )
        except OSError as exc:
            journal.record("read_error")
            raise HTTPException(
                status_code=400, detail=f"Не удалось прочитать путь: {exc.filename or exc}"
            ) from exc
        journal.plan(summary)
        return summary

    @app.post(
        "/api/jobs/dry-run/download",
        response_model=DryRunSummary,
        dependencies=[Depends(verify_token)],
    )
    async def dry_run_download(req: DownloadDryRunRequest) -> DryRunSummary:
        target = Path(req.target_dir)
        if target.exists() and not target.is_dir():
            raise HTTPException(status_code=400, detail="Выберите папку назначения.")
        auth = await ctx.backend.get_auth_state(include_quota=False)
        if not auth.authenticated or not auth.account_key:
            raise HTTPException(status_code=401, detail="Перед скачиванием войдите в аккаунт.")

        def verify_selection() -> None:
            if (
                req.catalog_revision is not None
                and req.catalog_revision != ctx.store.catalog_revision(ctx.backend.service_name)
            ):
                raise HTTPException(409, "Каталог изменился. Обновите список и проверьте выбор.")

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

    @app.post(
        "/api/jobs/{job_id}/start",
        response_model=JobRecord,
        dependencies=[Depends(verify_token)],
    )
    async def start_job(job_id: str) -> JobRecord:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        try:
            await ctx.engine.start_job(job_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        job = ctx.store.get_job(job_id)
        assert job is not None
        return job

    @app.post(
        "/api/jobs/{job_id}/pause",
        response_model=JobRecord,
        dependencies=[Depends(verify_token)],
    )
    async def pause_job(job_id: str) -> JobRecord:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        await ctx.engine.pause_job(job_id)
        cloud.after_pause()
        job = ctx.store.get_job(job_id)
        assert job is not None
        return job

    @app.post(
        "/api/jobs/{job_id}/cancel",
        response_model=JobRecord,
        dependencies=[Depends(verify_token)],
    )
    async def cancel_job(job_id: str) -> JobRecord:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        await ctx.engine.cancel_job(job_id)
        job = ctx.store.get_job(job_id)
        assert job is not None
        return job

    @app.post("/api/jobs/{job_id}/close", dependencies=[Depends(verify_token)])
    async def close_job(job_id: str) -> dict[str, bool]:
        # A start or retry can still be awaiting account validation before the
        # engine has a running task. The current request itself counts as one.
        if job_actions[job_id] > 1:
            raise HTTPException(409, "Дождитесь завершения действия с задачей.")
        try:
            ctx.engine.close_job(job_id)
        except KeyError:
            raise HTTPException(404, "Задача не найдена") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"closed": True}

    @app.post("/api/jobs/{job_id}/retry-failed", dependencies=[Depends(verify_token)])
    async def retry_failed(job_id: str, req: RetryFailedRequest | None = None) -> dict[str, int]:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        ids = req.item_ids if req else None
        try:
            requeued = await ctx.engine.retry_failed(
                job_id, ids, confirm_resend=bool(req and req.confirm_resend)
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"requeued": requeued}

    @app.get(
        "/api/jobs/{job_id}/items",
        response_model=PaginatedItems,
        dependencies=[Depends(verify_token)],
    )
    async def list_job_items(
        job_id: str,
        tab: str | None = Query(default=None, pattern="^(queue|skips|quarantine)$"),
        search: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> PaginatedItems:
        if ctx.store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        return ctx.store.list_items(
            job_id,
            tab=tab,
            search=search,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/jobs/{job_id}/report", dependencies=[Depends(verify_token)])
    async def export_report(
        job_id: str,
        fmt: str = Query(default="json", alias="format", pattern="^(json|csv)$"),
    ) -> Response:
        try:
            body = ctx.store.export_job_report(job_id, fmt=fmt)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Задача не найдена") from exc
        media = "text/csv; charset=utf-8" if fmt == "csv" else "application/json; charset=utf-8"
        headers = {"Content-Disposition": f'attachment; filename="lllarge-report-{job_id}.{fmt}"'}
        return Response(content=body, media_type=media, headers=headers)

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    @app.get("/api/settings", response_model=UserSettings, dependencies=[Depends(verify_token)])
    async def get_settings() -> UserSettings:
        return ctx.settings

    @app.get("/api/storage", dependencies=[Depends(verify_token)])
    async def storage(response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        result = await asyncio.to_thread(ctx.store.catalog_storage, backend.service_name)
        return {
            **result, "database_bytes": ctx.paths.db_size_bytes(),
            **cloud.status(ctx.settings.warm_cloud_catalog),
        }

    @app.put("/api/settings", response_model=UserSettings, dependencies=[Depends(verify_token)])
    async def put_settings(updated: UserSettings) -> UserSettings:
        merged = ctx.settings.model_copy(update=updated.model_dump(exclude_unset=True))
        warm_changed = merged.warm_cloud_catalog != ctx.settings.warm_cloud_catalog
        ctx.settings = save_settings(ctx.paths, merged)
        if warm_changed:
            cloud.restart_timer()
            events.publish("catalog_idle", {})
        ctx.engine.update_settings(ctx.settings)
        ctx.updater.repo = ctx.settings.update_repo
        return ctx.settings

    # Only the running standalone EXE can be installed. The client supplies no paths.
    @app.get("/api/installation", dependencies=[Depends(verify_token)])
    async def installation_status() -> InstallationStatus:
        if ctx.backend.service_name == "mock":
            return InstallationStatus()
        try:
            result = await asyncio.to_thread(installation.install_status)
        except installation.InstallationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return InstallationStatus(**result, will_restart=ctx.restart_after_install)

    @app.post("/api/installation/install", dependencies=[Depends(verify_token)])
    async def install_application() -> InstallationStatus:
        if ctx.updater.last_info.install_on_exit:
            raise HTTPException(409, "Сначала завершите установку обновления.")
        if ctx.backend.service_name == "mock":
            raise HTTPException(status_code=409, detail="В деморежиме установка недоступна.")
        _check_install_allowed(automatic=False)
        async with install_lock:
            try:
                result = await asyncio.to_thread(installation.install_for_current_user)
            except installation.InstallationError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            status = InstallationStatus(**result)
            if not status.installed:
                raise HTTPException(status_code=409, detail="Не удалось проверить установку.")
            if not status.running_installed and ctx.on_request_exit is not None:
                ctx.restart_after_install = status.will_restart = True
                _request_restart()
            return status

    # ------------------------------------------------------------------
    # GitHub Releases Updater & Self-Update
    # ------------------------------------------------------------------
    @app.get(
        "/api/updates/status",
        response_model=UpdateInfo,
        dependencies=[Depends(verify_token)],
    )
    async def update_status() -> UpdateInfo:
        if offline_demo:
            return UpdateInfo(current_version=__version__, state="disabled")
        return await asyncio.to_thread(ctx.updater.get_status)

    def require_updates() -> None:
        if offline_demo:
            raise HTTPException(status_code=409, detail="Обновления отключены в деморежиме.")

    @app.post(
        "/api/updates/check",
        response_model=UpdateInfo,
        dependencies=[Depends(verify_token)],
    )
    async def update_check() -> UpdateInfo:
        require_updates()
        return await _check_updates()

    @app.post(
        "/api/updates/token",
        response_model=UpdateInfo,
        dependencies=[Depends(verify_token)],
    )
    async def update_token(req: UpdateTokenRequest) -> UpdateInfo:
        require_updates()
        try:
            info = await asyncio.to_thread(ctx.updater.save_token, req.token)
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail="Не удалось сохранить токен в Credential Manager."
            ) from exc
        ctx.events.publish("update_status", info.model_dump())
        return info

    @app.post("/api/updates/install", dependencies=[Depends(verify_token)])
    async def update_install() -> dict[str, Any]:
        require_updates()
        return await _download_update(automatic=False)

    @app.post("/api/updates/apply", dependencies=[Depends(verify_token)])
    async def update_apply(
        action: Literal["restart", "on_exit", "cancel"], version: str
    ) -> dict[str, Any]:
        require_updates()
        return await _apply_update(action, version)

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
            yield 'event: restarting\ndata: {}\n\n'

        return StreamingResponse(_stream(), media_type="text/event-stream")

    return app
