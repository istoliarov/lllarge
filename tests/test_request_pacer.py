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
from lllarge.engine.adaptive import AdaptiveLimit
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.errors import (
    RateLimitError,
    RequestDeferred,
    ServiceUnavailableError,
    TransientNetworkError,
)
from lllarge.journal import Journal


class Clock:
    now = 0.0

    def sleep(self, delay):
        self.now += delay

    def pacer(self, **kwargs):
        return RequestPacer(clock=lambda: self.now, sleep=self.sleep, **kwargs)


def test_control_spacing_leaves_streams_and_lookups_independent():
    clock = Clock()
    pacer = clock.pacer()
    timeline = []
    for stage in ("reserve", "upload", "confirm", "register", "reserve"):
        with pacer.request(stage) as outcome:
            outcome.status = 200
            timeline.append((clock.now, outcome.starts))
    assert timeline == [(0, 1), (0.02, 1), (0.04, 1), (0.5, 2), (1, 2)]
    clock.sleep(20)
    for _ in range(2):
        with pacer.request("register") as outcome:
            outcome.status = 200
    assert clock.now == 21.5


def _refused(clock, pacer, delay=5):
    with pytest.raises(ServiceUnavailableError), pacer.request("reserve") as outcome:
        raise ServiceUnavailableError("synthetic", retry_after=delay)
    clock.sleep(delay)
    return outcome


def _burst(clock, pacer):
    assert _refused(clock, pacer).gap_ms == 500
    assert _refused(clock, pacer).gap_ms == 1000


def test_isolated_503_keeps_pace_but_enforces_full_pause():
    clock = Clock()
    pacer = clock.pacer()
    with pytest.raises(ServiceUnavailableError), pacer.request("register") as failed:
        raise ServiceUnavailableError("synthetic", retry_after=75)
    assert failed.start_gap_ms == failed.gap_ms == 500
    clock.sleep(74)
    for stage in ("reserve", "register", "upload", "confirm"):
        with pytest.raises(RequestDeferred) as pending, pacer.request(stage):
            pytest.fail("New requests must respect Retry-After")
        assert pending.value.retry_after == 1
    clock.sleep(1)
    assert _refused(clock, pacer).gap_ms == 500
    assert _refused(clock, pacer).gap_ms == 1000
    clock.sleep(61)
    assert _refused(clock, pacer).gap_ms == 1000


def _sample(clock, pacer, size=1024, spacing=0):
    """Four successful reserve/register pairs over at least twenty seconds."""
    for n in range(8):
        if n == 4:
            clock.sleep(20)
        if n % 2 == 0:
            started = clock.now
        with pacer.request("register" if n % 2 else "reserve") as result:
            result.status = 200
        if n % 2 and size:
            pacer.confirmed(size, started)
        if n < 7:
            clock.sleep(spacing)
    return result


def test_sender_trial_blocks_pace_changes_and_releases_on_completion(monkeypatch):
    monkeypatch.setattr("lllarge.engine.adaptive.memory_pressure", lambda: False)
    clock = Clock()
    pacer = clock.pacer()
    _burst(clock, pacer)
    control = AdaptiveLimit(clock.now, probes=pacer)
    for _ in range(6):
        clock.sleep(10)
        control.confirmed(100)
        control.sample(clock.now)
    assert control.limit == 3
    trial_start = clock.now
    # Enough successful requests to accelerate, but the third slot owns the trial.
    for _ in range(3):
        assert _sample(clock, pacer).gap_ms == 1000
        for _ in range(3):
            control.confirmed(200, started_at=trial_start)
        control.sample(clock.now)
    assert control.limit == 3 and not pacer._parallel_probe
    assert _sample(clock, pacer).gap_ms == 750


@pytest.mark.parametrize("method", ["pause", "manual", "outage"])
async def test_engine_releases_probe_when_interrupted(method, store, tmp_path, monkeypatch):
    monkeypatch.setattr("lllarge.engine.adaptive.memory_pressure", lambda: False)
    backend = ICloudPhotosBackend(tmp_path / "fake")
    clock = Clock()
    backend._pacer = clock.pacer()
    engine = TransferEngine(
        store=store,
        backend=backend,
        settings=UserSettings(prevent_sleep=False),
        events=EventBus(),
    )
    try:
        engine._adaptive = engine._new_adaptive(clock.now)
        engine._upload_jobs.add("synthetic")
        engine._measure_level()
        for _ in range(6):
            clock.sleep(10)
            engine._adaptive.confirmed(100)
            engine._adaptive.sample(clock.now)
        assert engine._adaptive.limit == 3 and backend._pacer._parallel_probe
        if method == "manual":
            engine.update_settings(UserSettings(concurrency=2, prevent_sleep=False))
        elif method == "pause":
            engine._upload_jobs.clear()
            engine._measure_level()
            assert engine._adaptive.limit == 2
        else:
            engine.defer_requests(ServiceUnavailableError("synthetic", retry_after=45))
            assert engine._adaptive.limit == 1
        assert not backend._pacer._parallel_probe
    finally:
        await engine.shutdown()
        await backend.close()


def test_pace_trial_blocks_sender_probe_including_late_race():
    clock = Clock()
    pacer = clock.pacer()
    _burst(clock, pacer)
    before = pacer.upload_pace_since()
    assert _sample(clock, pacer).gap_ms == 750
    assert not pacer.begin_upload_probe(clock.now)
    assert _sample(clock, pacer).gap_ms == 500
    after = pacer.upload_pace_since()
    assert after > before and not pacer.begin_upload_probe(after)
    assert _sample(clock, pacer).gap_ms == 500
    assert not pacer.begin_upload_probe(before)
    assert pacer.begin_upload_probe(after)
    assert not pacer.begin_upload_probe(after)
    # A protective response always takes precedence over a speed experiment.
    with pytest.raises(RateLimitError), pacer.request("reserve") as refused:
        raise RateLimitError("synthetic", retry_after=90)
    assert refused.gap_ms == 1000
    pacer.end_upload_probe()
    assert not pacer.begin_upload_probe(clock.now)
    clock.sleep(91)
    assert not pacer.begin_upload_probe(clock.now)


@pytest.mark.parametrize("rate,expected", [(150, 2), (185, 3)])
def test_parallel_probe_compares_last_three_minutes_only(monkeypatch, rate, expected):
    monkeypatch.setattr("lllarge.engine.adaptive.memory_pressure", lambda: False)
    clock = Clock()
    pacer = clock.pacer()
    control = AdaptiveLimit(0, hold_until=210, probes=pacer)
    # Ignore the old spike. The 180 s reference is 166.67 bytes per ten seconds,
    # despite only 100 bytes per sample over the latest minute.
    for size in [10000] * 3 + [200] * 12 + [100] * 6:
        clock.sleep(10)
        control.confirmed(size)
        control.sample(clock.now)
    assert control.limit == 3
    for _ in range(6):
        clock.sleep(10)
        control.confirmed(rate, started_at=210)
        control.sample(clock.now)
    assert control.limit == expected


def test_waiting_requests_and_confirmations_speed_up_recovery():
    clock = Clock()
    pacer = clock.pacer()
    for expected in (500, 1000, 2000, 4000, 4000):
        assert _refused(clock, pacer).gap_ms == expected
    for before, after in ((4000, 2000), (2000, 1000), (1000, 750), (750, 500)):
        start = clock.now
        result = _sample(clock, pacer)
        assert 20 <= clock.now - start < 60
        assert (result.start_gap_ms, result.gap_ms) == (before, after)
        assert result.pace_change == "faster" and result.confirmed_bps > 0
    assert _sample(clock, pacer).gap_ms == 500


def test_third_slot_stays_at_one_second_and_respects_stricter_intervals():
    clock = Clock()
    pacer = clock.pacer()
    with pacer.request("reserve") as first:
        first.status = 200
    assert pacer.begin_upload_probe(clock.now, third=True)
    with pacer.request("register") as second:
        assert clock.now == 1.0
        second.status = 200
    assert second.start_gap_ms == second.gap_ms == 1000
    pacer.end_upload_probe()
    with pacer.request("reserve") as restored:
        restored.status = 200
    assert restored.start_gap_ms == 500
    _burst(clock, pacer)
    assert pacer.begin_upload_probe(clock.now, third=True)
    assert _refused(clock, pacer).gap_ms == 2000
    pacer.end_upload_probe()
    assert not pacer.begin_upload_probe(clock.now, third=True)
    with pacer.request("register") as guarded:
        guarded.status = 200
    assert guarded.start_gap_ms == 2000


@pytest.mark.parametrize("recovery,expected", [(0, 3), (30, 2)])
def test_third_slot_requires_stability_and_pays_for_recent_outage(monkeypatch, recovery, expected):
    monkeypatch.setattr("lllarge.engine.adaptive.memory_pressure", lambda: False)
    clock = Clock()
    pacer = clock.pacer()
    control = AdaptiveLimit(0, probes=pacer)

    def sample(size):
        clock.sleep(10)
        control.confirmed(size, clock.now - 10)
        control.sample(clock.now)

    for volume in [100, 200, 400, 800, 1600, 3200]:
        sample(volume)
        assert control.limit == 2
    # Give both runs the same reference, without the preceding synthetic spikes.
    control.cancel_trial()
    if recovery:
        control.limit = 3
        control.reduce(clock.now, cooldown=5, http=503, throttled=True)
        clock.sleep(recovery)
        control.sample(clock.now)
        assert control.limit == 2
    for _ in range(32):
        sample(100)
        if control.limit == 3:
            break
    assert control.limit == 3 and pacer._parallel_probe
    for _ in range(5):
        sample(110)
        assert control.limit == 3 and pacer._parallel_probe
    sample(110)
    assert control.limit == expected and not pacer._parallel_probe


def test_bad_half_second_probe_restores_750_ms_exactly():
    clock = Clock()
    pacer = clock.pacer()
    _burst(clock, pacer)
    assert _sample(clock, pacer).gap_ms == 750
    assert _sample(clock, pacer).gap_ms == 500
    assert _sample(clock, pacer, size=10).gap_ms == 500
    assert _sample(clock, pacer, size=10).gap_ms == 750


def test_recovery_needs_fresh_confirmations_not_just_successful_http_calls():
    clock = Clock()
    pacer = clock.pacer()
    clock.sleep(2)
    _burst(clock, pacer)
    assert _sample(clock, pacer, size=0).gap_ms == 1000
    # A late acknowledgement from before the outage cannot validate the new pace.
    pacer.confirmed(1000, 1)
    pacer.confirmed(1000, clock.now)
    assert _sample(clock, pacer, size=0).gap_ms == 1000
    pacer.confirmed(1000, clock.now)
    with pacer.request("reserve") as ok:
        ok.status = 200
    assert ok.gap_ms == 750


def test_no_early_probe_when_the_transfer_itself_is_slow():
    clock = Clock()
    pacer = clock.pacer()
    _burst(clock, pacer)
    assert _sample(clock, pacer, spacing=3).gap_ms == 1000
    clock.sleep(20)
    with pacer.request("reserve") as ok:
        ok.status = 200
    assert ok.pace_change == "recovered" and ok.gap_ms == 750


def test_two_slow_windows_restore_previous_pace_and_hold_before_retrying():
    clock = Clock()
    pacer = clock.pacer()
    _burst(clock, pacer)
    assert _sample(clock, pacer).gap_ms == 750
    assert _sample(clock, pacer, size=100).gap_ms == 750
    result = _sample(clock, pacer, size=100)
    assert result.pace_change == "slower" and result.gap_ms == 1000
    assert _sample(clock, pacer).gap_ms == 1000
    assert _sample(clock, pacer).gap_ms == 1000
    clock.sleep(10)
    with pacer.request("reserve") as ok:
        ok.status = 200
    assert ok.gap_ms == 750


def test_one_slow_window_does_not_reverse_a_successful_probe():
    clock = Clock()
    pacer = clock.pacer()
    _burst(clock, pacer)
    assert _sample(clock, pacer).gap_ms == 750
    assert _sample(clock, pacer, size=100).gap_ms == 750
    assert _sample(clock, pacer).gap_ms == 500
    assert _sample(clock, pacer, size=100).gap_ms == 500


def test_failed_probe_preserves_retry_after_and_prevents_immediate_regrowth():
    clock = Clock()
    pacer = clock.pacer()
    _burst(clock, pacer)
    assert _sample(clock, pacer).gap_ms == 750
    with pytest.raises(ServiceUnavailableError), pacer.request("register") as error:
        raise ServiceUnavailableError("synthetic", retry_after=25)
    assert error.gap_ms == 2000
    clock.sleep(20)
    with pytest.raises(RequestDeferred) as pending, pacer.request("reserve"):
        pytest.fail("The trial bypassed Retry-After")
    assert pending.value.retry_after == 5
    clock.sleep(5)
    assert _sample(clock, pacer).gap_ms == 2000


@pytest.mark.parametrize("status", [421, 429])
def test_503_does_not_shorten_rate_limit_recovery(status):
    clock = Clock()
    pacer = clock.pacer()
    with pytest.raises(RateLimitError), pacer.request("reserve"):
        raise RateLimitError("synthetic", http_status=status, retry_after=30)
    clock.sleep(30)
    _refused(clock, pacer)
    while clock.now < 260:
        assert _sample(clock, pacer).gap_ms == 1000
    clock.sleep(300 - clock.now)
    with pacer.request("reserve") as ok:
        ok.status = 200
    assert ok.gap_ms == 750


def test_registration_gets_next_turn_without_starving_reservations():
    pacer = Clock().pacer()
    reserve, first, second = (object(), "reserve"), (object(), "register"), (object(), "register")
    pacer._queue.extend([reserve, first, second])
    pacer._last_control_stage = "reserve"
    assert pacer._next_ticket() == first
    pacer._queue.remove(first)
    pacer._last_control_stage = "register"
    assert pacer._next_ticket() == reserve
    pacer._busy.add("reserve")
    assert pacer._next_ticket() == second


def test_registration_serialized_while_other_endpoints_remain_available():
    clock = Clock()
    pacer = clock.pacer()
    calls = []

    def queued_registration():
        with pacer.request("register") as response:
            calls.append("second")
            response.status = 200

    with ThreadPoolExecutor(max_workers=1) as pool:
        with pacer.request("register") as first:
            first.status = 200
            calls.append("first")
            second = pool.submit(queued_registration)
            with pacer._lock:
                assert pacer._lock.wait_for(lambda: len(pacer._queue) == 1, timeout=2)
            clock.sleep(1)
            with pacer.request("reserve") as reservation:
                calls.append("reserve")
                reservation.status = 200
            assert not second.done()
        second.result(timeout=2)
    assert calls == ["first", "reserve", "second"]


def test_control_queue_rechecks_pause_and_drops_cancelled_ticket():
    clock = Clock()
    pacer = clock.pacer(is_paused=lambda: clock.now >= 0.1)
    with pacer.request("reserve") as response:
        response.status = 200
    with pytest.raises(ConfirmationDeferred), pacer.request("reserve"):
        pytest.fail("Paused reservation was sent")
    assert not pacer._queue and not pacer._busy
    with pacer.request("register") as response:
        response.status = 200


def test_overlapping_control_failures_share_one_penalty_and_longest_deadline():
    clock = Clock()
    pacer = clock.pacer()
    with pytest.raises(ServiceUnavailableError), pacer.request("register") as first:
        with pytest.raises(ServiceUnavailableError), pacer.request("reserve") as second:
            raise ServiceUnavailableError("synthetic", retry_after=45)
        raise ServiceUnavailableError("synthetic", retry_after=5)
    assert first.gap_ms == second.gap_ms == 500
    for stage in ("reserve", "register", "confirm", "upload"):
        with pytest.raises(RequestDeferred) as caught, pacer.request(stage):
            pytest.fail("Request started before Retry-After")
        assert caught.value.retry_after == 45
    clock.sleep(45)
    with pacer.request("register") as response:
        response.status = 200
    assert response.gap_ms == 500


def test_overlapping_429_still_penalizes_an_isolated_503():
    clock = Clock()
    pacer = clock.pacer()
    with pytest.raises(RateLimitError), pacer.request("register") as first:
        with pytest.raises(ServiceUnavailableError), pacer.request("reserve") as second:
            raise ServiceUnavailableError("synthetic", retry_after=45)
        raise RateLimitError("synthetic", retry_after=5)
    assert second.gap_ms == 500 and first.gap_ms == 1000
    with pytest.raises(RequestDeferred) as caught, pacer.request("upload"):
        pytest.fail("Must respect both deadlines")
    assert caught.value.retry_after == 45


def test_reservation_with_http_503_excludes_unknown_server_text():
    observed = []

    def post(step, options):
        assert step == "createUploadUrl"
        return 503, {"serverErrorCode": "private", "retryAfter": 17, "url": "secret"}, None

    api = _api(Clock().pacer(observe=lambda *args: observed.append(args)), post)
    with pytest.raises(ServiceUnavailableError) as caught:
        api._post("https://mock.icloud.com/createUploadUrl", stage="reserve")
    assert caught.value.retry_after == 17
    assert len(observed) == 1
    info = observed[0][2]
    assert info.http_status == 503 and info.body_after == 17 and info.header_after is None
    assert info.server_code is None and info.service == "photosupload"
    assert not any(word in str(observed) for word in ("private", "secret"))


def test_successes_accelerate_after_a_throttle_without_idle_burst():
    clock = Clock()
    events = []

    def observe(stage, elapsed, outcome, waited):
        if not outcome.deferred:
            events.append((stage, elapsed, outcome.status, waited))

    pacer = clock.pacer(observe=observe)

    def success():
        with pacer.request("confirm") as outcome:
            outcome.status = 200

    success()
    success()
    assert events[-1] == ("confirm", 0, 200, INITIAL_GAP)
    with pytest.raises(ServiceUnavailableError):
        with pacer.request("confirm"):
            clock.sleep(0.01)
            raise ServiceUnavailableError("synthetic", retry_after=30)
    assert events[-1] == ("confirm", pytest.approx(0.01), 503, INITIAL_GAP)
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
        response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        return response

    service = {"url": "https://mock.icloud.com"}
    return PhotosAPI(
        session=SimpleNamespace(post=post),
        params={},
        pacer=pacer,
        webservices={"photosupload": service, "ckdatabasews": service},
    )


@pytest.mark.parametrize(
    "body,kind",
    [
        (b"<html>secret</html>", "non_json"),
        ({"serverErrorCode": "private"}, "object"),
        ([], "unexpected"),
        ([{"response": {"status": 503}}], "missing"),
        ([{"cplAsset": "secret"}], "partial"),
        ([{"cplAsset": "secret", "cplMaster": "secret"}], "invalid"),
        ([{"cplAsset": "secret", "cplMaster": "private"}], "pair"),
    ],
)
def test_503_diagnostics_never_record_raw_registration_data(body, kind):
    events = []
    pacer = Clock().pacer(observe=lambda *args: events.append(args))
    api = _api(pacer, lambda step, options: (503, body, 17))
    with pytest.raises(ServiceUnavailableError) as caught:
        api._post("https://mock.icloud.com/putAsset", stage="register")
    assert caught.value.retry_after == 17
    assert events[0][2].registration_hint == kind
    assert bool(getattr(caught.value, "receipt_hint", None)) == (kind == "pair")
    assert "secret" not in str(events) and "private" not in str(events)


def _upload(step, options):
    if step == "createUploadUrl":
        (key,) = options["json"]["assets"]
        return {"uploadUrls": {key: "https://mock.icloud.com/bytes?token=secret"}}
    if step == "bytes":
        assert options["data"].read() == b"synthetic"
        return {"singleFile": {"size": 9, "fileChecksum": "private", "receipt": "secret"}}
    assert step == "putAsset"
    return [{"cplMaster": "m", "cplAsset": "a", "response": {"status": 200}}]


@pytest.mark.parametrize(
    "wire,inner,code",
    [
        (503, None, "THROTTLED"),
        (200, 503, None),
        (200, None, "TRY_AGAIN_LATER"),
    ],
)
async def test_request_diagnostic_reaches_journal_without_raw_reply(
    app_paths,
    store,
    tmp_path,
    wire,
    inner,
    code,
):
    journal = Journal(app_paths, store, demo=True, recovered=0)
    backend = ICloudPhotosBackend(tmp_path / "mock")
    backend._pacer = Clock().pacer()
    engine = TransferEngine(
        store=store,
        settings=UserSettings(prevent_sleep=False),
        events=EventBus(observer=journal.observe),
        backend=backend,
    )

    def post(step, options):
        body = _upload(step, options)
        if step != "putAsset":
            return 200, body, None
        nested = {"retryAfter": 25, "message": "sensitive"}
        if inner:
            nested["status"] = inner
        if code:
            nested["serverErrorCode"] = code
        body[0]["response"] = nested
        return wire, body, 5

    api = _api(backend._pacer, post)
    source = tmp_path / "private.jpg"
    source.write_bytes(b"synthetic")
    try:
        with pytest.raises(ServiceUnavailableError) as caught:
            api.upload_file(source)
        assert caught.value.retry_after == 25
        with pytest.raises(RequestDeferred):
            api.lookup(record_names=["private"])
        snap = journal.snapshot()
        stages = {row["stage"]: row for row in snap["upload_stages"]}
        assert stages["register"]["http_503"] == int(wire == 503)
        assert stages["register"]["body_503"] == int(wire == 200)
        assert stages["register"]["errors"] == 1
        assert stages["confirm"]["deferred"] == 1
        assert stages["confirm"]["count"] == stages["confirm"]["errors"] == 0
        assert snap["service_peaks"]["photosupload"] == 2
        groups = {g["stage"]: g for g in snap["photosupload_intervals"]}
        assert set(groups) == {"reserve", "register"}
        assert groups["register"]["gap_ms"] == 500
        assert groups["register"]["http_503"] == int(wire == 503)
        assert groups["register"]["body_503"] == int(wire == 200)
        assert groups["reserve"]["successes"] == 1 and not groups["register"]["successes"]
        event = snap["items"][0]
        assert snap["registration_503"]["pair"] == 1
        assert "putAsset" in event["message"]
        assert "Интервал при старте · 500 мс" in event["detail"]
        for value in (
            f"HTTP {wire}",
            code or "response.status 503",
            "Retry-After 5 с",
            "retryAfter в ответе 25 с",
            "Интервал сохранён",
        ):
            assert value in event["detail"]
        reloaded = Journal(app_paths, store, demo=True, recovered=0)
        assert event in reloaded.snapshot()["items"]
        for word in ("sensitive", "private", "secret"):
            assert word not in str(snap) + (app_paths.logs_dir / "journal-demo.jsonl").read_text()
    finally:
        await engine.shutdown()
        await backend.close()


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
        assert sent == (
            ["createUploadUrl", "bytes"] if block_after == "bytes" else ["createUploadUrl"]
        )
        if block_after == "bytes":
            assert caught.value.original_checksum == "private"
    assert source.read_bytes() == b"synthetic"


@pytest.mark.parametrize("status,delay", [(200, 90), (503, 10)])
def test_nested_503_exposes_only_recovery_hints_and_sanitized_stage_metrics(
    tmp_path,
    status,
    delay,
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
    assert [(e[0], e[2].status) for e in events] == [
        ("reserve", 200),
        ("upload", 200),
        ("register", 503),
        ("confirm", None),
    ]
    assert events[-1][2].deferred
    registration = events[2][2]
    assert registration.http_status == status
    assert registration.response_status == 503
    assert (registration.header_after, registration.body_after) == (delay, 45)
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
        return (
            200,
            {
                "records": [
                    {"recordName": "ok"},
                    {"recordName": "absent", "serverErrorCode": "NOT_FOUND"},
                    {"recordName": "later", "serverErrorCode": "THROTTLED", "retryAfter": 60},
                ]
            },
            120,
        )

    api = _api(Clock().pacer(observe=lambda *args: events.append(args)), post)
    records = api.lookup(record_names=["ok", "absent", "later"])
    assert records[0] == {"recordName": "ok"}
    assert records[2]["retryAfter"] == 120
    assert len(events) == 1
    info = events[0][2]
    assert (info.http_status, info.status, info.server_code) == (200, 429, "THROTTLED")
    assert (info.header_after, info.body_after) == (120, 60)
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


async def test_pacing_changes_in_journal_are_automatic(store, tmp_path, app_paths):
    backend = ICloudPhotosBackend(tmp_path / "fake")
    clock = Clock()
    backend._pacer = clock.pacer()
    journal = Journal(app_paths, store, demo=True, recovered=0)
    engine = TransferEngine(
        store=store,
        backend=backend,
        settings=UserSettings(prevent_sleep=False, concurrency=2),
        events=EventBus(observer=journal.observe),
    )
    try:
        _burst(clock, backend._pacer)
        _sample(clock, backend._pacer)
        snap = journal.snapshot()
        assert snap["photosupload_gap_ms"] == 750
        assert snap["items"][0]["category"] == "Авто"
        assert "1000 → 750 мс" in snap["items"][0]["detail"]
        assert "подтверждённых данных" in snap["items"][0]["detail"]
        _sample(clock, backend._pacer, size=100)
        _sample(clock, backend._pacer, size=100)
        snap = journal.snapshot()
        assert snap["photosupload_gap_ms"] == 1000
        assert any(row["gap_ms"] == 750 for row in snap["photosupload_intervals"])
        assert "Возвращён прежний интервал" in snap["items"][0]["message"]
    finally:
        await engine.shutdown()
        await backend.close()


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
        store=store,
        settings=UserSettings(prevent_sleep=False),
        events=EventBus(observer=observe),
        backend=backend,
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
    tmp_path,
    monkeypatch,
    resume,
    app_paths,
    store,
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
    backend._pacer = clock.pacer()
    journal = Journal(app_paths, store, demo=True, recovered=0)
    engine = TransferEngine(
        store=store,
        backend=backend,
        settings=UserSettings(prevent_sleep=False),
        events=EventBus(observer=journal.observe),
    )
    backend._pacer.remaining = lambda: 30 if "bytes" in sent and clock.now < 30 else 0
    progress = []
    try:
        with pytest.raises(RequestDeferred) as caught:
            await backend.register_upload(source)
        assert not caught.value.upload_uncertain and caught.value.registration_saved
        assert sent == ["createUploadUrl", "bytes"]
        # Multiple admission attempts for the same receipt must not renew its TTL.
        clock.sleep(15)
        with pytest.raises(RequestDeferred):
            await backend.register_upload(source)
        clock.sleep(290 if resume == "expired" else 16)
        if resume == "lost_reply":
            with pytest.raises(TransientNetworkError) as lost:
                await backend.register_upload(source)
            assert lost.value.upload_uncertain
        else:
            receipt = await backend.register_upload(
                source,
                on_progress=lambda n, total: progress.append(n),
            )
            assert receipt == UploadReceipt("m", "a")
            assert max(progress) == (9 if resume == "expired" else 0)
        counts = journal.snapshot()["registration_cache"]
        assert counts == {
            "saved": 1,
            "restored": int(resume == "success"),
            "expired": int(resume == "expired"),
            "evicted": 0,
        }
        assert not api._deferred
        rounds = 2 if resume == "expired" else 1
        assert sent == ["createUploadUrl", "bytes"] * rounds + ["putAsset"]
    finally:
        await engine.shutdown()
        await backend.close()
