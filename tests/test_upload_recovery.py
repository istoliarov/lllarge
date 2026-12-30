"""Follow each stage of a synthetic upload through the real Photos serializer."""

import hashlib
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from lllarge.backends import confirmations
from lllarge.backends.base import UploadReceipt
from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.photos_api import PhotosAPI
from lllarge.backends.request_pacer import RequestPacer
from lllarge.config import UserSettings
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.errors import RequestDeferred, ServiceUnavailableError
from lllarge.journal import Journal
from lllarge.scanner.discovery import run_upload_dry_run

_DATA = b"synthetic"
_ZONE = {"zoneName": "PrimarySync"}


class Wire(requests.adapters.BaseAdapter):
    def __init__(self):
        self.steps = []
        self.register = {"status": 503, "retryAfter": 5}
        self.with_ids = True
        self.content = _DATA
        self.missing = False
        self.http_status = 200
        self.html = False
        self.fingerprint = "opaque"

    def records(self):
        resource = {
            "size": len(_DATA),
            "fileChecksum": self.fingerprint,
            "downloadURL": "https://mock.icloud.com/original",
        }
        return [
            {
                "recordName": "a",
                "recordType": "CPLAsset",
                "fields": {
                    "masterRef": {"value": {"recordName": "m"}},
                },
            },
            {
                "recordName": "m",
                "recordType": "CPLMaster",
                "fields": {
                    "filenameEnc": {"type": "STRING", "value": "example.mov"},
                    "resOriginalRes": {"value": resource},
                },
            },
        ]

    def send(self, request, **kwargs):
        step = urlsplit(request.url).path.rsplit("/", 1)[-1]
        self.steps.append(step)
        response = requests.Response()
        response.status_code = 200
        if step == "createUploadUrl":
            (key,) = json.loads(request.body)["assets"]
            body = {"uploadUrls": {key: "https://mock.icloud.com/bytes"}}
        elif step == "bytes":
            assert request.body.read() == _DATA
            body = {"singleFile": {"size": len(_DATA), "fileChecksum": "opaque"}}
        elif step == "putAsset":
            response.status_code = self.http_status
            if self.html:
                response.headers["Content-Type"] = "text/html; secret=private"
                response.headers["Retry-After"] = "5"
                response._content = b"<html>secret</html>"
                return response
            item = {"response": self.register}
            if self.with_ids:
                item.update(cplMaster="m", cplAsset="a")
            body = [item]
        elif step == "lookup":
            assert {r["recordName"] for r in json.loads(request.body)["records"]} == {"a", "m"}
            body = {"records": [] if self.missing else self.records()}
        elif step == "list":
            body = {"zones": [{"zoneID": _ZONE, "syncToken": "before"}]}
        elif step == "zone":
            assert json.loads(request.body)["zones"][0]["syncToken"] == "before"
            body = {
                "zones": [
                    {
                        "zoneID": _ZONE,
                        "syncToken": "after",
                        "moreComing": True,
                        "records": self.records(),
                    }
                ]
            }
        elif step == "original":
            response._content = self.content
            response._content_consumed = True
            return response
        elif step == "batch":
            body = {"batch": [{"records": [{"fields": {"itemCount": {"value": 0}}}]}]}
        elif step == "query":
            body = {"records": []}
        else:
            pytest.fail(f"Unexpected synthetic request {step}")
        response._content = json.dumps(body).encode()
        return response

    def close(self):
        pass


@pytest.fixture
def wire(tmp_path):
    source = tmp_path / "example.mov"
    source.write_bytes(_DATA)
    with requests.Session() as session:
        session.trust_env = False
        session.adapters.clear()
        adapter = Wire()
        session.mount("https://", adapter)
        url = {"url": "https://mock.icloud.com"}
        photos = PhotosAPI(
            session=session,
            webservices={"photosupload": url, "ckdatabasews": url},
            params={},
        )
        backend = ICloudPhotosBackend(tmp_path / "fake")
        backend._api = SimpleNamespace(photos=photos, is_trusted_session=True, requires_2fa=False)
        clock = [0.0]
        backend._pacer = RequestPacer(
            clock=lambda: clock[0],
            sleep=lambda delay: clock.__setitem__(0, clock[0] + delay),
        )
        yield source, backend, adapter, clock
        assert source.read_bytes() == _DATA


@pytest.mark.parametrize(
    "case",
    [
        "reply",
        "http",
        "missing",
        "wrong",
        "no_ids",
        "expired",
        "checksum",
        "checksum_miss",
    ],
)
async def test_scheduler_checks_only_hinted_original_after_503(wire, case, store, app_paths):
    source, backend, transport, clock = wire
    transport.register["retryAfter"] = 0.02
    transport.http_status = 503 if case == "http" else 200
    checksum = case.startswith("checksum")
    transport.with_ids = case != "no_ids" and not checksum
    if checksum:
        assert await backend.catalog_cursor() == "before"
        transport.steps.clear()
    if case == "checksum_miss":
        transport.fingerprint = "other"
    transport.missing = case == "missing"
    if case == "wrong":
        transport.content = b"different"
    settings = UserSettings(prevent_sleep=False)
    job, _ = run_upload_dry_run(
        store=store,
        sources=[source],
        service=backend.service_name,
        settings=settings,
    )
    journal = Journal(app_paths, store, demo=True, recovered=0)
    audits = []

    async def audit(job, final, stop):
        audits.append(final)
        return False

    def observe(event, data):
        journal.observe(event, data)
        if event == "network_offline":
            # Advance only the fake transport clock. The scheduler still enforces backoff.
            clock[0] += 6
            if case == "expired":
                backend._reconciliation.clear_hints()

    engine = TransferEngine(
        store=store,
        backend=backend,
        settings=settings,
        events=EventBus(observer=observe),
        base_backoff_sec=0,
    )
    engine.audit = audit
    await engine.start_job(job.id)
    await engine.wait_job(job.id, timeout=3)
    (item,) = store.list_items(job.id).items
    matched = case in ("reply", "http", "checksum")
    checked = case not in ("no_ids", "expired")
    expected = ["createUploadUrl", "bytes", "putAsset"]
    if checked:
        expected.append("zone" if checksum else "lookup")
        if case not in ("missing", "checksum_miss"):
            expected.append("original")
    assert transport.steps == expected
    assert audits == [False, True]
    assert item.status == ("completed" if matched else "verifying")
    assert item.upload_uncertain != matched
    assert item.remote_asset_id == ("a" if matched else None)
    stats = journal.snapshot()
    assert stats["retried_bytes"] == 0
    assert stats["registration_checks"] == {
        "scheduled": int(case != "no_ids"),
        "verified": int(matched),
        "unresolved": int(not matched and case != "no_ids"),
    }
    assert stats["registration_503"]["pair" if transport.with_ids else "missing"] == 1
    assert sum(stats["registration_503"].values()) == 1
    assert "example.mov" not in json.dumps(stats)


@pytest.mark.parametrize("ids", [False, True])
async def test_uncertain_fast_recovery_uses_bytes_not_receipt(wire, ids):
    source, backend, transport, clock = wire
    transport.with_ids = ids
    events = []
    backend.configure_requests(lambda: 0, lambda *args: events.append(args))
    if not ids:
        assert await backend.catalog_cursor() == "before"
    with pytest.raises(ServiceUnavailableError) as error:
        await backend.register_upload(source)
    assert error.value.upload_uncertain
    clock[0] += 6
    digest = hashlib.sha256(_DATA).hexdigest()
    found = await backend.find_uploaded_file(source.name, len(_DATA), digest)
    assert found == "a"
    assert transport.steps[-2:] == ["lookup" if ids else "zone", "original"]
    assert transport.steps.count("bytes") == 1 and "batch" not in transport.steps
    assert [e[0] for e in events[-2:]] == ["reconcile", "reconcile"]
    assert [e[2].status for e in events if e[0] == "register"] == [503]
    assert sum(e[0] == "registration_checksum_hint" for e in events) == int(not ids)
    assert set(p.name for p in source.parent.iterdir()) == {"example.mov", "fake"}


@pytest.mark.parametrize("case", ["match", "wrong_hash", "different_token", "no_cursor", "paused"])
async def test_non_json_registration_uses_bounded_read_only_check(
    wire,
    case,
    store,
    app_paths,
):
    source, backend, transport, clock = wire
    transport.http_status = 503
    transport.html = True
    if case == "wrong_hash":
        transport.content = b"different"
    if case == "different_token":
        transport.fingerprint = "other"
    if case != "no_cursor":
        assert await backend.catalog_cursor() == "before"
    journal = Journal(app_paths, store, demo=True, recovered=0)
    engine = TransferEngine(
        store=store,
        backend=backend,
        settings=UserSettings(prevent_sleep=False),
        events=EventBus(observer=journal.observe),
    )
    try:
        with pytest.raises(ServiceUnavailableError) as caught:
            await backend.register_upload(source)
        assert caught.value.retry_after == 5
        assert caught.value.registration_check_available == (case != "no_cursor")
        assert caught.value.upload_uncertain
        if case != "no_cursor":
            with pytest.raises(RequestDeferred):
                await backend.check_registration(
                    source.name,
                    len(_DATA),
                    "a",
                    can_poll=lambda: True,
                )
        clock[0] += 5
        found = await backend.check_registration(
            source.name,
            len(_DATA),
            hashlib.sha256(_DATA).hexdigest(),
            can_poll=lambda: case != "paused",
        )
        assert found == ("a" if case == "match" else None)
        assert transport.steps.count("zone") == int(case not in ("no_cursor", "paused"))
        assert transport.steps.count("original") == int(case in ("match", "wrong_hash"))
        assert transport.steps.count("putAsset") == transport.steps.count("bytes") == 1
        assert not set(transport.steps) & {"batch", "query", "lookup"}
        report = journal.snapshot()
        assert report["photosupload_503"] == [
            {
                "stage": "register",
                "kind": "html",
                "count": 1,
                "min_bytes": 19,
                "max_bytes": 19,
            }
        ]
        assert report["checksum_hints"] == int(case != "no_cursor")
        assert "HTML · 19 Б" in report["items"][0]["detail"]
        assert not any(k in json.dumps(report) for k in ("opaque", "secret", "private"))
    finally:
        await engine.shutdown()
        await backend.close()


@pytest.mark.parametrize("missing", [False, True])
async def test_wrong_or_absent_hint_requires_safe_fallback(wire, missing):
    source, backend, transport, clock = wire
    transport.missing = missing
    transport.content = b"different"
    with pytest.raises(ServiceUnavailableError):
        await backend.register_upload(source)
    clock[0] += 6
    digest = hashlib.sha256(_DATA).hexdigest()
    assert await backend.find_uploaded_file(source.name, len(_DATA), digest) is None
    assert "batch" in transport.steps and transport.steps.count("bytes") == 1


async def test_locally_deferred_registration_resumes_without_resending_body(wire):
    source, backend, transport, clock = wire
    stop = True
    backend.configure_requests(
        lambda: 10 if stop and "bytes" in transport.steps else 0,
        lambda *_: None,
    )
    with pytest.raises(RequestDeferred) as error:
        await backend.register_upload(source)
    assert not error.value.upload_uncertain
    assert transport.steps == ["createUploadUrl", "bytes"]
    stop = False
    clock[0] += 11
    transport.register = {"status": 200}
    assert await backend.register_upload(source) == UploadReceipt("m", "a")
    assert transport.steps == ["createUploadUrl", "bytes", "putAsset"]


async def test_registration_response_loss_after_defer_does_not_replay(wire):
    source, backend, transport, clock = wire
    backend.configure_requests(
        lambda: 10 if "bytes" in transport.steps and clock[0] < 10 else 0,
        lambda *_: None,
    )
    with pytest.raises(RequestDeferred):
        await backend.register_upload(source)
    clock[0] += 11
    with pytest.raises(ServiceUnavailableError) as error:
        await backend.register_upload(source)
    assert error.value.upload_uncertain and not backend._api.photos._deferred
    clock[0] += 6
    digest = hashlib.sha256(_DATA).hexdigest()
    assert await backend.find_uploaded_file(source.name, len(_DATA), digest) == "a"
    assert transport.steps == ["createUploadUrl", "bytes", "putAsset", "lookup", "original"]


async def test_fresh_backend_recovery_shares_engine_cooldown(wire):
    source, backend, transport, _ = wire
    backend.configure_requests(lambda: 60, lambda *_: None)
    with pytest.raises(RequestDeferred):
        digest = hashlib.sha256(_DATA).hexdigest()
        await backend.find_uploaded_file(source.name, len(_DATA), digest)
    assert not transport.steps


def test_first_lookup_delay_learns_only_from_first_attempts():
    tracker = confirmations.UploadConfirmations()
    assert tracker._initial_delay == 0
    for _ in range(20):
        tracker._learn_delay(4, 3)
    assert tracker._initial_delay == confirmations.UPLOAD_HYDRATION_INTERVAL
    tracker._learn_delay(0, 0)
    assert tracker._initial_delay == confirmations.UPLOAD_HYDRATION_INTERVAL
    for _ in range(40):
        tracker._learn_delay(4, 0)
    assert tracker._initial_delay == 0
