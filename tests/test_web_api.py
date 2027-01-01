"""FastAPI integration tests: token security, auth, Dry Run, jobs, reports, settings."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

from fastapi.testclient import TestClient

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import AppPaths
from lllarge.errors import TransientNetworkError
from lllarge.platform import installation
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
        nonce = r_ui.headers["content-security-policy"].split("'nonce-")[1].split("'")[0]
        assert r_ui.text.count(f'<script nonce="{nonce}"') == 1
        assert "node.animate(" in r_ui.text and "gsap" not in r_ui.text
        assert client.get("/", headers={"Host": "example.invalid"}).status_code == 400
        assert 'id="app-boot-splash"' in r_ui.text
        assert 'class="m3-scroll-area"' in r_ui.text
        assert 'id="scale-dec"' in r_ui.text
        topbar_html = r_ui.text.split('<header class="m3-topbar">', 1)[1].split("</header>", 1)[0]
        assert 'id="scale-dec"' not in topbar_html
        assert 'id="btn-pick-folder">Добавить папку' in r_ui.text
        assert 'id="btn-run-dryrun" disabled' in r_ui.text
        assert 'class="m3-nav-label">Копирование</span>' in r_ui.text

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
        for route in ("check", "install"):
            assert client.post(f"/api/updates/{route}", headers=headers, json={}).status_code == 409


def test_login_remember_preference_survives_settings_changes_and_restart(tmp_path: Path):
    headers = {"X-LLLarge-Token": "test-secret-token"}
    credentials = {"apple_id": "demo@example.invalid", "password": "synthetic-password"}
    app, client, _ = _make_client(tmp_path)
    with client:
        assert client.get("/api/settings", headers=headers).json()["remember_login"]
        state = client.post(
            "/api/auth/login", headers=headers, json={**credentials, "remember": False}
        ).json()
        assert not state["remember"] and state["requires_2fa"]
        verified = client.post("/api/auth/2fa", headers=headers, json={"code": "123456"})
        assert not verified.json()["auth"]["remember"]
        client.put("/api/settings", headers=headers, json={"ui_scale": 110}).raise_for_status()
        settings = app.state.ctx.paths.settings_path.read_text(encoding="utf-8")
        assert all(value not in settings for value in credentials.values())
    _, client, _ = _make_client(tmp_path)
    with client:
        assert not client.get("/api/settings", headers=headers).json()["remember_login"]
        state = client.post("/api/auth/login", headers=headers, json=credentials).json()
        assert state["remember"] is False


def test_installation_disabled_in_demo(tmp_path: Path, monkeypatch):
    _, client, _ = _make_client(tmp_path)
    headers = {"X-LLLarge-Token": "test-secret-token"}
    blocked = Mock(side_effect=AssertionError("Demo accessed the Windows profile"))
    monkeypatch.setattr(installation, "install_status", blocked)
    monkeypatch.setattr(installation, "install_for_current_user", blocked)
    with client:
        assert not client.get("/api/installation", headers=headers).json()["available"]
        assert client.post("/api/installation/install", headers=headers).status_code == 409
    blocked.assert_not_called()


def test_installation_requires_token_and_explicit_action(tmp_path: Path, monkeypatch):
    backend = MockFaultInjectionBackend()
    backend.service_name = "icloud_photos"
    _, client, _ = _make_client(tmp_path, backend)
    headers = {"X-LLLarge-Token": "test-secret-token"}
    status = {"available": True, "installed": False, "path": str(tmp_path / "lllarge.exe")}
    inspect = Mock(return_value=status)
    install = Mock(return_value={**status, "installed": True})
    monkeypatch.setattr(installation, "install_status", inspect)
    monkeypatch.setattr(installation, "install_for_current_user", install)
    with client:
        assert client.get("/api/installation").status_code == 401
        assert client.post("/api/installation/install").status_code == 401
        inspect.assert_not_called()
        assert client.get("/api/installation", headers=headers).json()["available"]
        prefs = {"show_install_offer": False}
        client.put("/api/settings", headers=headers, json=prefs).raise_for_status()
        client.put("/api/settings", headers=headers, json={"theme": "dark"}).raise_for_status()
        assert not client.get("/api/settings", headers=headers).json()["show_install_offer"]
        install.assert_not_called()
        result = client.post("/api/installation/install", headers=headers, json={"path": "ignored"})
        assert result.json()["installed"] and not result.json()["running_installed"]
        install.assert_called_once_with()
        install.side_effect = installation.InstallationError("Synthetic conflict")
        conflict = client.post("/api/installation/install", headers=headers)
        assert conflict.status_code == 409 and conflict.json()["detail"] == "Synthetic conflict"


def test_installation_excludes_concurrent_work_and_restarts_once(tmp_path, monkeypatch):
    backend = MockFaultInjectionBackend()
    backend.service_name = "fake"
    app, client, _ = _make_client(tmp_path, backend)
    ctx = app.state.ctx
    closed = threading.Event()
    ctx.on_request_exit = Mock(side_effect=closed.set)
    started, release = threading.Event(), threading.Event()
    url = "/api/installation/install"
    headers = {"X-LLLarge-Token": ctx.session_token}

    def install():
        started.set()
        assert release.wait(timeout=5)
        return {"available": True, "installed": True, "running_installed": False}

    fake_install = Mock(side_effect=install)
    monkeypatch.setattr(installation, "install_for_current_user", fake_install)
    with client, ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(ctx.engine, "has_running_jobs", lambda: True)
        assert client.post(url, headers=headers).status_code == 409
        monkeypatch.setattr(ctx.engine, "has_running_jobs", lambda: False)
        ctx.updater.last_info.state = "applying"
        assert client.post(url, headers=headers).status_code == 409
        ctx.updater.last_info.state = "idle"
        fake_install.assert_not_called()
        installing = pool.submit(client.post, url, headers=headers)
        try:
            assert started.wait(timeout=5)
            assert client.post(url, headers=headers).status_code == 409
            assert client.post("/api/auth/logout", headers=headers).status_code == 409
            assert not ctx.restart_after_install
        finally:
            release.set()
        assert installing.result().json()["will_restart"]
        assert ctx.restart_after_install and not ctx.shutdown_complete
        assert client.post(url, headers=headers).status_code == 409
        assert closed.wait(timeout=3)
    fake_install.assert_called_once()
    ctx.on_request_exit.assert_called_once()
    assert ctx.shutdown_complete


def test_repair_and_failed_installation_never_close_the_app(tmp_path, monkeypatch):
    backend = MockFaultInjectionBackend()
    backend.service_name = "fake"
    app, client, _ = _make_client(tmp_path, backend)
    ctx = app.state.ctx
    ctx.on_request_exit = Mock()
    install = Mock(
        side_effect=[
            installation.InstallationError("conflict"),
            {"installed": False},
            {"installed": True, "running_installed": True, "available": True},
        ]
    )
    monkeypatch.setattr(installation, "install_for_current_user", install)
    with client:
        for expected in (409, 409, 200):
            response = client.post(
                "/api/installation/install", headers={"X-LLLarge-Token": ctx.session_token}
            )
            assert response.status_code == expected
            assert not response.json().get("will_restart")
            assert not ctx.restart_after_install
    ctx.on_request_exit.assert_not_called()


def test_2fa_resend_is_local_protected_and_does_not_authorize(tmp_path: Path):
    _, client, _ = _make_client(tmp_path)
    headers = {"X-LLLarge-Token": "test-secret-token"}
    route = "/api/auth/2fa/resend"
    with client:
        assert client.post(route).status_code == 401
        assert client.post(route, headers=headers).status_code == 409
        login = {"apple_id": "test@example.invalid", "password": "synthetic"}
        client.post("/api/auth/login", headers=headers, json=login).raise_for_status()
        state = client.post(route, headers=headers).json()
        assert state["requires_2fa"] and not state["authenticated"]
        assert state["two_factor_delivery"] == "mock"
        for code in ("123", "12345a", "１２３４５６"):
            invalid = client.post("/api/auth/2fa", headers=headers, json={"code": code})
            assert invalid.status_code == 400 and code not in invalid.text
        client.post("/api/auth/2fa", headers=headers, json={"code": "654321"}).raise_for_status()
        assert client.post(route, headers=headers).status_code == 409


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
        assert client.post(f"/api/jobs/{jid}/retry-failed", headers=hdr).status_code == 409
        assert client.get(f"/api/jobs/{jid}", headers=hdr).json()["status"] == "cancelled"
        assert client.post("/api/auth/logout", headers=hdr).status_code == 200


def test_retry_after_crash_requires_per_item_consent(tmp_path, monkeypatch):
    monkeypatch.setattr("lllarge.web.audit.UploadAudit.checkpoints", ())
    app, client, backend = _make_client(tmp_path, MockFaultInjectionBackend(authenticated=True))
    source = tmp_path / "test.jpg"
    source.write_bytes(b"synthetic")
    with client:
        client.headers.update({"X-LLLarge-Token": "test-secret-token"})
        store = app.state.ctx.store
        plan = client.post("/api/jobs/dry-run/upload", json={"paths": [str(source)]})
        jid = plan.json()["job_id"]
        item = store.get_next_runnable_item(jid)
        store.update_item_status(item.id, "in_progress")
        store.recover_interrupted_jobs()
        path = f"/api/jobs/{jid}"
        assert client.post(path + "/start").is_success
        client.portal.call(app.state.ctx.engine.wait_job, jid, 5)
        failed = client.get(path + "/items?tab=quarantine").json()["items"][0]
        assert failed["upload_uncertain"] and failed["last_error_code"] == "UploadUnconfirmed"
        retry = path + "/retry-failed"
        assert client.post(retry, json={"confirm_resend": True}).status_code == 409
        assert client.post(retry, json={"confirm_resend": "yes"}).status_code == 422
        assert client.post(retry).is_success
        client.portal.call(app.state.ctx.engine.wait_job, jid, 5)
        assert not backend.upload_calls
        body = {"confirm_resend": True, "item_ids": [item.id]}
        assert client.post(retry, json=body).json()["requeued"] == 1
        client.portal.call(app.state.ctx.engine.wait_job, jid, 5)
        assert backend.upload_calls == [source.name]
        assert client.post(retry, json=body).json()["requeued"] == 0


def test_multi_folder_preview_and_start(tmp_path: Path):
    app, client, backend = _make_client(tmp_path, MockFaultInjectionBackend(authenticated=True))
    left, right = tmp_path / "left", tmp_path / "right"
    nested = left / "nested"
    nested.mkdir(parents=True)
    right.mkdir()
    (nested / "frame.jpg").write_bytes(b"original")
    (right / "frame.jpg").write_bytes(b"distinct")
    (right / "renamed.jpg").write_bytes(b"original")
    with client:
        client.headers.update({"X-LLLarge-Token": "test-secret-token"})
        paths = [str(p) for p in (left, nested, right, right / "frame.jpg")]
        plan = client.post(
            "/api/jobs/dry-run/upload", json={"paths": paths, "preview": True}
        ).json()
        assert plan["discovered_files"] == 3 and plan["in_batch_duplicate_files"] == 1
        assert plan["to_transfer_count"] == 2 and plan["to_transfer_bytes"] == 16
        jid = plan["job_id"]
        skips = client.get(f"/api/jobs/{jid}/items?tab=skips").json()
        assert skips["total"] == 1 and not backend.upload_calls
        skipped = skips["items"][0]
        assert Path(skipped["primary_path"]).name == "renamed.jpg"
        assert Path(skipped["duplicate_of_path"]).name == "frame.jpg"
        assert client.post(f"/api/jobs/{jid}/start").is_success
        client.portal.call(app.state.ctx.engine.wait_job, jid, 5)
        assert sorted(backend.remote_payloads.values()) == [b"distinct", b"original"]


def test_close_finished_job_preserves_files_and_dedup_after_restart(
    tmp_path: Path, confirm_removal
):
    app, client, backend = _make_client(tmp_path, MockFaultInjectionBackend(authenticated=True))
    source = tmp_path / "sample.jpg"
    source.write_bytes(b"original")
    hdr = {"X-LLLarge-Token": "test-secret-token"}
    plan = {"paths": [str(source)], "check_remote": False}
    with client:
        assert client.post("/api/jobs/missing/close").status_code == 401
        client.headers.update(hdr)
        assert client.post("/api/jobs/missing/close").status_code == 404
        job = client.post("/api/jobs/dry-run/upload", json=plan).json()["job_id"]
        url = f"/api/jobs/{job}"
        assert client.post(f"{url}/close").status_code == 409
        client.post(f"{url}/start").raise_for_status()
        client.portal.call(app.state.ctx.engine.wait_job, job, 5)
        assert client.get(url).json()["completed_items"] == 1
        assert confirm_removal(client, url).json() == {"closed": True}
        assert client.get("/api/jobs").json()["jobs"] == []
        for suffix in ("", "/items", "/report"):
            assert client.get(url + suffix).status_code == 404
        for action in ("start", "retry-failed", "close"):
            assert client.post(f"{url}/{action}").status_code == 404
        assert source.read_bytes() == b"original"
        assert list(backend.remote_payloads.values()) == [b"original"]
    _, restarted, _ = _make_client(tmp_path, MockFaultInjectionBackend(authenticated=True))
    with restarted:
        restarted.headers.update(hdr)
        assert restarted.get("/api/jobs").json()["jobs"] == []
        again = restarted.post("/api/jobs/dry-run/upload", json=plan).json()
        assert again["local_db_duplicate_count"] == 1
        assert again["to_transfer_count"] == 0


def test_close_only_finished_jobs_and_keep_other_transfers(tmp_path: Path, confirm_removal):
    app, client, _ = _make_client(tmp_path)
    with client:
        client.headers.update({"X-LLLarge-Token": "test-secret-token"})
        store = app.state.ctx.store
        jobs = {}
        for status in ("scanning", "paused", "paused_auth", "running", "cancelled", "completed"):
            job = store.create_job(
                direction="download",
                service="mock",
                source_root="mock",
                target_root=str(tmp_path),
                status=status,
            )
            jobs[status] = job.id
            if status == "completed":
                store.add_items_bulk(
                    [
                        {
                            "job_id": job.id,
                            "primary_path": "demo.jpg",
                            "filename": "demo.jpg",
                            "total_size_bytes": 1,
                            "status": "failed",
                        }
                    ]
                )
            url = f"/api/jobs/{job.id}"
            if status in ("cancelled", "completed"):
                assert confirm_removal(client, url).is_success
            else:
                assert client.post(url + "/close").status_code == 409
                assert store.get_job(job.id).status == status
        assert [j.id for j in store.list_jobs(limit=1)] == [jobs["running"]]
        assert len(client.get("/api/jobs").json()["jobs"]) == 4


def test_cannot_close_while_start_checks_the_account(tmp_path: Path, monkeypatch, confirm_removal):
    app, client, _ = _make_client(tmp_path)
    entered, release = threading.Event(), threading.Event()

    async def validate(job_id):
        entered.set()
        await asyncio.to_thread(release.wait, 5)

    with client, ThreadPoolExecutor(max_workers=1) as pool:
        client.headers.update({"X-LLLarge-Token": "test-secret-token"})
        ctx = app.state.ctx
        monkeypatch.setattr(ctx.engine, "_validate_account", validate)
        job = ctx.store.create_job(
            direction="upload",
            service="mock",
            source_root="demo",
            target_root="mock",
            status="completed",
        )
        url = f"/api/jobs/{job.id}"
        starting = pool.submit(client.post, f"{url}/start")
        try:
            assert entered.wait(5)
            assert client.post(f"{url}/close").status_code == 409
        finally:
            release.set()
        assert starting.result(timeout=5).is_success
        client.portal.call(ctx.engine.wait_job, job.id, 5)
        assert confirm_removal(client, url).is_success


def test_ui_previews_do_not_start_transfers_or_hide_existing_jobs(tmp_path: Path):
    backend = MockFaultInjectionBackend(authenticated=True)
    app, client, _ = _make_client(tmp_path, backend)
    headers = {"X-LLLarge-Token": "test-secret-token"}
    source = tmp_path / "synthetic;frame.jpg"
    source.write_bytes(b"synthetic" * 160)
    stamp = source.stat().st_mtime_ns
    with client:
        store = app.state.ctx.store
        endpoint = "/api/jobs/dry-run/upload"
        normal = client.post(endpoint, headers=headers, json={"paths": [str(source)]}).json()
        for _ in range(2):
            preview = client.post(
                endpoint, headers=headers, json={"paths": [str(source)], "preview": True}
            ).json()
        assert preview["catalog_total"] == 0
        assert preview["to_transfer_count"] == 1
        assert [j.id for j in store.list_jobs(limit=1)] == [normal["job_id"]]
        assert store.get_job(preview["job_id"]).status == "ready"
        assert not backend.remote_assets
        assert client.post(f"/api/jobs/{preview['job_id']}/start", headers=headers).is_success
        assert store.list_jobs(limit=1)[0].id == preview["job_id"]
        assert source.read_bytes() == b"synthetic" * 160
        assert source.stat().st_mtime_ns == stamp


def test_partial_settings_keep_other_choices(tmp_path: Path):
    _, client, _ = _make_client(tmp_path)
    headers = {"X-LLLarge-Token": "test-secret-token"}
    with client:
        settings = "/api/settings"
        assert client.get(settings, headers=headers).json()["check_remote"] is True
        original = client.put(
            settings,
            headers=headers,
            json={
                "check_remote": False,
                "speed_limit_mbps": 2.5,
                "concurrency": 2,
                "remember_login": False,
                "show_install_offer": False,
                "ui_scale": 130,
            },
        ).json()
        changed = client.put(settings, headers=headers, json={"theme": "dark"}).json()
        assert changed == {**original, "theme": "dark"}
        cleared = client.put(settings, headers=headers, json={"speed_limit_mbps": None}).json()
        assert cleared == {**changed, "speed_limit_mbps": None}
        assert client.put(settings, headers=headers, json={"concurrency": 0}).status_code == 422
        assert client.put(settings, headers=headers, json={"concurrency": 7}).status_code == 422
        assert client.put(settings, headers=headers, json={"concurrency": "auto"}).is_success
        assert client.get(settings, headers=headers).json()["concurrency"] == "auto"
        assert client.get(settings, headers=headers).json() == {**cleared, "concurrency": "auto"}
        # Old preview settings cannot pin the new adaptive scheduler.
        key = "upload_interval_ms"
        assert key not in cleared
        assert "set-interval" not in client.get("/").text
        saved = client.put(settings, headers=headers, json={key: 4000}).json()
        assert saved == {**cleared, "concurrency": "auto"}


def test_refresh_is_atomic_and_never_uses_stale_data_after_failure(tmp_path):
    class Catalog(MockFaultInjectionBackend):
        broken = False

        async def iter_remote_assets(self):
            async for item in super().iter_remote_assets():
                yield item
            if self.broken:
                raise TransientNetworkError("private error")

    backend = Catalog(authenticated=True)
    backend.seed_remote_asset(asset_id="old", filename="old.jpg", payload=b"same")
    path = tmp_path / "source.jpg"
    path.write_bytes(b"same")
    app, client, _ = _make_client(tmp_path, backend)
    with client:
        client.headers.update({"X-LLLarge-Token": "test-secret-token"})
        endpoint = "/api/jobs/dry-run/upload"
        request = {"paths": [str(path)], "preview": True}
        first = client.post(endpoint, json=request).json()
        assert first["catalog_refreshed"] and first["remote_duplicate_count"] == 1
        backend.remote_assets.clear()
        for i in range(129):
            backend.seed_remote_asset(asset_id=str(i), filename=f"{i}.jpg", payload=b"other")
        backend.broken = True
        result = client.post(endpoint, json=request)
        assert result.status_code == 503 and "private" not in result.text
        assert app.state.ctx.store.get_remote_facets("mock")["total"] == 1
        assert not backend.upload_calls and not backend.download_calls
        backend.broken = False
        new = client.post(endpoint, json=request).json()
        assert new["catalog_total"] == 129 and new["to_transfer_count"] == 1
        backend.seed_remote_asset(asset_id="1", filename="renamed.jpg", payload=b"same")
        changed = client.post(endpoint, json=request).json()
        assert changed["catalog_total"] == 129 and changed["to_transfer_count"] == 0
        backend.broken = True
        local = client.post(endpoint, json={**request, "check_remote": False}).json()
        assert not local["catalog_refreshed"] and local["to_transfer_count"] == 1


def test_explicit_content_verification_uses_only_candidates_and_invalidates_cache(tmp_path):
    backend = MockFaultInjectionBackend(authenticated=True)
    a = backend.seed_remote_asset(asset_id="a", filename="renamed.jpg", payload=b"same")
    b = backend.seed_remote_asset(asset_id="b", filename="dup.jpg", payload=b"diff")
    c = backend.seed_remote_asset(asset_id="c", filename="other.mov", payload=b"larger")
    a.checksum, b.checksum, c.checksum = "version1", None, "opaque"
    source = tmp_path / "synthetic"
    source.mkdir()
    (source / "dup.jpg").write_bytes(b"same")
    (source / "unique.jpg").write_bytes(b"keep")
    app, client, _ = _make_client(tmp_path, backend)
    with client:
        client.headers.update({"X-LLLarge-Token": "test-secret-token"})

        def plan(deep=False):
            result = client.post(
                "/api/jobs/dry-run/upload",
                json={
                    "paths": [str(source)],
                    "preview": True,
                    "verify_content": deep,
                },
            )
            assert result.is_success
            return result.json()

        assert plan()["unverified_upload_files"] == 2 and not backend.hash_calls
        verified = plan(True)
        assert verified["unverified_upload_files"] == 0
        assert verified["remote_duplicate_count"] == verified["to_transfer_count"] == 1
        assert backend.hash_calls == [("a", False), ("b", False)]
        assert not backend.upload_calls and not backend.download_calls
        assert plan()["remote_duplicate_count"] == 1
        assert plan(True)["unverified_upload_files"] == 0
        assert backend.hash_calls == [("a", False), ("b", False), ("b", False)]
        job_id = verified["job_id"]
        assert client.post(f"/api/jobs/{job_id}/start").is_success
        client.portal.call(app.state.ctx.engine.wait_job, job_id, 5)
        assert backend.upload_calls == ["unique.jpg"]
        a.checksum = "version2"
        backend.remote_payloads["a"] = b"edit"
        # Only unique.jpg is still in the fresh snapshot. Local history cannot hide dup.jpg.
        updated = plan(True)
        assert updated["remote_duplicate_count"] == updated["to_transfer_count"] == 1
        assert updated["local_db_duplicate_count"] == 0
        assert backend.hash_calls[-2:] == [("a", False), ("b", False)]


def test_remote_live_components_skip_only_matching_bytes(tmp_path):
    backend = MockFaultInjectionBackend(authenticated=True)
    asset = backend.seed_remote_asset(
        asset_id="live", filename="renamed.heic", payload=b"frame", live_video=b"other"
    )
    asset.live_video_checksum = "opaque"
    source = tmp_path / "pair"
    source.mkdir()
    (source / "one.heic").write_bytes(b"frame")
    (source / "one.mov").write_bytes(b"movie")
    _, client, _ = _make_client(tmp_path, backend)
    with client:
        client.headers.update({"X-LLLarge-Token": "test-secret-token"})
        endpoint = "/api/jobs/dry-run/upload"
        request = {"paths": [str(source)], "preview": True}
        plan = client.post(endpoint, json=request).json()
        assert plan["previous_duplicate_files"] == plan["unverified_upload_files"] == 1
        request["verify_content"] = True
        plan = client.post(endpoint, json=request).json()
        assert plan["unverified_upload_files"] == 0 and plan["to_transfer_count"] == 1
        assert backend.hash_calls == [("live", True)]
        queue = client.get(f"/api/jobs/{plan['job_id']}/items?tab=queue").json()
        assert queue["items"][0]["filename"] == "one.mov"
        backend.remote_payloads["live"] = b"frame"
        backend.live_videos["live"] = b"movie"
        asset.live_video_checksum = "changed"
        plan = client.post(endpoint, json=request).json()
        assert plan["previous_duplicate_files"] == 2 and not plan["to_transfer_count"]


def test_account_change_waits_for_catalog_refresh(tmp_path: Path):
    started, resume = threading.Event(), threading.Event()

    class SlowCatalog(MockFaultInjectionBackend):
        async def iter_remote_assets(self):
            started.set()
            assert await asyncio.to_thread(resume.wait, 5)
            async for asset in super().iter_remote_assets():
                yield asset

    backend = SlowCatalog(authenticated=True)
    backend.seed_remote_asset(asset_id="demo", filename="frame.jpg", payload=b"demo")
    _, client, _ = _make_client(tmp_path, backend)
    headers = {"X-LLLarge-Token": "test-secret-token"}
    with client, ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, "/api/remote/sync-index", headers=headers)
        try:
            assert started.wait(5)
            assert client.post("/api/auth/logout", headers=headers).status_code == 409
        finally:
            resume.set()
        assert pending.result(timeout=5).is_success
        assert client.post("/api/auth/logout", headers=headers).is_success
        assert client.get("/api/remote/browse", headers=headers).json()["total"] == 0


def test_updates_api_endpoints(tmp_path: Path) -> None:
    import hashlib

    import httpx2

    from lllarge.updater import GitHubUpdater

    payload = b"NEW-EXE-CONTENT" * 100
    digest = hashlib.sha256(payload).hexdigest()

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/releases/latest"):
            return httpx2.Response(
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
            return httpx2.Response(200, text=f"{digest}  lllarge-v9.9.9-windows-x64.exe\n")
        if request.url.path.endswith("/assets/1"):
            return httpx2.Response(200, content=payload)
        return httpx2.Response(404)

    paths = AppPaths(tmp_path / "upd_appdata").ensure()
    updater = GitHubUpdater(
        repo="istoliarov/lllarge",
        updates_dir=paths.updates_dir,
        current_version="0.3.0",
        client_factory=lambda **kw: httpx2.AsyncClient(
            transport=httpx2.MockTransport(_handler), **kw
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
        assert "token_configured" not in st0 and "token_source" not in st0
        assert client.post("/api/updates/token", headers=hdr, json={}).status_code == 404
        page = client.get("/").text
        assert "in-gh-token" not in page and "/api/updates/token" not in page
        assert "Доступ к GitHub" not in page and "btn-upd-check" in page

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
    plan = {"paths": [str(source)], "check_remote": False}
    with client:
        url = "/api/jobs/dry-run/upload"
        first = client.post(url, headers=hdr, json=plan).json()["job_id"]
        store = app.state.ctx.store
        item = store.list_items(first).items[0]
        store.update_item_status(item.id, "completed", remote_asset_id="cloud-item")
        store.update_job_status(first, "paused_auth")
        assert client.post(url, headers=hdr, json=plan).json()["local_db_duplicate_count"] == 1
        login = client.post(
            "/api/auth/login",
            headers=hdr,
            json={"apple_id": "different@example.invalid", "password": "mock"},
        )
        assert login.status_code == 200
        assert store.get_job(first).status == "paused_auth"
        assert client.post(f"/api/jobs/{first}/start", headers=hdr).status_code == 409
        assert client.post(url, headers=hdr, json=plan).json()["to_transfer_count"] == 1


def test_upload_requires_login_and_rechecks_quota(tmp_path: Path):
    backend = MockFaultInjectionBackend(authenticated=True, quota_total=20, quota_used=15)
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
        assert (
            client.post(
                "/api/jobs/dry-run/download", headers=headers, json={"target_dir": str(tmp_path)}
            ).status_code
            == 401
        )
