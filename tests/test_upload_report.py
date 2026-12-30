"""Reconcile physical source files with the plan, live results and both exports."""

import csv
import io
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.models import FileTotals
from lllarge.scanner.discovery import prepare_catalog, run_upload_dry_run
from lllarge.web.app import create_app


@pytest.mark.parametrize("mode", ["pair", "still_only", "separate"])
@pytest.mark.parametrize("cloud", [False, True])
def test_scan_balance_and_exports(store, sample_iphone_archive, mode, cloud):
    root = sample_iphone_archive
    extra = root / "notes, 1.txt"
    extra.write_bytes(b"extra")
    paths = [p for p in root.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p in paths)
    sources = [root, root / "Camera Roll", extra]
    settings = UserSettings(live_photo_mode=mode)
    prepared = prepare_catalog(sources, settings) if cloud else None
    job, plan = run_upload_dry_run(
        store=store, sources=sources, service="mock", settings=settings, prepared=prepared
    )
    b = job.breakdown
    assert b.scan_recorded
    assert b.source == FileTotals(files=len(paths), bytes=total)
    assert b.reasons["system_file"] == FileTotals(files=2, bytes=8)
    assert b.reasons["excluded_format"] == FileTotals(files=1, bytes=5)
    assert b.reasons.get("still_only", FileTotals()).files == (2 if mode == "still_only" else 0)
    assert b.planned.files == plan.to_transfer_count + plan.live_pairs_to_transfer
    assert b.excluded.files + b.planned.files == len(paths)
    assert b.completed.files == 0 and b.planned == b.pending
    assert b.excluded.bytes + job.transfer_bytes == total
    assert job.transfer_bytes == plan.to_transfer_bytes
    assert sum(g.bytes for g in b.reasons.values()) == b.excluded.bytes
    extra.write_bytes(b"size changed after the scan")
    assert store.get_job(job.id).breakdown == b
    data = json.loads(store.export_job_report(job.id))
    assert data["job"]["breakdown"] == b.model_dump()
    assert len(data["items"]) == job.total_items
    assert sum(r["size_bytes"] for r in data["excluded_files"]) + job.total_bytes == total
    rows = list(csv.DictReader(io.StringIO(store.export_job_report(job.id, "csv"))))
    assert sum(int(r["total_size_bytes"]) for r in rows) == total
    assert all(None not in r for r in rows)
    assert {r["skip_reason"] for r in rows if r["status"] == "skipped"} == set(b.reasons)


def test_report_replan_retry_and_uncertain(store, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    for i in range(1, 7):
        (source / f"{i}.jpg").write_bytes(b"x" * i)
    previous, _ = run_upload_dry_run(
        store=store, sources=[source / "1.jpg"], settings=UserSettings(), service="mock"
    )
    store.update_item_status(store.list_items(previous.id).items[0].id, "completed")
    job, _ = run_upload_dry_run(
        store=store, sources=[source], settings=UserSettings(), service="mock"
    )
    ids = {it.total_size_bytes: it.id for it in store.list_items(job.id).items}
    store.update_plan_matches([("synthetic", ids[2])])
    store.update_item_status(ids[3], "completed")
    store.update_item_status(ids[4], "failed", error_code="FileNotFound")
    store.mark_upload_uncertain(ids[5])
    store.update_item_status(ids[5], "failed", error_code="UploadUnconfirmed")
    store.remember_upload_receipt(ids[6], "demo", "pending")
    store.update_item_status(ids[6], "verifying")
    job = store.get_job(job.id)
    b = job.breakdown
    assert b.reasons["already_uploaded_local"].bytes == 1
    assert b.reasons["already_in_icloud"].bytes == 2
    assert b.completed.bytes == 3
    assert b.failed.bytes == 4
    assert b.unconfirmed.bytes == 5
    assert b.pending.bytes == 6 and job.queued_bytes == 0
    assert b.planned.bytes == 18 and b.source.bytes == 21
    assert store.requeue_failed_items(job.id, [ids[4]]) == 1
    b = store.get_job(job.id).breakdown
    assert b.failed.files == 0 and b.pending.bytes == 10 and b.unconfirmed.bytes == 5
    assert b.planned.bytes == b.pending.bytes + b.completed.bytes + b.unconfirmed.bytes


def test_report_drilldown_is_local_and_authenticated(store, app_paths, tmp_path):
    folder = tmp_path / "photos"
    folder.mkdir()
    for name in ["a.txt", "b.txt", "a.jpg", "b.jpg"]:
        (folder / name).write_bytes(b"x")
    job, _ = run_upload_dry_run(
        store=store, sources=[folder], settings=UserSettings(), service="mock"
    )
    app = create_app(
        paths=app_paths, store=store, backend=MockFaultInjectionBackend(), session_token="demo"
    )
    url = f"/api/jobs/{job.id}"
    headers = {"X-LLLarge-Token": "demo"}
    with TestClient(app, base_url="http://127.0.0.1") as client:
        excluded = url + "/exclusions?reason=excluded_format"
        assert client.get(excluded).status_code == 401
        page = client.get(excluded + "&limit=1&offset=1", headers=headers).json()
        assert page["total"] == 2 and page["items"][0]["path"].endswith("b.txt")
        assert client.get(excluded + "&search=a.txt", headers=headers).json()["total"] == 1
        for tab, expected in (
            ("skips&reason=in_batch_duplicate", 1),
            ("skips&reason=already_in_icloud", 0),
            ("pending", 1),
        ):
            assert (
                client.get(url + "/items?tab=" + tab, headers=headers).json()["total"] == expected
            )
        store.update_job_status(job.id, "cancelled")
        store.close_job(job.id)
        assert client.get(excluded, headers=headers).status_code == 404
        assert store.list_exclusions(job.id, "excluded_format", "", 50, 0)["total"] == 0


def test_old_database_never_invents_an_original_folder_size(tmp_path):
    db = tmp_path / "legacy.sqlite"
    store = StateStore(db)
    job = store.create_job(
        direction="upload", service="mock", source_root="gone", target_root="mock"
    )
    store.add_items_bulk(
        [
            dict(
                job_id=job.id,
                primary_path="gone/a.jpg",
                filename="a.jpg",
                total_size_bytes=50,
                status="skipped",
                skip_reason="in_batch_duplicate",
            )
        ]
    )
    store.close()
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE scan_exclusions")
    conn.close()
    migrated = StateStore(db)
    try:
        b = migrated.get_job(job.id).breakdown
        assert b.scan_recorded is False
        assert b.excluded == b.source == FileTotals(files=1, bytes=50)
        assert b.planned.files == 0
        assert "excluded_files" not in json.loads(migrated.export_job_report(job.id))
    finally:
        migrated.close()


def test_missing_size_is_not_zero(store, tmp_path):
    note = tmp_path / "gone.txt"
    note.touch()
    selection, catalog = prepare_catalog([note], UserSettings())
    note.unlink()
    selection.exclude(note, "excluded_format")
    job, _ = run_upload_dry_run(
        store=store,
        sources=[note],
        service="mock",
        settings=UserSettings(),
        prepared=(selection, catalog),
    )
    assert job.breakdown.source.unknown_sizes == 1
    assert job.breakdown.excluded.unknown_sizes == 1
    assert json.loads(store.export_job_report(job.id))["excluded_files"][0]["size_bytes"] is None


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_large_exclusion_snapshot_survives_close(store, fmt):
    job = store.create_job(
        direction="upload",
        service="mock",
        source_root="demo",
        target_root="mock",
        status="completed",
        config={"scan_recorded": True},
    )
    exclusions = [(job.id, "excluded_format", f"demo/skipped_{i:05}.txt", i) for i in range(14000)]
    store.add_items_bulk([], exclusions=exclusions)
    stream = store.iter_job_report(job.id, fmt)
    header = next(stream)
    store.close_job(job.id)
    chunks = list(stream)
    assert len(chunks) > 2
    payload = header + "".join(chunks)
    if fmt == "json":
        data = json.loads(payload)
        assert data["job"]["breakdown"]["source"]["files"] == 14000
        assert len(data["excluded_files"]) == 14000 and data["items"] == []
    else:
        assert len(list(csv.DictReader(io.StringIO(payload)))) == 14000
