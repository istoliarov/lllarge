"""Resume an upload paused by 0.12 after upgrading and signing in again."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import UserSettings
from lllarge.db.store import SCHEMA_SQL, StateStore
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine


async def test_paused_012_upload_resumes_only_missing_files(tmp_path: Path):
    source = tmp_path / "synthetic"
    source.mkdir()
    database = tmp_path / "previous.sqlite"
    account = "synthetic@example.invalid"
    account_key = hashlib.sha256(account.encode()).hexdigest()
    job_id = "paused12"
    backend = MockFaultInjectionBackend(authenticated=False)
    backend.service_name = "icloud_photos"
    rows = [
        ("done.jpg", "completed", 0, "already-confirmed"),
        ("copy.jpg", "skipped", 0, None),
        ("accepted.mov", "retry_wait", 1, None),
        ("unknown.mov", "retry_wait", 1, None),
        ("next.jpg", "queued", 0, None),
    ]
    with closing(sqlite3.connect(database)) as old, old:
        # The two releases share the base schema. Apply only 0.12's additions.
        old.executescript(SCHEMA_SQL)
        old.executescript("""
            ALTER TABLE items ADD COLUMN companion_remote_asset_id TEXT;
            ALTER TABLE items ADD COLUMN remote_fingerprint TEXT;
            ALTER TABLE items ADD COLUMN upload_uncertain INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE remote_index ADD COLUMN live_video_size_bytes INTEGER;
            ALTER TABLE remote_index ADD COLUMN live_video_checksum TEXT;
        """)
        old.execute(
            """INSERT INTO jobs (id, direction, service, source_root, target_root,
                                 status, config_json, created_at, updated_at)
               VALUES (?, 'upload', 'icloud_photos', ?, 'icloud_photos',
                       'paused', ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (job_id, str(source), json.dumps({"account_key": account_key})),
        )
        for name, status, uncertain, remote in rows:
            payload = b"done.jpg" if name == "copy.jpg" else name.encode()
            path = source / name
            path.write_bytes(payload)
            old.execute(
                """INSERT INTO items (job_id, item_kind, primary_path, filename, total_size_bytes,
                                      sha256, status, upload_uncertain, remote_asset_id, updated_at)
                   VALUES (?, 'file', ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                (
                    job_id,
                    str(path),
                    name,
                    len(payload),
                    hashlib.sha256(payload).hexdigest(),
                    status,
                    uncertain,
                    remote,
                ),
            )
            if remote or name == "accepted.mov":
                backend.seed_remote_asset(
                    asset_id=remote or "lost-reply",
                    filename=name,
                    payload=payload,
                )

    with closing(StateStore(database)) as store:
        assert store.recover_interrupted_jobs() == 0
        assert store.get_job(job_id).completed_items == 1
        engine = TransferEngine(
            store=store,
            backend=backend,
            settings=UserSettings(prevent_sleep=False),
            events=EventBus(),
        )
        try:
            await backend.login("other@example.invalid", "synthetic")
            await backend.submit_2fa_code("123456")
            with pytest.raises(ValueError, match="аккаунт"):
                await engine.start_job(job_id)
            await backend.login(account.upper(), "synthetic")
            state = await backend.submit_2fa_code("123456")
            assert state.account_key == account_key
            assert await engine.resume_paused_auth_jobs(state.account_key) == []
            assert store.get_job(job_id).status == "paused" and not backend.upload_calls

            await engine.start_job(job_id)
            await engine.wait_job(job_id, timeout=5)
            items = {item.filename: item for item in store.list_items(job_id).items}
            assert items["done.jpg"].remote_asset_id == "already-confirmed"
            assert items["copy.jpg"].status == "skipped"
            assert items["accepted.mov"].remote_asset_id == "lost-reply"
            assert items["unknown.mov"].last_error_code == "UploadUnconfirmed"
            assert store.get_job(job_id).completed_items == 3
            assert await engine.retry_failed(job_id) == 1
            await engine.wait_job(job_id, timeout=5)
            assert store.get_job(job_id).failed_items == 1
            assert backend.upload_calls == ["next.jpg"]
        finally:
            await engine.shutdown()
