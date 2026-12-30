"""Update lifecycle with a synthetic updater and in-process HTTP clients."""

import asyncio
import sqlite3
import threading
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import AppPaths
from lllarge.errors import PermanentAssetError
from lllarge.updater import UpdateInfo
from lllarge.web import app as web

INSTALL = "/api/updates/install"
DECIDE = "/api/updates/apply"
APPLY = DECIDE + "?action=restart&version=1.0.0"
DEFER = DECIDE + "?action=on_exit&version=1.0.0"


def make_app(tmp_path, *, window_ready=None):
    info = UpdateInfo(
        current_version="0.1.0", latest_version="1.0.0", update_available=True, is_frozen=True
    )
    updater = Mock(
        last_info=info,
        check_for_updates=AsyncMock(return_value=info),
        previous_apply_failed=Mock(return_value=False),
        download_update=AsyncMock(return_value=tmp_path / "synthetic.exe"),
        launch_self_replace=Mock(return_value=True),
    )
    app = web.create_app(
        paths=AppPaths(tmp_path),
        backend=MockFaultInjectionBackend(),
        updater=updater,
        on_request_exit=Mock(),
        auto_check_on_startup=window_ready is not None,
        window_ready=window_ready,
    )
    ctx = app.state.ctx
    ctx.settings.auto_install_updates = True
    ctx.engine.shutdown = AsyncMock(wraps=ctx.engine.shutdown)
    client = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://127.0.0.1",
        headers={"X-LLLarge-Token": ctx.session_token},
    )
    return app, client, ctx


@pytest.mark.parametrize("automatic", [False, True])
async def test_update_drains_idle_and_late_streams_then_closes_db(tmp_path, monkeypatch, automatic):
    monkeypatch.setattr(web, "STARTUP_CHECK_DELAY", 0)
    window = threading.Event() if automatic else None
    app, client, ctx = make_app(tmp_path, window_ready=window)
    subscribed, closing = asyncio.Event(), asyncio.Event()
    ctx.on_request_exit.side_effect = closing.set
    subscribe = ctx.events.subscribe

    def listen():
        events = subscribe()
        subscribed.set()
        return events

    monkeypatch.setattr(ctx.events, "subscribe", listen)
    async with asyncio.timeout(5), app.router.lifespan_context(app), client:
        stream = asyncio.create_task(client.get("/api/events"))
        await subscribed.wait()
        ctx.updater.check_for_updates.assert_not_awaited()
        if automatic:
            window.set()
            while not ctx.pending_update:
                await asyncio.sleep(0.01)
        else:
            assert (await client.post(INSTALL)).json()["confirm"]
        ctx.updater.launch_self_replace.assert_not_called()
        assert not ctx.restarting
        assert (await client.post(APPLY)).json()["will_restart"]
        assert "event: restarting" in (await stream).text
        assert "event: restarting" in (await client.get("/api/events")).text
        assert not ctx.events._subscribers
        assert (await client.post(INSTALL)).status_code == 409
        await closing.wait()
        ctx.on_request_exit.assert_called_once()
        ctx.updater.launch_self_replace.assert_called_once_with(tmp_path / "synthetic.exe")
        assert ctx.restart_after_update and not ctx.restart_after_install
        ctx.engine.shutdown.assert_not_awaited()
        assert not ctx.shutdown_complete

    ctx.engine.shutdown.assert_awaited_once()
    assert ctx.shutdown_complete
    with pytest.raises(sqlite3.ProgrammingError):
        ctx.store.list_jobs()


@pytest.mark.parametrize("error", [PermanentAssetError("synthetic failure"), OSError("private")])
async def test_failed_helper_keeps_server_and_engine_available(tmp_path, error):
    app, client, ctx = make_app(tmp_path)
    ctx.updater.launch_self_replace.side_effect = error
    async with app.router.lifespan_context(app), client:
        await client.post(INSTALL)
        response = await client.post(APPLY)
        assert response.status_code == 500 and "private" not in response.text
        assert ctx.updater.last_info.state == "error"
        assert not ctx.restarting
        ctx.on_request_exit.assert_not_called()
        ctx.engine.shutdown.assert_not_awaited()
        assert (await client.post("/api/auth/logout")).status_code == 200


async def test_install_blocks_competing_operations_while_helper_starts(tmp_path, monkeypatch):
    app, client, ctx = make_app(tmp_path)
    started, release = threading.Event(), threading.Event()

    def launch(_path):
        started.set()
        return release.wait(timeout=5)

    ctx.updater.launch_self_replace.side_effect = launch
    monkeypatch.setattr(ctx.engine, "has_running_jobs", Mock(side_effect=[True, False, False]))
    async with app.router.lifespan_context(app), client:
        assert (await client.post(INSTALL)).status_code == 409
        ctx.updater.download_update.assert_not_awaited()
        await client.post(INSTALL)
        request = asyncio.create_task(client.post(APPLY))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            urls = (INSTALL, "/api/updates/check", "/api/auth/logout", "/api/remote/sync-index")
            for url in urls:
                assert (await client.post(url)).status_code == 409
            assert not ctx.restarting
        finally:
            release.set()
        assert (await request).json()["will_restart"]
    ctx.updater.launch_self_replace.assert_called_once()


async def test_update_cannot_interrupt_inflight_request(tmp_path, monkeypatch):
    app, client, ctx = make_app(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    async def logout():
        started.set()
        await release.wait()

    monkeypatch.setattr(ctx.backend, "logout", logout)
    async with asyncio.timeout(5), app.router.lifespan_context(app), client:
        request = asyncio.create_task(client.post("/api/auth/logout"))
        await started.wait()
        assert (await client.post(INSTALL)).status_code == 409
        ctx.updater.download_update.assert_not_awaited()
        release.set()
        assert (await request).status_code == 200


async def test_failed_update_stops_restart_loop_but_allows_manual_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "STARTUP_CHECK_DELAY", 0)
    window = threading.Event()
    window.set()
    app, client, ctx = make_app(tmp_path, window_ready=window)
    checked = threading.Event()
    ctx.updater.previous_apply_failed.side_effect = lambda: checked.set() or True
    async with app.router.lifespan_context(app), client:
        assert await asyncio.to_thread(checked.wait, 3)
        ctx.updater.download_update.assert_not_awaited()
        assert (await client.post(INSTALL)).json()["confirm"]
        assert (await client.post(APPLY)).json()["will_restart"]
    ctx.updater.launch_self_replace.assert_called_once()


@pytest.mark.parametrize("cancel_deferred", [False, True])
async def test_automatic_download_does_not_authorize_installation(
    tmp_path, monkeypatch, cancel_deferred
):
    from argparse import Namespace

    from lllarge.cli import _finish_run

    monkeypatch.setattr(web, "STARTUP_CHECK_DELAY", 0)
    window = threading.Event()
    window.set()
    app, client, ctx = make_app(tmp_path, window_ready=window)
    async with asyncio.timeout(5), app.router.lifespan_context(app), client:
        while not ctx.pending_update:
            await asyncio.sleep(0.01)
        for query in (
            "",
            "?on_exit=false",
            "?action=restart",
            "?version=1.0.0",
            "?action=unknown&version=1.0.0",
        ):
            assert (await client.post(DECIDE + query)).status_code == 422
        for action in ("restart", "on_exit"):
            stale = await client.post(DECIDE, params={"action": action, "version": "0.9.0"})
            assert stale.status_code == 409
        if cancel_deferred:
            assert (await client.post(DEFER)).json()["status"] == "scheduled"
            cancel = await client.post(DECIDE, params={"action": "cancel", "version": "1.0.0"})
            assert cancel.json()["status"] == "ready"
        assert not ctx.updater.last_info.install_on_exit
        assert not ctx.restarting
        ctx.on_request_exit.assert_not_called()
        assert await app.state.tray_exit(False) == "closing"
    assert _finish_run(app, Namespace(no_browser=True)) == 0
    ctx.updater.launch_self_replace.assert_not_called()


async def test_deferred_update_only_after_confirmed_exit_and_shutdown(tmp_path):
    from argparse import Namespace

    from lllarge.cli import _finish_run

    app, client, ctx = make_app(tmp_path)
    async with app.router.lifespan_context(app), client:
        assert (await client.post(APPLY)).status_code == 409
        await client.post(INSTALL)
        ctx.engine.has_running_jobs = Mock(return_value=True)
        assert (await client.post(APPLY)).status_code == 409
        assert (await client.post(DEFER)).json()["status"] == "scheduled"
        assert (await client.post("/api/updates/check")).json()["install_on_exit"]
        assert await app.state.tray_exit(False) == "confirm"
        assert not ctx.restarting
        assert await app.state.tray_exit(True) == "closing"
        assert (await client.post(INSTALL)).status_code == 409
        ctx.updater.launch_self_replace.assert_not_called()
    assert ctx.shutdown_complete
    assert _finish_run(app, Namespace(no_browser=True)) == 0
    ctx.updater.launch_self_replace.assert_called_once_with(
        tmp_path / "synthetic.exe", restart=False
    )


async def test_tray_exit_waits_for_current_file_then_recovers_queue(tmp_path, monkeypatch):
    from lllarge.db.store import StateStore
    from lllarge.scanner.discovery import run_upload_dry_run

    folder = tmp_path / "synthetic"
    folder.mkdir()
    for i in range(3):
        (folder / f"test{i}.jpg").write_bytes(bytes([i]) * 1024)
    app, client, ctx = make_app(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    upload = ctx.backend.upload_file

    async def gated_upload(*args, **kwargs):
        entered.set()
        await release.wait()
        return await upload(*args, **kwargs)

    monkeypatch.setattr(ctx.backend, "upload_file", gated_upload)
    async with asyncio.timeout(8), app.router.lifespan_context(app), client:
        ctx.settings.prevent_sleep = False
        job, _ = run_upload_dry_run(
            store=ctx.store, sources=[folder], service="mock", settings=ctx.settings
        )
        await ctx.engine.start_job(job.id)
        try:
            await entered.wait()
            assert await app.state.tray_exit(False) == "confirm"
            assert ctx.engine.is_running(job.id) and not ctx.exiting
            exit_task = asyncio.create_task(app.state.tray_exit(True))
            await asyncio.sleep(0)
            assert ctx.exiting and not exit_task.done()
        finally:
            release.set()
        assert await exit_task == "closing"
        db_path = ctx.paths.db_path
    reopened = StateStore(db_path)
    try:
        saved = reopened.get_job(job.id)
        assert saved.status == "paused"
        # Auto starts with two workers. Exit drains both and leaves the third queued.
        assert saved.completed_items == 2 and saved.queued_items == 1
    finally:
        reopened.close()
