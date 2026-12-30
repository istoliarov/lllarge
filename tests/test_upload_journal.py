"""Synthetic upload diagnostics, without iCloud, application logs or private data."""

import asyncio
import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import UserSettings, save_settings
from lllarge.engine.events import EventBus
from lllarge.journal import Journal
from lllarge.web.app import create_app


def test_limit_stats_measure_active_time_and_separate_modes(app_paths, store, monkeypatch):
    journal = Journal(app_paths, store, demo=True, recovered=0)
    now = 1.0
    monkeypatch.setattr("lllarge.journal.time", SimpleNamespace(monotonic=lambda: now))
    reply = {"seconds": 1.2, "stage": "register", "http_status": 503}
    journal.observe("transfer_level", {"auto": True, "limit": 2})
    journal.observe("upload_stage", reply)
    journal.observe("upload_deferred", reply)
    journal.observe("upload_stage", {**reply, "stage": "catalog"})
    journal.observe("item_completed", {"confirmed_bytes": 240, "direction": "upload"})
    now = 3.0
    journal.observe("transfer_level", {"auto": True, "limit": 0})
    now = 103.0
    journal.observe("transfer_level", {"auto": False, "limit": 2})
    journal.observe("upload_stage", {**reply, "http_status": 200, "status": 503})
    now = 107.0
    journal.observe("transfer_level", {"auto": True, "limit": 2})
    now = 108.0
    manual, auto = journal.snapshot()["upload_limits"]
    assert manual["mode"] == "manual" and manual["active_ms"] == 4000
    assert manual["body_503"] == 1 and not manual["http_503"]
    assert auto == {
        "mode": "auto",
        "limit": 2,
        "active_ms": 3000,
        "requests": 1,
        "errors": 1,
        "http_503": 1,
        "body_503": 0,
        "confirmed_items": 1,
        "confirmed_bytes": 240,
        "confirmed_bps": 80,
    }
    journal.observe("registration_cache", {"action": "private"})
    journal.observe("transfer_level", {"auto": "secret", "limit": 7})
    assert "private" not in str(journal.snapshot()) and "secret" not in str(journal.snapshot())


def test_speeds_charge_each_confirmation_once_at_current_gap(app_paths, store, monkeypatch):
    journal = Journal(app_paths, store, demo=True, recovered=0)
    now = 1.0
    clock = SimpleNamespace(monotonic=lambda: now, time_ns=lambda: 1_800_000_000_000_000_000)
    monkeypatch.setattr("lllarge.journal.time", clock)
    level = {"auto": True, "limit": 2}
    reply = {
        "seconds": 1,
        "stage": "register",
        "service": "photosupload",
        "start_gap_ms": 500,
        "gap_ms": 1000,
        "http_status": 503,
    }
    completed = {"direction": "upload", "confirmed_bytes": 400}
    journal.observe("transfer_level", level)
    now = 3.0
    journal.observe("item_completed", completed)
    journal.observe("upload_stage", reply)
    now = 6.0
    journal.observe("transfer_level", {**level, "limit": 0})
    now = 106.0
    journal.observe("transfer_level", {**level, "limit": 1})
    journal.observe("item_completed", {**completed, "direction": "download"})
    now = 107.0
    journal.observe("item_completed", completed)
    journal.observe(
        "upload_stage", {**reply, "start_gap_ms": 1000, "gap_ms": 500, "http_status": 200}
    )
    now = 109.0
    journal.observe("item_completed", completed)
    snapshot = journal.snapshot()
    assert snapshot["photosupload_throughput"] == [
        {
            "gap_ms": 500,
            "active_ms": 4000,
            "confirmed_items": 2,
            "confirmed_bytes": 800,
            "confirmed_bps": 200,
        },
        {
            "gap_ms": 1000,
            "active_ms": 4000,
            "confirmed_items": 1,
            "confirmed_bytes": 400,
            "confirmed_bps": 100,
        },
    ]
    assert snapshot["photosupload_intervals"][0]["http_503"] == 1
    assert sum(group["active_ms"] for group in snapshot["upload_limits"]) == 8000


def test_stage_totals_stay_in_memory_across_parallel_workers(app_paths, store):
    journal = Journal(app_paths, store, demo=True, recovered=0)
    bus = EventBus(observer=journal.observe)
    path = app_paths.logs_dir / "journal-demo.jsonl"
    original = path.read_bytes()

    def worker(status):
        for _ in range(3500):
            bus.publish(
                "upload_stage",
                {
                    "stage": "confirm",
                    "seconds": 0.125,
                    "http_status": status,
                    "waited": 0.01,
                    "filename": "private.jpg",
                    "message": "sensitive",
                    "url": "secret",
                },
            )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, [200, None, 429, 503]))
    snapshot = journal.snapshot()
    assert snapshot["upload_stages"] == [
        {
            "stage": "confirm",
            "label": "Подтверждение",
            "count": 14000,
            "mean_ms": 125,
            "wait_ms": 140000,
            "errors": 10500,
            "http_503": 3500,
            "body_503": 0,
            "deferred": 0,
        }
    ]
    assert len(snapshot["items"]) == 1
    assert path.read_bytes() == original
    assert not Journal(app_paths, store, demo=True, recovered=0).snapshot()["upload_stages"]


async def test_stage_samples_never_displace_progress_in_sse(app_paths, store):
    journal = Journal(app_paths, store, demo=True, recovered=0)
    bus = EventBus(max_queue=1, observer=journal.observe)
    stream = bus.subscribe()
    try:
        bus.publish("job_runtime", {"progress": 0.5})
        bus.publish("upload_stage", {"stage": "reserve", "seconds": 0.3, "http_status": 200})
        await asyncio.sleep(0)
        assert "event: job_runtime" in await asyncio.wait_for(anext(stream), 1)
        assert journal.snapshot()["upload_stages"][0]["mean_ms"] == 300
    finally:
        await stream.aclose()


def test_stage_snapshot_is_validated_and_requires_local_token(app_paths):
    save_settings(app_paths, UserSettings(prevent_sleep=False, warm_cloud_catalog=False))
    app = create_app(
        paths=app_paths,
        backend=MockFaultInjectionBackend(),
        session_token="synthetic",
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        bus = app.state.ctx.events
        stages = ["reserve", "bytes", "register", "confirm", "reconcile", "catalog"]
        for stage in reversed(stages):
            for seconds in (0.2, 1.8):
                bus.publish(
                    "upload_stage",
                    {
                        "stage": stage,
                        "seconds": seconds,
                        "http_status": 201,
                        "extra": "private",
                    },
                )
        for invalid in (
            {"stage": "private"},
            {"stage": []},
            {"seconds": float("nan")},
            {"waited": float("inf")},
            {"waited": -1},
            {"seconds": 10**1000},
            {"http_status": 600},
            {"http_status": "503"},
            {"seconds": True},
        ):
            bus.publish(
                "upload_stage",
                {
                    "stage": "bytes",
                    "seconds": 1,
                    "http_status": 503,
                    **invalid,
                },
            )
        assert client.get("/api/journal").status_code == 401
        reply = client.get("/api/journal", headers={"X-LLLarge-Token": "synthetic"})
        assert reply.headers["cache-control"] == "no-store"
        totals = reply.json()["upload_stages"]
        assert [s["stage"] for s in totals] == stages
        assert all(s["count"] == 2 and s["mean_ms"] == 1000 for s in totals)
        assert not any(s["wait_ms"] or s["errors"] or s["http_503"] for s in totals)
        assert "private" not in json.dumps(reply.json())


def test_export_button_saves_once_and_reveals_only_a_completed_export(ru_ui):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed for the synthetic UI test")
    html = ru_ui.read_text("utf-8")
    for name in ("log-export", "log-saved", "log-reveal"):
        assert f'id="{name}"' in html
    script = """
        const assert = require("node:assert/strict");
        const controls = {}, calls = [], messages = [];
        const toast = msg => messages.push(msg);
        const ui = id => controls[id] ??= {
          addEventListener(name, fn) { this[name] = fn; },
          setAttribute() {}, removeAttribute() {}
        };
        let complete;
        function api(url, options) {
          calls.push([url, options]);
          return new Promise(resolve => { complete = resolve; });
        }
    """
    script += html[html.index("function setBusy(") : html.index("function copyError(")]
    script += html[html.index("async function revealFile(") : html.index("// Updates UI")]
    script += """
        (async () => {
          const button = ui("log-export"), notice = ui("log-saved");
          const saving = button.click();
          assert.equal(button.disabled, true);
          await button.click();
          assert.deepEqual(calls, [["/api/journal/export", {method:"POST"}]]);
          complete({path:"demo.json"});
          await saving;
          assert.equal(button.disabled, false);
          assert.equal(notice.hidden, false);
          const showing = ui("log-reveal").click();
          assert.deepEqual(calls[1], ["/api/fs/reveal", {method:"POST",body:{path:"demo.json"}}]);
          complete({ok:true});
          await showing;
          const cancel = button.click();
          complete({path:null});
          await cancel;
          assert.equal(notice.hidden, true);
          assert.deepEqual(messages, []);
          api = async () => { throw Error("private"); };
          await button.click();
          assert.deepEqual(messages, ["Не удалось экспортировать журнал."]);
          assert.equal(button.disabled, false);
        })().catch(error => {console.error(error); process.exitCode = 1;});
    """
    subprocess.run([node, "-"], input=script.encode("utf-8"), timeout=10, check=True)


def test_stage_disclosure_renders_session_counts_and_clears_old_rows(ru_ui):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed for the synthetic UI test")
    html = ru_ui.read_text("utf-8")
    assert "renderStageStats(data.upload_stages, data.service_peaks)" in html
    start = html.index("function renderStageStats(")
    script = html[start : html.index("async function refreshJournal", start)]
    script += """
        const assert = require("node:assert/strict");
        const rows = [];
        const controls = {"log-stages": {}, "log-503": {}, "log-peaks": {}, "log-stage-rows": {
          replaceChildren() { rows.length = 0; },
          insertRow() {
            const cells = [];
            rows.push(cells);
            return {insertCell() { const cell = {}; cells.push(cell); return cell; }};
          }
        }};
        const ui = id => controls[id];
        renderStageStats();
        assert.ok(ui("log-stages").hidden);
        const stage = {label:"Отправка", count:5, mean_ms:55, wait_ms:1500, errors:2, http_503:1};
        renderStageStats([stage, {...stage, body_503:1, deferred:3}], {photosupload:2, media:1});
        assert.equal(ui("log-stages").hidden, false);
        assert.equal(ui("log-503").textContent, "HTTP 503 · 2 / 503 внутри · 1");
        assert.match(ui("log-peaks").textContent, /photosupload 2 · Файлы 1/);
        assert.deepEqual(rows[1].map(c => c.textContent),
                         ["Отправка","5","55 мс","1,5 с","2","1","1","3"]);
        renderStageStats([{...stage, http_503:0}]);
        assert.equal(rows.length, 1);
        assert.ok(ui("log-503").hidden);
        assert.equal(ui("log-peaks").textContent, "");
        controls["log-limit-rows"] = controls["log-stage-rows"];
        controls["log-limits"] = {};
        controls["log-receipts"] = {};
        const fmtRate = n => n + " Б/с", fmtBytes = n => n + " Б";
        renderLimitStats([{mode:"auto",limit:2,active_ms:65000,requests:12,errors:1,
                          http_503:1,body_503:0,confirmed_items:3,confirmed_bytes:650,
                          confirmed_bps:10}], {saved:4,restored:3,expired:1});
        assert.match(ui("log-receipts").textContent,
                     /Сохранено 4 · Восстановлено 3 · Просрочено 1/);
        assert.deepEqual(rows[0].map(c=>c.textContent),
                         ["Авто",2,"1 мин 5 с",12,1,1,0,"3 · 650 Б","10 Б/с"]);
        renderLimitStats();
        assert.equal(rows.length,0);
        assert.ok(ui("log-limits").hidden);
        controls["log-pending"] = {};
        controls["log-intervals"] = {};
        controls["log-throughput"] = {};
        controls["log-speed-rows"] = controls["log-stage-rows"];
        controls["log-interval-rows"] = controls["log-stage-rows"];
        renderUploadIntervals([{label:"Регистрация", gap_ms:750, count:8, successes:6,
                                http_503:1, body_503:1}],
                              {registration:4, confirmation:2, verification:1},
                              [{gap_ms:500,active_ms:3000,confirmed_items:2,
                                confirmed_bytes:60,confirmed_bps:20}]);
        assert.deepEqual(rows[0].map(c=>c.textContent), ["0,5 с","3 с",2,"60 Б","20 Б/с"]);
        assert.deepEqual(rows[1].map(c=>c.textContent), ["Регистрация","0,75 с",8,6,1,"12,5%",1]);
        assert.match(ui("log-pending").textContent, /регистрации 4 · Подтверждения 2 · Сверки 1/);
        renderUploadIntervals();
        assert.ok(ui("log-intervals").hidden && ui("log-pending").hidden);
        assert.ok(ui("log-throughput").hidden);
        controls["log-checks"] = {};
        controls["log-registration-503"] = {};
        for (const id of ["log-audit-checks","log-last-audit","log-responses-503"])
          controls[id] = {};
        for (const id of ["log-backlog","log-reasons","log-confirmations"]) controls[id] = {};
        renderUploadDiagnostics({pending_previous:{verification:2},pending_since_start:{confirmation:1},
          registration_checks:{scheduled:3,verified:2,unresolved:1},
          checksum_hints:2,
          photosupload_503:[{stage:"register",kind:"html",count:4,min_bytes:30,max_bytes:44}],
          last_audit:{verified:5,missing:1,different:0,unknown:0,unresolved:2,copies:3},
          audit_checks:{verified:3,unresolved:2,live_video:1},
          registration_503:{pair:3,missing:2,non_json:4,secret:1},
          verification_reasons:{timeout:1,conflict:1},retried_bytes:15,confirmation_attempts:{
            confirmed:3,timeout:1,deferred:2,failed:0,mean_ms:1500,max_ms:2000}});
        assert.match(ui("log-backlog").textContent, /при запуске 2 · Добавились за сеанс 1/);
        assert.match(ui("log-reasons").textContent, /подтверждения 1 · конфликт 409 1/);
        assert.match(ui("log-checks").textContent, /Подтверждено 2 · Отложено до сверки 1/);
        assert.match(ui("log-checks").textContent, /контрольной сумме 2/);
        assert.match(ui("log-responses-503").textContent, /Регистрация · HTML × 4 [(]30–44 Б[)]/);
        assert.match(ui("log-audit-checks").textContent, /Подтверждено 3 · Не подтверждено 2/);
        assert.match(ui("log-last-audit").textContent, /Совпадают 5 .*Новых копий 3/);
        assert.equal(ui("log-registration-503").textContent,
                     "Регистрация с кодом 503 · Есть оба ID 3 · Нет ID 2 · Ответ без JSON 4");
        assert.match(ui("log-confirmations").textContent, /В среднем 1,5 с · Максимум 2 с/);
        assert.match(ui("log-confirmations").textContent, /Таймаутов 1 .*Повторно передано 15 Б/);
        renderUploadDiagnostics({});
        assert.ok(ui("log-backlog").hidden && ui("log-reasons").hidden);
        assert.ok(ui("log-confirmations").hidden);
        assert.ok(ui("log-last-audit").hidden && ui("log-audit-checks").hidden);
        assert.ok(ui("log-responses-503").hidden);
        assert.ok(ui("log-registration-503").hidden && ui("log-checks").hidden);
        assert.equal(rows.length,0);
    """
    subprocess.run([node, "-"], input=script.encode("utf-8"), timeout=10, check=True)
