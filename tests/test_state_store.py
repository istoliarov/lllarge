"""Tests for SQLite WAL StateStore: crash recovery, dedup matching, pagination, reports."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from lllarge.db.store import StateStore
from lllarge.models import RemoteAsset


def test_wal_mode_and_crash_recovery(store: StateStore) -> None:
    mode = store._conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(mode).lower() == "wal"

    job = store.create_job(
        direction="upload",
        service="mock",
        source_root="D:\\photos",
        target_root="mock",
        status="running",
    )
    store.add_items_bulk(
        [
            {
                "job_id": job.id,
                "primary_path": "D:\\photos\\a.heic",
                "filename": "a.heic",
                "total_size_bytes": 100,
                "status": "in_progress",
            },
            {
                "job_id": job.id,
                "primary_path": "D:\\photos\\b.heic",
                "filename": "b.heic",
                "total_size_bytes": 200,
                "status": "verifying",
            },
            {
                "job_id": job.id,
                "primary_path": "D:\\photos\\c.heic",
                "filename": "c.heic",
                "total_size_bytes": 300,
                "status": "completed",
            },
        ]
    )

    reset_cnt = store.recover_interrupted_jobs()
    assert reset_cnt == 2

    recovered_job = store.get_job(job.id)
    assert recovered_job is not None
    assert recovered_job.status == "paused"
    assert recovered_job.completed_items == 1
    assert recovered_job.queued_items == 2


def test_remote_index_safe_dedup_matching_and_facets(store: StateStore) -> None:
    store.upsert_remote_assets(
        "icloud_photos",
        [
            RemoteAsset(
                remote_asset_id="r1",
                filename="IMG_0001.JPG",
                size_bytes=5000,
                checksum="abc123",
                created_at="2023-05-10T14:00:00Z",
                media_type="photo",
                album="Trip",
            ),
            RemoteAsset(
                remote_asset_id="r2",
                filename="VID_0002.MOV",
                size_bytes=90000,
                checksum="def456",
                created_at="2024-01-20T10:00:00Z",
                media_type="video",
                album="Trip",
            ),
        ],
    )

    # Exact checksum match
    m1 = store.find_remote_match(
        "icloud_photos", filename="other.jpg", size_bytes=5000, checksum="abc123"
    )
    assert m1 is not None and m1.remote_asset_id == "r1"
    assert (
        store.find_remote_match(
            "icloud_photos", filename="other.jpg", size_bytes=1, checksum="abc123"
        )
        is None
    )

    # Safe filename+size+same day match
    m2 = store.find_remote_match(
        "icloud_photos",
        filename="img_0001.jpg",
        size_bytes=5000,
        captured_at="2023-05-10T18:00:00Z",
    )
    assert m2 is not None and m2.remote_asset_id == "r1"

    # Different capture day with same name/size must NOT falsely skip!
    m3 = store.find_remote_match(
        "icloud_photos",
        filename="IMG_0001.JPG",
        size_bytes=5000,
        captured_at="2021-01-01T12:00:00Z",
    )
    assert m3 is None

    facets = store.get_remote_facets("icloud_photos")
    assert facets["total"] == 2
    assert facets["videos"] == 1
    assert len(facets["years"]) == 2
    assert facets["albums"] == [{"album": "Trip", "count": 2}]

    cnt, vids = store.browse_remote_index("icloud_photos", media_type="video")
    assert cnt == 1 and vids[0].remote_asset_id == "r2"


def test_hash_cache_and_report_export(store: StateStore, tmp_path: Path) -> None:
    store.put_cached_hash("c:/a.jpg", 123, 999, "hash_v1")
    assert store.get_cached_hash("c:/a.jpg", 123, 999) == "hash_v1"
    assert store.get_cached_hash("c:/a.jpg", 123, 1000) is None

    job = store.create_job(
        direction="upload",
        service="mock",
        source_root=str(tmp_path),
        target_root="mock",
        status="completed",
    )
    store.add_items_bulk(
        [
            {
                "job_id": job.id,
                "primary_path": str(tmp_path / "ok.heic"),
                "filename": "ok.heic",
                "total_size_bytes": 1000,
                "status": "completed",
                "remote_asset_id": "rem-1",
            },
            {
                "job_id": job.id,
                "primary_path": str(tmp_path / "bad.heic"),
                "filename": "bad.heic",
                "total_size_bytes": 500,
                "status": "failed",
                "last_error_code": "PermanentAssetError",
                "last_error_user_message": "Повреждённый файл",
                "last_error_message": "Invalid HEIC",
            },
        ]
    )

    csv_text = store.export_job_report(job.id, fmt="csv")
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == 2
    assert rows[1]["status"] == "failed"

    json_data = json.loads(store.export_job_report(job.id, fmt="json"))
    assert json_data["job"]["completed_items"] == 1
    assert json_data["job"]["failed_items"] == 1

    # Requeue failed items
    requeued = store.requeue_failed_items(job.id)
    assert requeued == 1
    q = store.list_items(job.id, tab="quarantine")
    assert q.total == 0


def test_saved_registration_priority_respects_due_time(store: StateStore):
    job = store.create_job(direction="upload", service="mock", source_root="a", target_root="b")
    store.add_items_bulk(
        [
            {"job_id": job.id, "primary_path": str(i), "filename": str(i), "total_size_bytes": 9}
            for i in range(101)
        ]
    )
    first = store.get_next_runnable_item(job.id)
    store.update_item_status(
        first.id,
        "retry_wait",
        error_code="RegistrationDeferred",
        next_retry_at="2999-01-01T00:00:00+00:00",
    )
    assert store.get_next_runnable_item(job.id).id != first.id
    store.update_item_status(first.id, "retry_wait", next_retry_at="2000-01-01T00:00:00+00:00")
    assert store.get_next_runnable_item(job.id).id == first.id


def test_due_retries_run_after_receipts_before_new_work(store: StateStore):
    job = store.create_job(direction="upload", service="mock", source_root="a", target_root="b")
    store.add_items_bulk(
        [
            {"job_id": job.id, "primary_path": str(i), "filename": str(i), "total_size_bytes": 9}
            for i in range(105)
        ]
    )
    items = []
    for _ in range(5):
        item = store.get_next_runnable_item(job.id)
        items.append(item.id)
        store.update_item_status(item.id, "in_progress")
    codes = ["ServiceUnavailableError", "RequestDeferred", "RegistrationDeferred"]
    for i, code in enumerate(codes):
        store.update_item_status(
            items[i],
            "retry_wait",
            error_code=code,
            next_retry_at=f"2000-01-0{i + 1}T00:00:00+00:00",
        )
    store.remember_upload_receipt(items[3], "master", "asset")
    store.update_item_status(items[3], "queued")
    store.update_item_status(items[4], "retry_wait", next_retry_at="2999-01-01T00:00:00+00:00")
    for i in (2, 3, 0, 1):
        probe = store.get_next_runnable_item(job.id, probing=True)
        if i == 0:
            assert probe.filename == "5"
        else:
            assert probe.id == items[i]
        first = store.get_next_runnable_item(job.id)
        assert first.id == items[i]
        store.update_item_status(first.id, "in_progress")
    assert store.get_next_runnable_item(job.id).filename == "5"


def test_eta_counts_only_pending_transfers(store: StateStore):
    job = store.create_job(
        direction="upload",
        service="mock",
        source_root="demo",
        target_root="mock",
        status="running",
    )
    store.add_items_bulk(
        [
            {
                "job_id": job.id,
                "primary_path": name,
                "filename": name,
                "status": status,
                "total_size_bytes": size,
            }
            for name, status, size in [
                ("done.jpg", "completed", 1000),
                ("bad.jpg", "failed", 500),
                ("duplicate.jpg", "skipped", 70),
                ("retry.jpg", "retry_wait", 30),
                ("later.jpg", "queued", 50),
                ("active.jpg", "in_progress", 80),
            ]
        ]
    )
    assert store.get_job(job.id).queued_bytes == 160
    active = store.list_items(job.id, status="in_progress").items[0]
    store.remember_upload_receipt(active.id, "master", "asset")
    assert store.list_jobs()[0].queued_bytes == 80
    store.requeue_failed_items(job.id)
    assert store.get_job(job.id).queued_bytes == 580


def test_closed_upload_still_requires_verification_after_a_lost_response(store: StateStore):
    def plan():
        job = store.create_job(
            direction="upload",
            service="mock",
            source_root="demo",
            target_root="mock",
            status="ready",
        )
        store.add_items_bulk(
            [
                {
                    "job_id": job.id,
                    "primary_path": "sample.jpg",
                    "filename": "sample.jpg",
                    "total_size_bytes": 1,
                    "sha256": "a" * 64,
                }
            ]
        )
        return job.id

    first = plan()
    store.mark_upload_uncertain(store.get_next_runnable_item(first).id)
    store.update_job_status(first, "cancelled")
    store.close_job(first)
    assert store.get_job(first) is None
    second = plan()
    store.inherit_upload_checks(second)
    assert store.get_next_runnable_item(second).upload_uncertain


def test_upgrade_existing_queue_is_idempotent(tmp_path: Path):
    import sqlite3

    from lllarge.db.store import SCHEMA_SQL

    path = tmp_path / "previous.sqlite"
    connection = sqlite3.connect(path)
    with connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute("DROP TABLE transfer_throttles")
        assert "remote_fingerprint" not in {
            row[1] for row in connection.execute("PRAGMA table_info(items)")
        }
        connection.execute("""
            INSERT INTO jobs (id, direction, service, source_root, target_root,
                              status, config_json, created_at, updated_at)
            VALUES ('test', 'upload', 'mock', 'synthetic', 'mock',
                    'paused', '{}', '2025-01-01', '2025-01-01')
        """)
    connection.close()
    for _ in range(2):
        db = StateStore(path)
        try:
            assert db.get_job("test").status == "paused"
            assert [j.id for j in db.list_jobs()] == ["test"]
            assert "closed_at" in {r[1] for r in db._conn.execute("PRAGMA table_info(jobs)")}
            assert db.throttle_until("mock") == 0
            assert {"remote_fingerprint", "companion_remote_asset_id", "upload_uncertain"} <= {
                row[1] for row in db._conn.execute("PRAGMA table_info(items)")
            }
            assert {"live_video_size_bytes", "live_video_checksum"} <= {
                row[1] for row in db._conn.execute("PRAGMA table_info(remote_index)")
            }
        finally:
            db.close()
