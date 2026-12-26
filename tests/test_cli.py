"""Entrypoint checks without opening a real server, account or UI."""

import sqlite3
import sys
import threading
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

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
    sentinel = tmp_path / "state.sqlite"
    sentinel.write_bytes(b"synthetic, deliberately not a database")

    class LocalServer:
        def __init__(self, config):
            assert config.host == "127.0.0.1" and config.port == 18765
            self.app = config.app

        def run(self):
            headers = {"X-LLLarge-Token": self.app.state.ctx.session_token}
            with TestClient(self.app, base_url="http://127.0.0.1:18765") as client:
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


def test_native_install_restarts_after_window_backend_and_db_close(tmp_path, monkeypatch):
    backend = MockFaultInjectionBackend()
    backend.service_name = "fake"
    actions = []
    closed = threading.Event()
    state = {}

    async def close_backend():
        actions.append("backend closed")

    def destroy():
        actions.append("window closed")
        closed.set()

    class LocalServer:
        should_exit = False

        def __init__(self, config):
            self.app = config.app
            state["ctx"] = self.app.state.ctx
            state["ctx"].settings.auto_check_updates = False

        def run(self):
            with TestClient(self.app, base_url="http://127.0.0.1") as client:
                headers = {"X-LLLarge-Token": state["ctx"].session_token}
                response = client.post("/api/installation/install", headers=headers)
                assert response.json()["will_restart"]
                assert closed.wait(timeout=4) and self.should_exit

    def run_window(*args, **kwargs):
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
    monkeypatch.setattr(cli, "_wait_for_port", lambda *args, **kwargs: True)
    monkeypatch.setattr(cli, "_run_native_window", run_window)
    webview = SimpleNamespace(windows=[SimpleNamespace(destroy=destroy)])
    monkeypatch.setitem(sys.modules, "webview", webview)
    monkeypatch.setattr(cli.uvicorn, "Server", LocalServer)
    monkeypatch.setattr(cli.installation, "install_for_current_user", lambda: {
        "available": True, "installed": True, "running_installed": False,
    })
    monkeypatch.setattr(cli.installation, "launch_installed", launch)
    assert cli.main(["--port", "18765", "--data-dir", str(tmp_path)]) == 0
    assert actions == ["window closed", "backend closed", "installed copy launched"]


def test_incomplete_shutdown_blocks_restart(monkeypatch):
    spawn = Mock()
    monkeypatch.setattr(cli.installation, "launch_installed", spawn)
    ctx = SimpleNamespace(restart_after_install=True, shutdown_complete=False)
    app = SimpleNamespace(state=SimpleNamespace(ctx=ctx))
    assert cli._finish_run(app, Namespace(no_browser=True)) == 1
    spawn.assert_not_called()
