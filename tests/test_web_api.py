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
    return app, TestClient(app, base_url="http://127.0.0.1"), be


def test_security_token_and_ui_serving(tmp_path: Path) -> None:
    _, client, _ = _make_client(tmp_path)
    with client:
        # Static HTML serves with injected token, boot splash, fixed scroll shell,
        # font scale inside Settings (not in topbar), and no personal sample paths
        r_ui = client.get("/")
        assert r_ui.status_code == 200
        assert "test-secret-token" in r_ui.text
        assert r_ui.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in r_ui.headers["content-security-policy"]
        assert client.get("/", headers={"Host": "example.invalid"}).status_code == 400
        assert 'id="app-boot-splash"' in r_ui.text
        assert 'class="m3-scroll-area"' in r_ui.text
        assert 'id="scale-dec"' in r_ui.text
        topbar_html = r_ui.text.split('<header class="m3-topbar">', 1)[1].split("</header>", 1)[0]
        assert 'id="scale-dec"' not in topbar_html
        assert r"C:\Photos\iPhone_Archive" in r_ui.text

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


def test_demo_never_checks_github_or_uses_credentials(tmp_path: Path):
    _, client, _ = _make_client(tmp_path)
    headers = {"X-LLLarge-Token": "test-secret-token"}
    with client:
        assert client.get("/api/updates/status", headers=headers).json()["state"] == "disabled"
        for route in ("check", "install", "token"):
            assert client.post(f"/api/updates/{route}", headers=headers, json={}).status_code == 409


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


def test_updates_api_endpoints(tmp_path: Path) -> None:
    import hashlib

    import httpx

    from lllarge.updater import GitHubUpdater, TokenStore

    class _FakeTokens(TokenStore):
        def __init__(self) -> None:
            self.tok: str | None = None

        def set_keyring_token(self, token: str | None) -> None:
            self.tok = token.strip() if token else None

        def resolve(self) -> tuple[str | None, str]:
            return self.tok, ("keyring" if self.tok else "none")

    payload = b"NEW-EXE-CONTENT" * 100
    digest = hashlib.sha256(payload).hexdigest()

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v9.9.9",
                    "name": "v9.9.9",
                    "body": "Notes",
                    "assets": [
                        {
                            "name": "lllarge-v9.9.9-windows-x64.exe",
                            "size": len(payload),
                            "url": "https://api.github.com/repos/istoliarov/lllarge/releases/assets/1",
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "size": 100,
                            "url": "https://api.github.com/repos/istoliarov/lllarge/releases/assets/2",
                        },
                    ],
                },
            )
        if request.url.path.endswith("/assets/2"):
            return httpx.Response(200, text=f"{digest}  lllarge-v9.9.9-windows-x64.exe\n")
        if request.url.path.endswith("/assets/1"):
            return httpx.Response(200, content=payload)
        return httpx.Response(404)

    paths = AppPaths(tmp_path / "upd_appdata").ensure()
    updater = GitHubUpdater(
        repo="istoliarov/lllarge",
        updates_dir=paths.updates_dir,
        current_version="0.3.0",
        token_store=_FakeTokens(),
        client_factory=lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(_handler), **kw
        ),
        is_frozen=False,
    )
    app = create_app(
        paths=paths,
        backend=MockFaultInjectionBackend(authenticated=True),
        updater=updater,
        session_token="upd-token",
    )
    hdr = {"X-LLLarge-Token": "upd-token"}
    with TestClient(app, base_url="http://127.0.0.1") as client:
        st0 = client.get("/api/updates/status", headers=hdr).json()
        assert st0["token_configured"] is False

        st_tok = client.post("/api/updates/token", headers=hdr, json={"token": "ghp_123"}).json()
        assert st_tok["token_configured"] is True
        assert st_tok["token_source"] == "keyring"

        chk = client.post("/api/updates/check", headers=hdr).json()
        assert chk["update_available"] is True
        assert chk["latest_version"] == "9.9.9"

        inst = client.post("/api/updates/install", headers=hdr).json()
        assert inst["status"] == "downloaded"
        assert Path(inst["downloaded_path"]).read_bytes() == payload


def test_download_filter_literal_search_pagination_and_refresh(tmp_path: Path):
    backend = MockFaultInjectionBackend()
    for i in range(110):
        backend.seed_remote_asset(asset_id=str(i), filename=f"img_{i:03}.jpg", payload=b"test")
    backend.seed_remote_asset(asset_id="other", filename="imgX109.jpg", payload=b"other")
    _, client, _ = _make_client(tmp_path, backend)
    hdr = {"X-LLLarge-Token": "test-secret-token"}
    with client:
        assert client.post("/api/remote/sync-index", headers=hdr).json()["indexed"] == 111
        page = client.get("/api/remote/browse?offset=100", headers=hdr).json()
        assert len(page["items"]) == 11
        result = client.post(
            "/api/jobs/dry-run/download",
            json={"target_dir": str(tmp_path / "out"), "search": "IMG_109"},
            headers=hdr,
        ).json()
        assert result["discovered_files"] == result["to_transfer_count"] == 1
        backend.remote_assets.clear()
        assert client.post("/api/remote/sync-index", headers=hdr).json()["indexed"] == 0
        assert client.get("/api/remote/browse", headers=hdr).json()["total"] == 0


def test_account_change_does_not_resume_or_deduplicate_another_users_jobs(tmp_path: Path):
    backend = MockFaultInjectionBackend(authenticated=True, require_2fa_on_login=False)
    app, client, _ = _make_client(tmp_path, backend)
    hdr = {"X-LLLarge-Token": "test-secret-token"}
    source = tmp_path / "image.jpg"
    source.write_bytes(b"example")
    plan = {"paths": [str(source)]}
    with client:
        url = "/api/jobs/dry-run/upload"
        first = client.post(url, headers=hdr, json=plan).json()["job_id"]
        store = app.state.ctx.store
        item = store.list_items(first).items[0]
        store.update_item_status(item.id, "completed", remote_asset_id="cloud-item")
        store.update_job_status(first, "paused_auth")
        assert client.post(url, headers=hdr, json=plan).json()["local_db_duplicate_count"] == 1
        login = client.post(
            "/api/auth/login", headers=hdr,
            json={"apple_id": "different@example.invalid", "password": "mock"},
        )
        assert login.status_code == 200
        assert store.get_job(first).status == "paused_auth"
        assert client.post(f"/api/jobs/{first}/start", headers=hdr).status_code == 409
        assert client.post(url, headers=hdr, json=plan).json()["to_transfer_count"] == 1


def test_upload_requires_login_and_rechecks_quota(tmp_path: Path):
    backend = MockFaultInjectionBackend(
        authenticated=True, quota_total=20, quota_used=15
    )
    _, client, _ = _make_client(tmp_path, backend)
    headers = {"X-LLLarge-Token": "test-secret-token"}
    source = tmp_path / "synthetic.jpg"
    source.write_bytes(b"sample")
    plan = "/api/jobs/dry-run/upload"
    with client:
        summary = client.post(plan, headers=headers, json={"paths": [str(source)]}).json()
        assert not summary["quota_sufficient"]
        start = client.post(f"/api/jobs/{summary['job_id']}/start", headers=headers)
        assert start.status_code == 409 and not backend.upload_calls
        client.post("/api/auth/logout", headers=headers)
        assert client.post(plan, headers=headers, json={"paths": [str(source)]}).status_code == 401
        assert client.post(
            "/api/jobs/dry-run/download", headers=headers, json={"target_dir": str(tmp_path)}
        ).status_code == 401
