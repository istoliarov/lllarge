"""Entrypoint checks without opening a real server, account or UI."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lllarge import __version__, cli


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
