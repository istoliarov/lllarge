"""Queue boundaries, account-scoped comparison and ambiguous writes, entirely synthetic."""

import asyncio
import json
import threading

import pytest
from fastapi.testclient import TestClient

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import AppPaths, UserSettings, save_settings
from lllarge.engine.adaptive import AdaptiveLimit
from lllarge.errors import PermanentAssetError, TransientNetworkError
from lllarge.web.app import create_app

PLAN = "/api/jobs/dry-run/upload"
REPORT = "/api/remote/duplicates"


@pytest.fixture
def setup(tmp_path):
    paths = AppPaths(tmp_path / "data").ensure()
    save_settings(paths, UserSettings(warm_cloud_catalog=False, prevent_sleep=False))
    backend = MockFaultInjectionBackend(authenticated=True)
    app = create_app(
        paths=paths, backend=backend, session_token="demo", engine_kwargs={"base_backoff_sec": 0.01}
    )
    source = tmp_path / "input"
    source.mkdir()
    (source / "one.jpg").write_bytes(b"original")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.post(REPORT).status_code == 401
        client.headers["X-LLLarge-Token"] = "demo"
        yield client, backend, source, app.state.ctx


def start(setup, job_id):
    client, _, _, ctx = setup
    url = "/api/jobs/" + job_id
    client.post(url + "/start").raise_for_status()
    client.portal.call(ctx.engine.wait_job, job_id, 5)
    return client.get(url).json()


def test_fresh_cloud_beats_local_and_new_group_excludes_old_duplicates(setup):
    client, backend, source, ctx = setup
    request = {"paths": [str(source)]}
    job = client.post(PLAN, json=request).json()["job_id"]
    assert start(setup, job)["audit"]["verified"] == 1
    backend.remote_assets.clear()
    for rid in ("old1", "old2"):
        backend.seed_remote_asset(asset_id=rid, filename=rid + ".jpg", payload=b"old")
    plan = client.post(PLAN, json=request).json()
    assert plan["to_transfer_count"] == 1
    # Another device added a renaming of this original since the plan.
    backend.seed_remote_asset(asset_id="other", filename="other.jpg", payload=b"original")
    job = plan["job_id"]
    done = start(setup, job)
    assert done["audit"]["copies"] == 1
    report = client.post(REPORT, params={"job_id": job}).json()
    assert report["total"] == report["copies"] == 1
    assert sum(m["job"] for m in report["groups"][0]["members"]) == 1
    assert report["bytes"] == 8
    assert client.post(REPORT).json()["total"] == 2
    client.post("/api/jobs/" + job + "/close").raise_for_status()
    assert ctx.store.baseline(job) == set()
    assert client.post(REPORT, params={"job_id": job}).status_code == 404


@pytest.mark.parametrize("status", [409, 503])
def test_registration_lost_one_final_pass_no_replay(setup, status):
    client, backend, source, ctx = setup
    original, listing = backend.upload_file, backend.iter_remote_assets
    calls = []
    for i in range(3):
        (source / f"extra{i}.jpg").write_bytes(bytes([i]))

    async def scan():
        calls.append(len(backend.upload_calls))
        if calls[-1]:
            report = ctx.store.pending_upload_summary(backend.service_name, frozenset())
            reason = "conflict" if status == 409 else "unavailable"
            assert report["verification_reasons"] == {reason: 4}
        async for asset in listing():
            yield asset

    async def lost(*args, **kwargs):
        result = await original(*args, **kwargs)
        backend.remote_assets[result.remote_asset_id].checksum = None
        cls = PermanentAssetError if status == 409 else TransientNetworkError
        error = cls("private", http_status=status)
        error.upload_uncertain = True
        raise error

    backend.iter_remote_assets = scan
    backend.upload_file = lost
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    done = start(setup, job)
    assert done["status"] == "completed" and done["completed_items"] == 4
    assert done["audit"]["verified"] == 4
    assert all(i.audit_status == "verified" for i in ctx.store.list_items(job).items)
    assert calls == [0, 4] and len(set(backend.upload_calls)) == 4
    assert len(backend.hash_calls) == 4
    assert all(not i.upload_uncertain for i in ctx.store.list_items(job).items)
    journal = client.get("/api/journal").json()
    assert journal["full_scans"]["final"] == 1 and journal["catalog_hashed_bytes"] == 11
    assert journal["audit_checks"] == {"verified": 4, "unresolved": 0, "live_video": 0}
    assert journal["last_audit"]["verified"] == 4 and journal["last_audit"]["copies"] == 0
    assert "one.jpg" not in json.dumps(journal)


def test_unconfirmed_conflict_never_replayed_by_retry_all(setup):
    client, backend, source, ctx = setup
    attempts = []

    async def rejected(*args, **kwargs):
        attempts.append(1)
        error = PermanentAssetError("conflict", http_status=409)
        error.upload_uncertain = True
        raise error

    backend.upload_file = rejected
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    assert start(setup, job)["audit"]["unresolved"] == 1
    journal = client.get("/api/journal").json()
    assert journal["audit_checks"] == {"verified": 0, "unresolved": 1, "live_video": 0}
    assert journal["last_audit"]["unresolved"] == 1
    url = "/api/jobs/" + job + "/retry-failed"
    client.post(url).raise_for_status()
    client.portal.call(ctx.engine.wait_job, job, 5)
    assert attempts == [1]
    assert ctx.store.list_items(job).items[0].last_error_code == "UploadUnconfirmed"


def test_manual_scans_blocked_during_send_and_partial_final_resumes(setup):
    client, backend, source, ctx = setup
    entered, release = threading.Event(), threading.Event()
    original, listing = backend.upload_file, backend.iter_remote_assets

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.to_thread(release.wait, 5)
        return await original(*args, **kwargs)

    async def broken():
        async for asset in listing():
            yield asset
        raise TransientNetworkError("incomplete")

    backend.upload_file = blocked
    request = {"paths": [str(source)]}
    job = client.post(PLAN, json=request).json()["job_id"]
    backend.iter_remote_assets = broken
    client.post("/api/jobs/" + job + "/start").raise_for_status()
    try:
        assert entered.wait(5)
        for endpoint in (REPORT, "/api/remote/sync-index", PLAN):
            assert client.post(endpoint, json=request).status_code == 409
    finally:
        release.set()
    client.portal.call(ctx.engine.wait_job, job, 5)
    assert ctx.store.get_job(job).status == "paused"
    assert ctx.store.catalog_count("mock") == 0
    backend.iter_remote_assets = listing
    assert start(setup, job)["audit"]["verified"] == 1
    assert backend.upload_calls == ["one.jpg"]


def test_recheck_does_not_resend_missing_or_changed_files(setup):
    client, backend, source, ctx = setup
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    assert start(setup, job)["audit"]["verified"] == 1
    asset = next(iter(backend.remote_assets.values()))
    asset.checksum = "0" * 64
    assert start(setup, job)["audit"]["different"] == 1
    backend.remote_assets.clear()
    assert start(setup, job)["audit"]["missing"] == 1
    assert ctx.store.list_items(job).items[0].audit_status == "missing"
    assert backend.upload_calls == ["one.jpg"]


def test_pause_rechecks_remaining_files_preserving_initial_ids(setup):
    client, backend, source, ctx = setup
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    ctx.store.update_job_status(job, "paused")
    backend.seed_remote_asset(asset_id="phone", filename="two.jpg", payload=b"original")
    done = start(setup, job)
    assert done["status"] == "completed" and done["skipped_items"] == 1
    assert not done["audit"]["baseline"]
    assert not backend.upload_calls


def test_deep_groups_require_both_live_resources(setup):
    client, backend, _, _ = setup
    for rid, video in (("a", b"same"), ("b", b"diff"), ("c", b"same")):
        asset = backend.seed_remote_asset(
            asset_id=rid, filename=rid + ".heic", payload=b"photo", live_video=video
        )
        asset.checksum = None
    backend.seed_remote_asset(asset_id="x", filename="x.jpg", payload=b"alone!").checksum = None
    assert client.post(REPORT).json()["total"] == 0
    assert not backend.hash_calls
    result = client.post(REPORT + "?deep=true").json()
    assert result["total"] == 1 and result["bytes"] == 9
    assert result["groups"][0]["live"]
    assert {m["name"] for m in result["groups"][0]["members"]} == {"a.heic", "c.heic"}
    assert len(backend.hash_calls) == 3


def test_diagnostics_correlate_conflict_without_recording_identifiers(setup):
    client, _, _, ctx = setup
    for status in (503, 409):
        ctx.events.publish(
            "upload_stage",
            {
                "stage": "register",
                "http_status": status,
                "status": status,
                "seconds": 0.1,
                "starts": 2,
                "service": "photosupload",
                "windows": (7, 18, 93),
                "item_id": 23987877,
                "filename": "secret",
            },
        )
    data = client.get("/api/journal").json()
    assert data["peaks_10_60_300s"]["photosupload"] == [7, 18, 93]
    for entry in data["items"][:2]:
        assert "Файл №1" in entry["detail"] and "putAsset" in entry["message"]
    assert "23987877" not in json.dumps(data) and "secret" not in json.dumps(data)


def test_repeated_503_recovers_after_minute_and_fresh_confirmations(monkeypatch):
    monkeypatch.setattr("lllarge.engine.adaptive.memory_pressure", lambda: False)
    control = AdaptiveLimit(0)
    for t in (1, 2):
        control.reduce(t, throttled=True, http=503)
    control.sample(13)
    assert control.limit == 2
    assert control.hold_until == 62
    for now in range(23, 73, 10):
        control.confirmed(100)
        control.sample(now)
        assert control.limit == 2
    control.confirmed(100)
    control.sample(73)
    assert control.limit == 3
