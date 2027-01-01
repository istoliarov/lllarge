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


def test_fresh_cloud_beats_local_and_new_group_excludes_old_duplicates(setup, confirm_removal):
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
    confirm_removal(client, "/api/jobs/" + job).raise_for_status()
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


def test_unconfirmed_conflict_never_replayed_by_retry_all(setup, monkeypatch):
    monkeypatch.setattr("lllarge.web.audit.UploadAudit.checkpoints", ())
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


@pytest.mark.parametrize("case", ["missing", "present", "late_retry", "uncertain"])
def test_retry_while_resuming_uses_same_fresh_catalog(setup, monkeypatch, case):
    client, backend, source, ctx = setup
    monkeypatch.setattr("lllarge.web.audit.UploadAudit.checkpoints", ())
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    url = "/api/jobs/" + job
    item = ctx.store.get_next_runnable_item(job)
    ctx.store.update_item_status(
        item.id, "failed", retry_count=10, error_code="ServiceUnavailableError"
    )
    ctx.store.update_job_status(job, "paused")
    if case == "uncertain":
        ctx.store.mark_upload_uncertain(item.id)
    if case in {"present", "late_retry"}:
        backend.seed_remote_asset(asset_id="phone", filename="two.jpg", payload=b"original")

    entered, release = threading.Event(), threading.Event()
    listing, apply_matches = backend.iter_remote_assets, ctx.store.update_plan_matches
    scans = []

    async def catalog():
        scans.append(len(backend.upload_calls))
        if case != "late_retry":
            entered.set()
            await asyncio.to_thread(release.wait, 5)
        async for asset in listing():
            yield asset

    def finish_plan(changes):
        # Simulate a click after the local worker has already read the failed row.
        if case == "late_retry":
            entered.set()
            release.wait(5)
        apply_matches(changes)

    backend.iter_remote_assets = catalog
    monkeypatch.setattr(ctx.store, "update_plan_matches", finish_plan)
    client.post(url + "/start").raise_for_status()
    try:
        assert entered.wait(5)
        assert client.get(url).json()["runtime"]["audit_phase"] == "prepare"
        assert client.post(url + "/retry-failed").json() == {"requeued": 1}
        assert client.post(url + "/retry-failed").json() == {"requeued": 0}
        retry = ctx.store.get_item(item.id)
        assert retry.retry_count == 0 and retry.upload_uncertain == (case == "uncertain")
        assert backend.upload_calls == []
    finally:
        release.set()
    client.portal.call(ctx.engine.wait_job, job, 5)
    result = ctx.store.get_item(item.id)
    assert ctx.store.get_job(job).status == "completed"
    assert backend.upload_calls == (["one.jpg"] if case == "missing" else [])
    assert scans == [0, len(backend.upload_calls)]
    if case == "uncertain":
        assert result.status == "failed" and result.last_error_code == "UploadUnconfirmed"
    else:
        assert result.status == ("completed" if case == "missing" else "skipped")


@pytest.mark.parametrize("slots", [1, 3])
def test_active_retry_takes_next_free_slot(setup, slots):
    client, backend, source, ctx = setup
    ctx.engine.settings.concurrency = slots
    request = {"paths": [str(source)]}
    other = client.post(PLAN, json=request).json()["job_id"]
    untouched = ctx.store.get_next_runnable_item(other)
    ctx.store.update_item_status(untouched.id, "failed")
    for name in ("two.jpg", "three.jpg"):
        (source / name).write_bytes(name.encode())
    job = client.post(PLAN, json=request).json()["job_id"]
    first, second, last = sorted(ctx.store.list_items(job).items, key=lambda row: row.id)
    ctx.store.update_item_status(last.id, "failed", retry_count=10)
    entered, release = threading.Event(), threading.Event()
    upload = backend.upload_file
    retry_started = threading.Event()

    async def blocked(path, *args, **kwargs):
        if path.name == last.filename:
            retry_started.set()
        entered.set()
        await asyncio.to_thread(release.wait, 5)
        return await upload(path, *args, **kwargs)

    backend.upload_file = blocked
    url = "/api/jobs/" + job
    client.post(url + "/start").raise_for_status()
    try:
        assert entered.wait(5)
        assert client.post(f"/api/jobs/{other}/retry-failed").status_code == 409
        assert ctx.store.get_item(untouched.id).status == "failed"
        response = client.post(url + "/retry-failed", json={"item_ids": [last.id, first.id]})
        assert response.json() == {"requeued": 1}
        assert ctx.store.get_item(first.id).status == "in_progress"
        if slots == 1:
            assert ctx.store.get_next_runnable_item(job).id == last.id
        else:
            assert retry_started.wait(3)
    finally:
        release.set()
    client.portal.call(ctx.engine.wait_job, job, 5)
    if slots == 1:
        assert backend.upload_calls == [first.filename, last.filename, second.filename]
    else:
        assert sorted(backend.upload_calls) == ["one.jpg", "three.jpg", "two.jpg"]
    assert ctx.store.get_job(job).audit["verified"] == 3


@pytest.mark.parametrize("manual", [False, True])
def test_retry_cannot_add_work_during_final_or_read_only_review(setup, manual):
    client, backend, source, ctx = setup
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    url = "/api/jobs/" + job
    item = ctx.store.get_next_runnable_item(job)
    ctx.store.update_item_status(item.id, "failed")
    if manual:
        ctx.store.update_job_status(job, "completed")
    entered, release = threading.Event(), threading.Event()
    listing = backend.iter_remote_assets

    async def blocked():
        entered.set()
        await asyncio.to_thread(release.wait, 5)
        async for asset in listing():
            yield asset

    backend.iter_remote_assets = blocked
    client.post(url + "/start").raise_for_status()
    try:
        assert entered.wait(5)
        runtime = client.get(url).json()["runtime"]
        assert runtime["audit_phase"] == "final" and runtime["review_only"] == manual
        assert client.post(url + "/retry-failed").status_code == 409
    finally:
        release.set()
    client.portal.call(ctx.engine.wait_job, job, 5)
    assert ctx.store.get_item(item.id).status == "failed"
    assert not backend.upload_calls
    assert client.post(url + "/retry-failed").json() == {"requeued": 1}
    client.portal.call(ctx.engine.wait_job, job, 5)
    assert backend.upload_calls == ["one.jpg"]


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


@pytest.mark.parametrize("appears", [1, 2, 3, None])
def test_scheduled_review_never_sends_an_uncertain_upload_again(setup, monkeypatch, appears):
    client, backend, source, ctx = setup
    deadlines = []
    sends = []

    async def lost(*args, **kwargs):
        sends.append(1)
        error = PermanentAssetError("lost", http_status=409)
        error.upload_uncertain = True
        raise error

    async def advance(self, job_id, deadline, stop):
        deadlines.append(deadline)
        if len(deadlines) == appears:
            backend.seed_remote_asset(asset_id="late", filename="copy.jpg", payload=b"original")

    monkeypatch.setattr("lllarge.web.audit.UploadAudit._wait", advance)
    backend.upload_file = lost
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    result = start(setup, job)
    assert result["status"] == "completed"
    initial = ctx.store.review_state(job)["started"]
    assert [d - initial for d in deadlines] == [300, 900, 1800][: (appears or 3)]
    assert result["completed_items"] == int(appears is not None)
    assert result["audit"]["unresolved"] == int(appears is None)
    assert sends == [1]


@pytest.mark.parametrize(
    "case", ["safe", "permanent", "partial", "still_offline", "changed", "other_device"]
)
def test_one_extra_attempt_only_for_proven_unsent_uploads(setup, case):
    client, backend, source, ctx = setup
    ctx.engine.max_retries = 1
    send = backend.upload_file
    calls = []

    async def outage(path, *, on_progress):
        calls.append(1)
        if len(calls) == 2 and case == "safe":
            return await send(path, on_progress=on_progress)
        if case == "partial":
            on_progress(3, 8)
        if case == "changed":
            path.write_bytes(b"modified")
        if case == "other_device":
            backend.seed_remote_asset(asset_id="phone", filename="two.jpg", payload=b"original")
        if case == "permanent":
            raise PermanentAssetError("rejected")
        raise TransientNetworkError("before registration")

    backend.upload_file = outage
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    done = start(setup, job)
    assert done["status"] == "completed"
    eligible = case in ("safe", "still_offline")
    assert len(calls) == 1 + eligible
    assert done["audit"]["recovery_attempted"] == int(eligible)
    assert done["completed_items"] == int(case in ("safe", "other_device"))
    if case == "still_offline":
        assert start(setup, job)["failed_items"] == 1
        assert len(calls) == 2


def test_deep_check_reads_only_job_originals_and_reports_changed_bytes(setup):
    client, backend, source, ctx = setup
    backend.seed_remote_asset(asset_id="other", filename="other.jpg", payload=b"unrelated")
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    url = "/api/jobs/" + job
    assert client.post(url + "/start?deep=true").status_code == 409
    assert start(setup, job)["audit"]["verified"] == 1
    rid = ctx.store.list_items(job).items[0].remote_asset_id
    # Do not trust even a well-formed cached hash during an explicit full check.
    backend.remote_payloads[rid] = b"modified"
    client.post(url + "/start?deep=true").raise_for_status()
    client.portal.call(ctx.engine.wait_job, job, 5)
    assert backend.hash_calls == [(rid, False)]
    assert client.get(url).json()["audit"]["different"] == 1
    rows = client.get(url + "/items?tab=queue&reason=review").json()
    assert rows["total"] == 1 and rows["items"][0]["audit_status"] == "different"
    assert backend.upload_calls == ["one.jpg"]
    assert (source / "one.jpg").read_bytes() == b"original"


def test_pause_during_index_wait_keeps_deadline_and_prevents_replay(setup, monkeypatch):
    client, backend, source, ctx = setup
    waiting = threading.Event()
    original = backend.upload_file
    deadlines = []

    async def delayed(*args, **kwargs):
        result = await original(*args, **kwargs)
        backend.remote_assets.clear()
        return result

    async def wait(self, job_id, deadline, stop):
        deadlines.append(deadline)
        waiting.set()
        if len(deadlines) == 1:
            await stop.wait()

    backend.upload_file = delayed
    monkeypatch.setattr("lllarge.web.audit.UploadAudit._wait", wait)
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    url = "/api/jobs/" + job
    client.post(url + "/start").raise_for_status()
    assert waiting.wait(3)
    assert client.post(url + "/pause").json()["status"] == "paused"
    done = start(setup, job)
    assert deadlines[0] == deadlines[1] and len(deadlines) == 4
    assert done["audit"]["missing"] == 1
    assert backend.upload_calls == ["one.jpg"]


def test_removal_requires_exact_word_delay_and_current_job(setup, monkeypatch):
    client, backend, source, ctx = setup
    now = 1.0
    monkeypatch.setattr("lllarge.web.routes.jobs.monotonic", lambda: now)
    job = client.post(PLAN, json={"paths": [str(source)]}).json()["job_id"]
    start(setup, job)
    url = "/api/jobs/" + job + "/close"
    other = ctx.store.create_job(
        direction="upload", service="mock", source_root="a", target_root="b", status="cancelled"
    )
    assert client.post(url).status_code == 409
    for word in ("", "delete", "DELETE ", "Удалить"):
        assert client.post(url + "/prepare", json={"word": word}).status_code == 400
    first = client.post(url + "/prepare", json={"word": "DELETE"}).json()
    now += 121
    assert client.post(url, json=first).status_code == 409
    second = client.post(url + "/prepare", json={"word": "УДАЛИТЬ"}).json()
    now += 4.99
    assert client.post(url, json=second).status_code == 409
    now += 0.02
    assert client.post("/api/jobs/" + other.id + "/close", json=second).status_code == 409
    assert client.post(url, json=first).status_code == 409
    assert client.post(url, json=second).is_success
    assert client.post(url, json=second).status_code == 404
    assert (source / "one.jpg").read_bytes() == b"original"
    assert list(backend.remote_payloads.values()) == [b"original"]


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
