"""FastAPI integration tests: token security, auth, Dry Run, jobs, reports, settings."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import AppPaths
from lllarge.web.app import create_app


def _make_client(tmp_path: Path, backend: MockFaultInjectionBackend | None = None):
    paths = AppPaths(tmp_path / "web_appdata").ensure()
    be = backend or MockFaultInjectionBackend(authenticated=False, require_2fa_on_login=True)
    app = create_app(
        paths=paths,
        backend=be,
        session_token="test-secret-token",
        engine_kwargs={"base_backoff_sec": 0.01, "health_poll_sec": 0.01},
    )
    return app, TestClient(app), be


def test_security_token_and_ui_serving(tmp_path: Path) -> None:
    _, client, _ = _make_client(tmp_path)
    with client:
        # Static HTML serves with injected token, and app icon serves cleanly
        r_ui = client.get("/")
        assert r_ui.status_code == 200
        assert "test-secret-token" in r_ui.text

        r_ico = client.get("/icon.png")
        assert r_ico.status_code == 200
        assert r_ico.headers["content-type"] == "image/png"

        # API rejects missing or wrong token
        assert client.get("/api/health").status_code == 401
        assert client.get("/api/health", headers={"X-LLLarge-Token": "wrong"}).status_code == 401

        # Valid token succeeds and reports 0 temp disk overhead
        r_ok = client.get("/api/health", headers={"X-LLLarge-Token": "test-secret-token"})
        assert r_ok.status_code == 200
        data = r_ok.json()
        assert data["temp_upload_bytes"] == 0
        assert data["thumbnail_cache_bytes"] == 0


def test_auth_login_2fa_remote_browse_and_download_flow(tmp_path: Path) -> None:
    backend = MockFaultInjectionBackend(authenticated=False, require_2fa_on_login=True)
    backend.seed_remote_asset(
        asset_id="rem-10",
        filename="holiday.jpg",
        payload=b"holiday-jpeg-data" * 50,
        created_at="2024-06-15T12:00:00Z",
        album="Summer",
    )
    _, client, _ = _make_client(tmp_path, backend)
    hdr = {"X-LLLarge-Token": "test-secret-token"}

    with client:
        r1 = client.post(
            "/api/auth/login",
            headers=hdr,
            json={"apple_id": "user@icloud.com", "password": "pw"},
        )
        assert r1.status_code == 200
        assert r1.json()["requires_2fa"] is True

        r2 = client.post("/api/auth/2fa", headers=hdr, json={"code": "123456"})
        assert r2.status_code == 200
        assert r2.json()["auth"]["authenticated"] is True

        # Sync remote index and browse
        r_sync = client.post("/api/remote/sync-index", headers=hdr)
        assert r_sync.status_code == 200
        assert r_sync.json()["indexed"] == 1

        r_br = client.get("/api/remote/browse?album=Summer", headers=hdr)
        assert r_br.status_code == 200
        assert r_br.json()["total"] == 1

        # Download Dry Run & execution
        dl_dir = tmp_path / "dl_out"
        r_dr = client.post(
            "/api/jobs/dry-run/download",
            headers=hdr,
            json={"target_dir": str(dl_dir), "remote_asset_ids": ["rem-10"]},
        )
        assert r_dr.status_code == 200
        jid = r_dr.json()["job_id"]
        assert r_dr.json()["to_transfer_count"] == 1

        r_start = client.post(f"/api/jobs/{jid}/start", headers=hdr)
        assert r_start.status_code == 200

        # Wait briefly for mock task completion
        for _ in range(40):
            st = client.get(f"/api/jobs/{jid}", headers=hdr).json()["status"]
            if st == "completed":
                break
            asyncio.run(asyncio.sleep(0.02))

        assert (dl_dir / "holiday.jpg").read_bytes() == b"holiday-jpeg-data" * 50


def test_upload_dry_run_execution_reports_and_settings(
    tmp_path: Path, sample_iphone_archive: Path
) -> None:
    backend = MockFaultInjectionBackend(authenticated=True)
    _, client, _ = _make_client(tmp_path, backend)
    hdr = {"X-LLLarge-Token": "test-secret-token"}

    with client:
        r_dr = client.post(
            "/api/jobs/dry-run/upload",
            headers=hdr,
            json={"paths": [str(sample_iphone_archive)], "check_remote": True},
        )
        assert r_dr.status_code == 200
        summary = r_dr.json()
        jid = summary["job_id"]
        assert summary["in_batch_duplicate_count"] == 2
        assert summary["to_transfer_count"] == 4

        # Start and wait for completion
        assert client.post(f"/api/jobs/{jid}/start", headers=hdr).status_code == 200
        for _ in range(50):
            job_data = client.get(f"/api/jobs/{jid}", headers=hdr).json()
            if job_data["status"] == "completed":
                break
            asyncio.run(asyncio.sleep(0.02))
        assert job_data["status"] == "completed"
        assert job_data["completed_items"] == 4

        # Check tabs: queue, skips, report CSV & JSON
        assert client.get(f"/api/jobs/{jid}/items?tab=skips", headers=hdr).json()["total"] == 2
        r_csv = client.get(f"/api/jobs/{jid}/report?format=csv", headers=hdr)
        assert r_csv.status_code == 200
        assert "text/csv" in r_csv.headers["content-type"]
        r_json = client.get(f"/api/jobs/{jid}/report?format=json", headers=hdr)
        assert r_json.status_code == 200

        # Settings default theme is auto ('system'), and light/dark/system round-trip cleanly
        assert client.get("/api/settings", headers=hdr).json()["theme"] == "system"
        for mode in ("dark", "light", "system"):
            r_put = client.put(
                "/api/settings",
                headers=hdr,
                json={
                    "concurrency": 2,
                    "speed_limit_mbps": 15.0,
                    "prevent_sleep": False,
                    "live_photo_mode": "still_only",
                    "ignore_system_files": True,
                    "theme": mode,
                    "ui_scale": 130,
                },
            )
            assert r_put.status_code == 200
            saved_settings = client.get("/api/settings", headers=hdr).json()
            assert saved_settings["concurrency"] == 2
            assert saved_settings["theme"] == mode
            assert saved_settings["ui_scale"] == 130

        # Error handling & job control endpoints
        assert client.get("/api/jobs/nonexistent", headers=hdr).status_code == 404
        assert (
            client.post(
                "/api/jobs/dry-run/upload",
                headers=hdr,
                json={"paths": [str(tmp_path / "does_not_exist")]},
            ).status_code
            == 400
        )
        assert client.post(f"/api/jobs/{jid}/pause", headers=hdr).status_code == 200
        assert client.post(f"/api/jobs/{jid}/cancel", headers=hdr).status_code == 200
        assert client.post(f"/api/jobs/{jid}/retry-failed", headers=hdr).status_code == 200
        assert client.post("/api/auth/logout", headers=hdr).status_code == 200
