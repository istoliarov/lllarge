"""Task history, account recovery and lazy report snapshots on synthetic jobs."""

import csv
import io
import json
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.web.app import create_app

HEADERS = {"X-LLLarge-Token": "offline"}


def _create(store, status="completed", account="demo"):
    return store.create_job(
        direction="upload",
        service="mock",
        source_root="synthetic",
        target_root="mock",
        status=status,
        config={"account_key": account},
    )


def test_old_auth_task_survives_a_long_history(app_paths, store, monkeypatch):
    old = _create(store, "paused_auth")
    hidden = _create(store)
    store.close_job(hidden.id)
    for _ in range(51):
        _create(store)
    _create(store, "paused_auth", "another-account")
    app = create_app(
        paths=app_paths, store=store, backend=MockFaultInjectionBackend(), session_token="offline"
    )
    engine = app.state.ctx.engine
    start = AsyncMock()
    monkeypatch.setattr(engine, "start_job", start)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.get("/api/jobs", headers=HEADERS)
        jobs = response.json()["jobs"]
        assert len(jobs) == 53 and jobs[-1]["id"] == old.id
        assert all(job["id"] != hidden.id for job in jobs)
        assert old.id not in {j.id for j in store.list_jobs(limit=50)}
        assert client.portal.call(engine.resume_paused_auth_jobs, "demo") == [old.id]
        start.assert_awaited_once_with(old.id)


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_streamed_report_is_lazy_and_consistent(store, monkeypatch, fmt):
    job = _create(store)

    def rows(start, count):
        return [
            dict(
                job_id=job.id,
                primary_path=f"demo/{i}.jpg",
                filename=f"Фото, {i}.jpg",
                total_size_bytes=42,
                status="completed",
            )
            for i in range(start, start + count)
        ]

    store.add_items_bulk(rows(0, 1600))
    count = 0
    original = store._row_to_item

    def observe(row):
        nonlocal count
        count += 1
        return original(row)

    monkeypatch.setattr(store, "_row_to_item", observe)
    chunks = store.iter_job_report(job.id, fmt)
    header = next(chunks)
    assert count == 0
    first = next(chunks)
    assert 0 < count < 1600
    store.add_items_bulk(rows(1600, 1))
    payload = header + first + "".join(chunks)
    if fmt == "json":
        report = json.loads(payload)
        assert report["job"]["total_items"] == 1600
        items = report["items"]
        assert "pending_asset_id" not in items[0]
    else:
        items = list(csv.DictReader(io.StringIO(payload)))
    assert len(items) == 1600
    assert items[-1]["filename"] == "Фото, 1599.jpg"
    assert store.get_job(job.id).total_items == 1601


def test_report_route_primes_stream_and_skips_closed_jobs(app_paths, store, monkeypatch):
    job = _create(store)
    app = create_app(
        paths=app_paths, store=store, backend=MockFaultInjectionBackend(), session_token="offline"
    )
    monkeypatch.setattr(store, "export_job_report", lambda *a, **kw: pytest.fail("buffered report"))
    path = f"/api/jobs/{job.id}/report"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get(path).status_code == 401
        response = client.get(path, headers=HEADERS)
        assert response.json()["items"] == []
        assert "content-length" not in response.headers
        store.close_job(job.id)
        assert client.get(path, headers=HEADERS).status_code == 404
