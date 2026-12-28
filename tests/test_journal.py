"""Journal data, copy outcomes and privacy using isolated, synthetic jobs."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from lllarge.backends.mock import FaultRule, MockFaultInjectionBackend
from lllarge.config import AppPaths, UserSettings, save_settings
from lllarge.engine.events import EventBus
from lllarge.journal import Journal
from lllarge.scanner import discovery
from lllarge.web.app import create_app

_TOKEN = "synthetic-local-token"
_HEADERS = {"X-LLLarge-Token": _TOKEN}


def test_service_wait_is_identified_without_private_details(tmp_path, store):
    journal = Journal(AppPaths(tmp_path).ensure(), store, demo=True, recovered=0)
    journal.observe("network_offline", {
        "http_status": 503, "attempt": 1, "retry_in_sec": 12, "message": "private",
    })
    entry = journal.snapshot()["items"][0]
    assert "временно недоступен" in entry["message"]
    assert "HTTP 503" in entry["detail"] and "12 с" in entry["detail"]
    assert "private" not in str(entry)
    for _ in range(32):
        journal.observe("network_offline", {
            "http_status": 503, "confirming": True, "retry_in_sec": 16, "filename": "private",
        })
    entries = journal.snapshot()["items"]
    assert "при проверке копии" in entries[0]["message"]
    assert "HTTP 503" in entries[0]["detail"] and "16 с" in entries[0]["detail"]
    assert entries[1] == entry and "private" not in str(entries[0])


def _client(paths: AppPaths, backend: MockFaultInjectionBackend) -> TestClient:
    save_settings(paths.ensure(), UserSettings(prevent_sleep=False))
    app = create_app(
        backend=backend, paths=paths, session_token=_TOKEN,
        engine_kwargs={"base_backoff_sec": 0.01, "health_poll_sec": 0.01},
    )
    return TestClient(app, base_url="http://127.0.0.1")


def _run(client: TestClient, job: str) -> None:
    assert client.post(f"/api/jobs/{job}/start", headers=_HEADERS).is_success
    client.portal.call(client.app.state.ctx.engine.wait_job, job, 5)


def test_token_auth_privacy_and_restart(tmp_path: Path) -> None:
    paths = AppPaths(tmp_path / "data").ensure()
    (paths.logs_dir / "lllarge.log").write_text("private-raw-log", encoding="utf-8")
    email = "private-email@example.invalid"
    password = "private-password"
    with _client(paths, MockFaultInjectionBackend(authenticated=False)) as client:
        assert client.get("/api/journal").status_code == 401
        assert client.get("/api/journal?token=wrong").status_code == 401
        assert client.post(
            "/api/auth/login", headers=_HEADERS, json={"apple_id": email, "password": password}
        ).json()["requires_2fa"]
        assert client.post(
            "/api/auth/2fa", headers=_HEADERS, json={"code": "986734"}
        ).json()["auth"]["authenticated"]
        for _ in range(5):
            assert client.get("/api/auth/status", headers=_HEADERS).is_success
        response = client.get("/api/journal", headers=_HEADERS)
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["persisted"]
        items = response.json()["items"]
        assert [item["category"] for item in items] == ["Аккаунт", "Аккаунт", "Приложение"]
        assert "SQLite" in items[-1]["detail"]
        timestamps = [datetime.fromisoformat(item["timestamp"]) for item in items]
        assert timestamps == sorted(timestamps, reverse=True)
        assert all(stamp.tzinfo == UTC for stamp in timestamps)

    path = paths.logs_dir / "journal-demo.jsonl"
    with path.open("ab") as stream:
        stream.write(b'{"message":"private-text"}\n[1,"auth",0,"private-name"]\n')
        stream.write(b'[1,"index",0,"private-argument"]\n[1,"private-kind",0]\n\xff\n[0,')
    with _client(paths, MockFaultInjectionBackend()) as restarted:
        snapshot = restarted.get("/api/journal", headers=_HEADERS).json()
        assert snapshot["items"][1:] == items
        output = json.dumps(snapshot) + path.read_text(encoding="ascii")
        for secret in (_TOKEN, "private-", str(tmp_path), password, email):
            assert secret not in output
        assert not re.search(r"(?<!\d)986734(?!\d)", output)
    isolated = Journal(paths, Mock(), demo=False, recovered=0)
    assert len(isolated.snapshot()["items"]) == 1
    assert len(Journal(paths, Mock(), demo=True, recovered=0).snapshot()["items"]) == 5


def test_job_results_and_cancelled_retry_preserve_failures(tmp_path: Path) -> None:
    paths = AppPaths(tmp_path / "state")
    backend = MockFaultInjectionBackend()
    source = tmp_path / "private-source"
    source.mkdir()
    for name, fault in [("a", "rate_limit"), ("b", "permanent")]:
        filename = f"private-{name}.jpg"
        (source / filename).write_bytes(name.encode() * 80)
        backend.add_fault(filename, FaultRule(fault, message="private-error-text"))
    with _client(paths, backend) as client:
        plan = client.post(
            "/api/jobs/dry-run/upload", headers=_HEADERS, json={"paths": [str(source)]}
        ).json()
        assert plan["catalog_total"] == 0
        job = plan["job_id"]
        _run(client, job)
        result = client.get("/api/journal", headers=_HEADERS).json()
        latest = result["items"][0]
        assert latest["level"] == "warning"
        assert "Скопировано 1 из 2" in latest["detail"] and "Ошибок 1" in latest["detail"]
        assert any("Каталог пуст" in entry["message"] for entry in result["items"])
        details = [entry["detail"] for entry in result["items"]]
        assert any("HTTP 429" in text for text in details)
        assert any("HTTP 400" in text for text in details)
        output = json.dumps(result) + (paths.logs_dir / "journal-demo.jsonl").read_text()
        for secret in ("private-", job, _TOKEN, tmp_path.name):
            assert secret not in output
        url = f"/api/jobs/{job}"
        assert client.post(url + "/cancel", headers=_HEADERS).is_success
        assert client.post(url + "/retry-failed", headers=_HEADERS).status_code == 409
        cancelled = client.get(url, headers=_HEADERS).json()
        assert cancelled["status"] == "cancelled"
        assert cancelled["failed_items"] == 1
        assert cancelled["queued_items"] == 0


def test_plan_uses_saved_preference_and_summarises_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = MockFaultInjectionBackend(quota_total=2, quota_used=1)
    backend.seed_remote_asset(asset_id="a", filename="a.jpg", payload=b"match")
    backend.seed_remote_asset(asset_id="b", filename="b.jpg", payload=b"other").checksum = None
    source = tmp_path / "private-folder"
    source.mkdir()
    for name, content in [("a", b"match"), ("c", b"new"), ("d", b"unreadable")]:
        (source / f"{name}.jpg").write_bytes(content)
    original = discovery.compute_sha256_streaming

    def unreadable(path: Path) -> str:
        if path.name == "d.jpg":
            raise PermissionError("private-exception")
        return original(path)

    monkeypatch.setattr(discovery, "compute_sha256_streaming", unreadable)
    with _client(AppPaths(tmp_path / "state"), backend) as client:
        assert client.post("/api/remote/sync-index", headers=_HEADERS).is_success
        settings = {"check_remote": False}
        assert client.put("/api/settings", json=settings, headers=_HEADERS).is_success
        url = "/api/jobs/dry-run/upload"
        body = {"paths": [str(source)]}
        local = client.post(url, headers=_HEADERS, json=body).json()
        assert local["catalog_total"] is None
        assert local["remote_duplicate_count"] == 0
        checked = client.post(url, headers=_HEADERS, json={**body, "check_remote": True}).json()
        assert checked["catalog_total"] == 2 and checked["catalog_missing_hashes"] == 1
        assert checked["remote_duplicate_count"] == 1
        assert checked["unreadable_count"] == 1
        assert checked["to_transfer_count"] == 1
        rows = client.get("/api/journal", headers=_HEADERS).json()["items"]
        assert rows[0]["message"] == "Недостаточно места"
        assert rows[1]["detail"] == "Не прочитано 1"
        assert "SHA-256" in rows[2]["detail"]
        assert "private-" not in json.dumps(rows)


def test_copy_works_without_writable_journal(tmp_path: Path) -> None:
    paths = AppPaths(tmp_path / "data").ensure()
    # A directory occupying the log filename fails even with elevated rights.
    (paths.logs_dir / "journal-demo.jsonl").mkdir()
    backend = MockFaultInjectionBackend()
    backend.seed_remote_asset(
        asset_id="private-id", filename="private-photo.jpg", payload=b"mock-image",
        live_video=b"mock-video",
    )
    target = tmp_path / "private-target"
    with _client(paths, backend) as client:
        assert client.post("/api/remote/sync-index", headers=_HEADERS).is_success
        plan = client.post(
            "/api/jobs/dry-run/download", headers=_HEADERS, json={"target_dir": str(target)}
        ).json()
        assert plan["live_pairs_to_transfer"] == 1
        _run(client, plan["job_id"])
        snapshot = client.get("/api/journal", headers=_HEADERS).json()
        assert not snapshot["persisted"]
        assert "Скопировано 2 из 2" in snapshot["items"][0]["detail"]
        assert "private-" not in json.dumps(snapshot)
        assert (target / "private-photo.jpg").read_bytes() == b"mock-image"
        assert (target / "private-photo.MOV").read_bytes() == b"mock-video"
        repeated = client.post(
            "/api/jobs/dry-run/download", headers=_HEADERS, json={"target_dir": str(target)}
        ).json()
        assert repeated["live_pairs_to_transfer"] == 0
    assert not any(path.is_file() for path in paths.logs_dir.iterdir())


def test_bounded_and_throttled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = AppPaths(tmp_path).ensure()
    path = paths.logs_dir / "journal-demo.jsonl"
    path.write_text("".join(f'[1,"index",0,{i}]\n' for i in range(400)), encoding="ascii")
    journal = Journal(paths, Mock(), demo=True, recovered=0)
    monkeypatch.setattr(
        "lllarge.journal.time", SimpleNamespace(monotonic=lambda: 1, time_ns=lambda: 10**18)
    )
    bus = EventBus(observer=journal.observe)
    for i in range(14_000):
        bus.publish("item_completed", {"filename": f"private-{i}.jpg"})
        bus.publish("item_failed", {"user_message": "private-error", "http_status": 403})
    bus.publish("remote_index_synced", {"indexed": "private-text"})
    items = journal.snapshot()["items"]
    assert len(items) == 200
    assert items[0]["detail"] == "HTTP 403"
    assert items[1]["category"] == "Приложение"
    assert items[2]["detail"].endswith("399")
    assert len(path.read_bytes().splitlines()) == 200
    assert b"private-" not in path.read_bytes()
