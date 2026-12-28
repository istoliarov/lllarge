"""Concurrency, shared pauses and stage observations, without network or real media."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from lllarge.backends import photos_api
from lllarge.backends.base import ConfirmationDeferred, UploadReceipt
from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.photos_api import PhotosAPI, _registration
from lllarge.backends.request_pacer import INITIAL_GAP, MIN_GAP, RequestPacer
from lllarge.config import UserSettings
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.errors import (
    RateLimitError,
    RequestDeferred,
    ServiceUnavailableError,
    TransientNetworkError,
)


class Clock:
    now = 0.0

    def sleep(self, delay):
        self.now += delay

    def pacer(self, **kwargs):
        return RequestPacer(clock=lambda: self.now, sleep=self.sleep, **kwargs)


def test_successes_accelerate_after_a_throttle_without_idle_burst():
    clock = Clock()
    events = []
    pacer = clock.pacer(observe=lambda *event: events.append(event))

    def success():
        with pacer.request("confirm") as outcome:
            outcome.status = 200

    success()
    success()
    assert events[-1] == ("confirm", 0, 200, INITIAL_GAP)
    with pytest.raises(ServiceUnavailableError):
        with pacer.request("register"):
            clock.sleep(0.01)
            raise ServiceUnavailableError("synthetic", retry_after=30)
    assert events[-1] == ("register", pytest.approx(0.01), 503, INITIAL_GAP)
    for stage in ("reserve", "upload", "register", "confirm", "catalog"):
        with pytest.raises(RequestDeferred) as caught, pacer.request(stage):
            pytest.fail("No request before the deadline")
        assert caught.value.retry_after == pytest.approx(30)
    assert len(events) == 3
    clock.sleep(60)
    success()
    assert events[-1][-1] == 0
    success()
    assert events[-1][-1] > INITIAL_GAP
    for _ in range(160):
        success()
    assert events[-1][-1] == pytest.approx(MIN_GAP)


def test_sleeping_worker_rechecks_deadline_when_another_worker_gets_503():
    waiting, resume = threading.Event(), threading.Event()

    def sleep(delay):
        waiting.set()
        assert resume.wait(3)

    pacer = RequestPacer(clock=lambda: 1.0, sleep=sleep)

    def second_worker():
        with pytest.raises(RequestDeferred) as exc, pacer.request("upload"):
            pytest.fail("The worker should leave before starting a new request")
        assert exc.value.retry_after == 70

    with ThreadPoolExecutor(max_workers=1) as workers:
        try:
            with pytest.raises(ServiceUnavailableError), pacer.request("confirm"):
                started = workers.submit(second_worker)
                assert waiting.wait(3)
                raise ServiceUnavailableError("synthetic", retry_after=70)
        finally:
            resume.set()
        started.result(timeout=3)


def _api(pacer, handler):
    def post(url, **options):
        assert not options["allow_redirects"]
        status, body, delay = handler(urlsplit(url).path.rsplit("/", 1)[-1], options)
        response = requests.Response()
        response.status_code = status
        if delay:
            response.headers["Retry-After"] = str(delay)
        response._content = json.dumps(body).encode()
        return response

    service = {"url": "https://mock.icloud.com"}
    return PhotosAPI(
        session=SimpleNamespace(post=post), params={}, pacer=pacer,
        webservices={"photosupload": service, "ckdatabasews": service},
    )


def _upload(step, options):
    if step == "createUploadUrl":
        key, = options["json"]["assets"]
        return {"uploadUrls": {key: "https://mock.icloud.com/bytes?token=secret"}}
    if step == "bytes":
        assert options["data"].read() == b"synthetic"
        return {"singleFile": {"size": 9, "fileChecksum": "private", "receipt": "secret"}}
    assert step == "putAsset"
    return [{"cplMaster": "m", "cplAsset": "a", "response": {"status": 200}}]


@pytest.mark.parametrize("block_after", ["createUploadUrl", "bytes"])
@pytest.mark.parametrize("manual", [False, True])
def test_stop_at_each_phase_without_automatic_replay(tmp_path, block_after, manual):
    source = tmp_path / "synthetic.heic"
    source.write_bytes(b"synthetic")
    sent = []

    def post(step, options):
        sent.append(step)
        return 200, _upload(step, options), None

    pacer = Clock().pacer(
        remaining=lambda: 45 if not manual and block_after in sent else 0,
        is_paused=lambda: manual and block_after in sent,
    )
    api = _api(pacer, post)
    if manual and block_after == "bytes":
        # A manual pause lets an already streamed file finish registering.
        assert api.upload_file(source) == UploadReceipt("m", "a")
        assert sent == ["createUploadUrl", "bytes", "putAsset"]
    else:
        with pytest.raises(ConfirmationDeferred if manual else RequestDeferred) as caught:
            api.upload_file(source)
        assert sent == (["createUploadUrl", "bytes"] if block_after == "bytes"
                        else ["createUploadUrl"])
        if block_after == "bytes":
            assert caught.value.original_checksum == "private"
    assert source.read_bytes() == b"synthetic"


@pytest.mark.parametrize("status,delay", [(200, 90), (503, 10)])
def test_nested_503_exposes_only_recovery_hints_and_sanitized_stage_metrics(
    tmp_path, status, delay,
):
    source = tmp_path / "private.mov"
    source.write_bytes(b"synthetic")
    events = []

    def post(step, options):
        body = _upload(step, options)
        if step == "putAsset":
            body[0]["response"] = {"status": 503, "retryAfter": 45, "message": "secret"}
            return status, body, delay
        return 200, body, None

    api = _api(Clock().pacer(observe=lambda *args: events.append(args)), post)
    with pytest.raises(ServiceUnavailableError) as caught:
        api.upload_file(source)
    assert caught.value.receipt_hint == UploadReceipt("m", "a")
    assert caught.value.original_checksum == "private"
    assert caught.value.retry_after == max(delay, 45)
    with pytest.raises(RequestDeferred):
        api.lookup(record_names=["secret"])
    assert [(e[0], e[2]) for e in events] == [("reserve", 200), ("upload", 200), ("register", 503)]
    for sensitive in ("private", "secret"):
        assert sensitive not in str(caught.value) + str(events)


@pytest.mark.parametrize("asset", ["m", "a\n", " ", "", 12, None, "a" * 257])
def test_invalid_registration_pair_has_no_recovery_hint(asset):
    item = {"cplMaster": "m", "cplAsset": asset, "response": {"status": 429}}
    with pytest.raises(RateLimitError) as caught:
        _registration([item])
    assert not getattr(caught.value, "receipt_hint", None)


def test_record_throttle_leaves_other_records_available_and_blocks_new_catalog_calls():
    events = []

    def post(step, options):
        assert step == "lookup"
        return 200, {"records": [
            {"recordName": "ok"}, {"recordName": "absent", "serverErrorCode": "NOT_FOUND"},
            {"recordName": "later", "serverErrorCode": "THROTTLED", "retryAfter": 60},
        ]}, 120

    api = _api(Clock().pacer(observe=lambda *args: events.append(args)), post)
    records = api.lookup(record_names=["ok", "absent", "later"])
    assert records[0] == {"recordName": "ok"}
    assert records[2]["retryAfter"] == 120
    assert events == [("confirm", 0, 429, 0)]
    with pytest.raises(RequestDeferred) as caught:
        api.sync_cursor()
    assert caught.value.retry_after == 120


def test_registration_connection_loss_saves_checksum_even_when_diagnostics_fail(tmp_path):
    def post(step, options):
        if step == "putAsset":
            raise TransientNetworkError("synthetic connection loss")
        return 200, _upload(step, options), None

    def failing_observer(*args):
        raise RuntimeError("synthetic callback error")

    source = tmp_path / "synthetic.heic"
    source.write_bytes(b"synthetic")
    api = _api(Clock().pacer(observe=failing_observer), post)
    with pytest.raises(TransientNetworkError) as caught:
        api.upload_file(source)
    assert caught.value.original_checksum == "private"
    assert not getattr(caught.value, "receipt_hint", None)


async def test_engine_binds_per_task_pause_and_account_cooldown_to_photos_api(store, tmp_path):
    source = tmp_path / "source.jpg"
    source.write_bytes(b"synthetic")
    sent, stages = [], []

    def post(step, options):
        sent.append(step)
        return 200, _upload(step, options), None

    def observe(event, data):
        if event == "upload_stage":
            stages.append(data["stage"])

    api = _api(Clock().pacer(), post)
    backend = ICloudPhotosBackend(tmp_path / "mock")
    backend._api = SimpleNamespace(photos=api, requires_2fa=False, is_trusted_session=True)
    engine = TransferEngine(
        store=store, settings=UserSettings(prevent_sleep=False),
        events=EventBus(observer=observe), backend=backend,
    )
    try:
        # Pause during reservation. The task must not send the bytes or leave
        # its pause flag in the next worker's context.
        with pytest.raises(ConfirmationDeferred):
            await backend.register_upload(source, can_send=lambda: not sent)
        assert sent == ["createUploadUrl"]
        assert await backend.register_upload(source) == UploadReceipt("m", "a")
        assert stages == ["reserve", "reserve", "bytes", "register"]
        engine.defer_requests(ServiceUnavailableError("synthetic", retry_after=90))
        with pytest.raises(RequestDeferred):
            await backend.catalog_cursor()
        assert sent == ["createUploadUrl", "createUploadUrl", "bytes", "putAsset"]
    finally:
        await engine.shutdown()
        await backend.close()


@pytest.mark.parametrize("resume", ["success", "expired", "lost_reply"])
async def test_only_a_locally_blocked_registration_can_use_saved_receipt(
    tmp_path, monkeypatch, resume,
):
    clock = Clock()
    monkeypatch.setattr(photos_api, "time", SimpleNamespace(monotonic=lambda: clock.now))
    source = tmp_path / "sample.heic"
    source.write_bytes(b"synthetic")
    sent = []

    def post(step, options):
        sent.append(step)
        if step == "putAsset" and resume == "lost_reply":
            raise TransientNetworkError("synthetic timeout during registration")
        return 200, _upload(step, options), None

    api = _api(clock.pacer(), post)
    backend = ICloudPhotosBackend(tmp_path / "mock")
    backend._api = SimpleNamespace(photos=api, requires_2fa=False, is_trusted_session=True)
    backend._pacer = clock.pacer(
        remaining=lambda: 30 if "bytes" in sent and clock.now < 30 else 0,
    )
    try:
        with pytest.raises(RequestDeferred) as caught:
            await backend.register_upload(source)
        assert not caught.value.upload_uncertain
        assert sent == ["createUploadUrl", "bytes"]
        clock.sleep(310 if resume == "expired" else 31)
        if resume == "lost_reply":
            with pytest.raises(TransientNetworkError) as lost:
                await backend.register_upload(source)
            assert lost.value.upload_uncertain
        else:
            assert await backend.register_upload(source) == UploadReceipt("m", "a")
        assert not api._deferred
        rounds = 2 if resume == "expired" else 1
        assert sent == ["createUploadUrl", "bytes"] * rounds + ["putAsset"]
    finally:
        await backend.close()
