"""Entrypoint checks without opening a real server, account or UI."""

import asyncio
import sqlite3
import sys
import threading
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from lllarge import __version__, cli
from lllarge.backends.mock import MockFaultInjectionBackend


def test_mock_cli_isolates_state_and_does_not_restore_an_account(tmp_path, monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("Mock entrypoint attempted to access a production service")

    monkeypatch.setattr(cli, "ICloudPhotosBackend", reject)
    monkeypatch.setattr(cli, "enable_windows_dpi_awareness", lambda: None)
    monkeypatch.setattr(cli, "configure_logging", lambda paths: None)
    monkeypatch.setattr(cli, "_close_splash", lambda: None)
    monkeypatch.setattr(cli.webbrowser, "open", reject)
    notify = Mock()
    monkeypatch.setattr(cli.windows_update, "notify_update_ready", notify)
    sentinel = tmp_path / "state.sqlite"
    sentinel.write_bytes(b"synthetic, deliberately not a database")

    class LocalServer:
        def __init__(self, config):
            assert config.host == "127.0.0.1" and config.port == 18765
            self.config = config
            self.app = config.app

        def run(self):
            headers = {"X-LLLarge-Token": self.app.state.ctx.session_token}
            with TestClient(self.app, base_url="http://127.0.0.1:18765") as client:
                notify.assert_not_called()
                asyncio.run(self.config.callback_notify())
                assert self.config.callback_notify is None
                notify.assert_called_once_with()
                assert client.get("/").status_code == 200
                health = client.get("/api/health", headers=headers).json()
                assert health["version"] == __version__ and health["backend"] == "mock"
                assert Path(health["db_path"]) == tmp_path / "mock" / "state.sqlite"
                status = client.get("/api/updates/status", headers=headers).json()
                assert status["state"] == "disabled"

    monkeypatch.setattr(cli.uvicorn, "Server", LocalServer)
    args = ["--no-browser", "--mock", "--port", "18765", "--data-dir", str(tmp_path)]
    assert cli.main(args) == 0
    assert sentinel.read_bytes() == b"synthetic, deliberately not a database"
    assert not (tmp_path / "sessions").exists()


@pytest.mark.parametrize("update", [False, True])
def test_native_install_restarts_after_window_backend_and_db_close(tmp_path, monkeypatch, update):
    backend = MockFaultInjectionBackend()
    backend.service_name = "fake"
    actions = []
    closed = threading.Event()
    ready = threading.Event()
    state = {}

    async def close_backend():
        actions.append("backend closed")

    def destroy():
        actions.append("window closed")
        closed.set()

    def launch_helper(downloaded):
        assert downloaded == tmp_path / "synthetic.exe"
        assert state["ctx"].store.list_jobs() == []
        actions.append("helper started")
        return True

    class LocalServer:
        should_exit = False

        def __init__(self, config):
            self.app = config.app
            state["ctx"] = self.app.state.ctx
            state["ctx"].settings.auto_check_updates = False
            updater = state["ctx"].updater
            updater.last_info.is_frozen = True
            updater.last_info.latest_version = "1.0.0"
            updater.download_update = AsyncMock(return_value=tmp_path / "synthetic.exe")
            updater.launch_self_replace = launch_helper

        def run(self):
            with TestClient(self.app, base_url="http://127.0.0.1") as client:
                assert ready.wait(timeout=3)
                headers = {"X-LLLarge-Token": state["ctx"].session_token}
                url = "/api/updates/install" if update else "/api/installation/install"
                response = client.post(url, headers=headers)
                if update:
                    assert response.json()["confirm"] and not closed.is_set()
                    response = client.post(
                        "/api/updates/apply?action=restart&version=1.0.0", headers=headers
                    )
                assert response.json()["will_restart"]
                assert closed.wait(timeout=4) and self.should_exit

    def run_window(*args, on_ready, **kwargs):
        on_ready()
        on_ready()  # WebView may load the page again.
        assert closed.wait(timeout=5)
        return True

    def launch(**options):
        assert options == dict(data_dir=tmp_path, port=18765, browser=False, no_browser=False)
        with pytest.raises(sqlite3.ProgrammingError):
            state["ctx"].store.list_jobs()
        actions.append("installed copy launched")

    monkeypatch.setattr(backend, "close", close_backend)
    monkeypatch.setattr(cli, "ICloudPhotosBackend", lambda path: backend)
    monkeypatch.setattr(cli, "enable_windows_dpi_awareness", lambda: None)
    monkeypatch.setattr(cli, "configure_logging", lambda paths: None)
    monkeypatch.setattr(cli, "_resolve_window_bg", lambda theme: "#ffffff")
    monkeypatch.setattr(cli, "_wait_for_server", lambda *args, **kwargs: True)
    monkeypatch.setattr(cli, "_run_native_window", run_window)
    notify = Mock(side_effect=ready.set)
    monkeypatch.setattr(cli.windows_update, "notify_update_ready", notify)
    webview = SimpleNamespace(windows=[SimpleNamespace(destroy=destroy)])
    monkeypatch.setitem(sys.modules, "webview", webview)
    monkeypatch.setattr(cli.uvicorn, "Server", LocalServer)
    monkeypatch.setattr(
        cli.installation,
        "install_for_current_user",
        lambda: {
            "available": True,
            "installed": True,
            "running_installed": False,
        },
    )
    monkeypatch.setattr(cli.installation, "launch_installed", launch)
    assert cli.main(["--port", "18765", "--data-dir", str(tmp_path)]) == 0
    notify.assert_called_once_with()
    assert state["ctx"].shutdown_complete
    if update:
        assert actions == ["helper started", "window closed", "backend closed"]
    else:
        assert actions == ["window closed", "backend closed", "installed copy launched"]


def test_splash_timeout_does_not_acknowledge_a_blank_window(monkeypatch):
    loaded = threading.Event()
    notify = Mock()

    class DelayedLoad:
        def wait(self, timeout):
            return False

        def __iadd__(self, callback):
            self.callback = callback
            return self

        def is_set(self):
            return loaded.is_set()

    events = SimpleNamespace(loaded=DelayedLoad(), closed=threading.Event())
    window = SimpleNamespace(events=events, show=Mock())
    monkeypatch.setattr(cli, "_finish_splash", Mock())
    monkeypatch.setattr(cli, "_close_splash", Mock())
    cli._reveal_window(window, Mock(), notify)
    window.show.assert_called_once()
    notify.assert_not_called()
    loaded.set()
    events.loaded.callback()
    notify.assert_called_once()


def test_only_our_live_server_can_confirm_startup():
    server = SimpleNamespace(started=False)
    thread = Mock()
    thread.is_alive.side_effect = [True, False, True, False]
    assert not cli._wait_for_server(server, thread, timeout=1)
    server.started = True
    assert cli._wait_for_server(server, thread, timeout=1)
    assert not cli._wait_for_server(server, thread, timeout=1)


def test_browser_failure_cannot_confirm_startup(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(cli.shutil, "which", lambda _: None)
    monkeypatch.setattr(cli.webbrowser, "open", lambda _: False)
    with pytest.raises(OSError):
        cli._open_browser_fallback("http://127.0.0.1")


def test_incomplete_shutdown_blocks_restart(monkeypatch):
    spawn = Mock()
    monkeypatch.setattr(cli.installation, "launch_installed", spawn)
    ctx = SimpleNamespace(restart_after_install=True, shutdown_complete=False)
    app = SimpleNamespace(state=SimpleNamespace(ctx=ctx))
    assert cli._finish_run(app, Namespace(no_browser=True)) == 1
    spawn.assert_not_called()
