// Exercise the real job handlers with synthetic JSON, a fake DOM and no network.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const html = fs.readFileSync(process.argv[2], "utf8");
const controls = new Map();
function element(id) {
  if (!controls.has(id)) {
    assert.ok(html.includes(`id="${id}"`), id);
    const classes = new Set();
    controls.set(id, {
      classList: {add: x => classes.add(x), remove: x => classes.delete(x), contains: x => classes.has(x)},
      showModal() { this.open = true; }, close() { this.open = false; },
      style: {}, value: "", focus() {}, querySelectorAll() { return []; },
      children: [], append(row) { this.children.push(row); row.parent = this; },
      replaceChildren() { this.innerHTML = ""; },
      addEventListener(name, callback) { this[name] = callback; },
      setAttribute(key, value) { this[key] = String(value); },
    });
  }
  return controls.get(id);
}
const upload = {
  id: "job1", direction: "upload", source_root: "Demo\\Лето", target_root: "mock",
  status: "running", total_items: 248, skipped_items: 8, completed_items: 144, failed_items: 0,
  transfer_bytes: 2400, transferred_bytes: 1440, created_at: "2026-01-01T01:02:03Z",
  runtime: {current_file: "demo.mov"},
};
const download = {
  ...upload, id: "job2", direction: "download", target_root: "Demo/<demo>", total_items: 1,
  completed_items: 0, skipped_items: 0, transferred_bytes: 0,
  runtime: {current_file: "demo.mov", current_file_bytes: 40, current_file_total: 100},
};
const state = {jobs: []}, posts = [], bodies = [];
let jobs = [], items = [], reads = 0, delayed = null, nowMs = 0;
let timer;
const context = vm.createContext({
  setInterval(fn) {timer = fn; return 1;}, clearInterval() {timer = null;},
  state, TOKEN: "synthetic",
  performance: {now: () => nowMs},
  document: {
    createElement() {
      return {
        children: [{}, {}, {}, {
          firstElementChild:{style:{}}, setAttribute(key, value) { this[key] = value; }
        }],
        remove() { this.parent.children = this.parent.children.filter(row => row !== this); }
      };
    },
    getElementById: element, addEventListener() {}, querySelectorAll: () => [],
    querySelector: () => ({focus() {}}),
  },
  toast(message) { context.lastToast = message; }, renderPages() {},
  async api(path, options) {
    if (options?.method === "POST") {
      posts.push(path);
      bodies.push(options.body);
      if (path.endsWith("/retry-failed")) return {requeued: 1};
      if (path.endsWith("/close/prepare")) return {challenge:"test-approval"};
      if (path.endsWith("/close")) jobs = jobs.filter(j => path !== `/api/jobs/${j.id}/close`);
      return {};
    }
    if (path === "/api/jobs") return {jobs};
    assert.match(path, /^\/api\/jobs\/job\d\/items\?/);
    reads++;
    return delayed || {items, total: items.length};
  },
});
const path = require("node:path");
const component = name => fs.readFileSync(path.join(path.dirname(process.argv[2]), name + ".js"), "utf8");
for (const name of ["format", "tasks", "report", "selection"]) vm.runInContext(component(name), context);
assert.match(context.jdMediaChip("motion_still"), /Снимок из пары/);
assert.match(context.jdMediaChip("motion_movie"), /Видео MOV из пары/);
assert.equal(context.jdMediaChip("file"), "");

async function removeTask(word) {
  const yes = element("jd-close-yes"), field = element("jd-close-word");
  const count = posts.length;
  element("jd-close").click();
  assert.ok(element("jd-close-box").open);
  for (const value of ["", "delete", " DELETE", "УДАЛИ"]) {
    field.value = value;
    field.input();
    await yes.click();
    assert.ok(yes.disabled);
    assert.equal(posts.length, count);
  }
  field.value = word;
  field.input();
  await yes.click();
  assert.ok(posts.at(-1).endsWith("/close/prepare"));
  assert.equal(bodies.at(-1).word, word);
  nowMs += 4999;
  timer();
  await yes.click();
  assert.ok(yes.disabled);
  assert.equal(posts.length, count + 1);
  nowMs += 1;
  timer();
  assert.equal(yes.disabled, false);
  await yes.click();
  assert.equal(bodies.at(-1).challenge, "test-approval");
  assert.equal(timer, null);
}

function testPageEntrance() {
  const calls = [];
  let onPreferenceChange;
  const panel = {
    getClientRects: () => [{}],
    animate(frames, options) {
      const animation = {frames, options, cancel() { this.cancelled = true; }};
      calls.push(animation);
      return animation;
    },
  };
  panel.children = [panel, {getClientRects: () => []}, panel];
  const preference = {matches:false, addEventListener(_, cb) { onPreferenceChange = cb; }};
  const browser = vm.createContext({
    matchMedia: () => preference,
    document: {getElementById: () => panel, addEventListener() {}},
  });
  vm.runInContext(component("motion"), browser);
  browser.animatePage(panel);
  assert.deepEqual(calls.map(a => a.options.delay), [0, 18, 44]);
  preference.matches = true;
  onPreferenceChange();
  assert.ok(calls.every(a => a.cancelled));
  browser.animatePage(panel);
  assert.equal(calls.length, 3);
}

function testJobLayout() {
  let resize, observed, preferenceChanged;
  const calls = [];
  context.ResizeObserver = class {
    constructor(callback) { resize = callback; }
    observe(stack) { observed = stack; }
    disconnect() { observed = null; }
  };
  context.reduceMotion = {
    matches: false, addEventListener(_, callback) { preferenceChanged = callback; }
  };
  const animate = function(frames, options) {
    const animation = {playState: "running", cancel() { this.playState = "idle"; }};
    calls.push({node: this, frames, options, animation});
    return animation;
  };
  const frame = {animate, getBoundingClientRect: () => ({height: 176.5})};
  const row = {offsetTop: 100, animate};
  const stack = {querySelectorAll: () => [row]};
  const restart = context.watchJobLayout(frame, stack);
  const measure = height => resize([{contentRect: {height}}]);
  assert.equal(observed, stack);
  measure(220);
  measure(220);
  assert.equal(calls.length, 0, "no animation on first paint or a speed tick");
  row.offsetTop = 50;
  measure(170);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].node, frame);
  assert.equal(calls[0].frames[0].height, "220px");
  assert.equal(calls[0].frames[1].height, "170px");
  assert.equal(calls[1].frames[0].transform, "translateY(50px)");
  measure(240);
  assert.equal(calls[0].animation.playState, "idle");
  assert.equal(calls[2].frames[0].height, "176.5px", "retarget from visible height");
  measure(240);
  assert.equal(calls.length, 3);
  restart();
  assert.equal(calls[2].animation.playState, "idle");
  measure(150);
  assert.equal(calls.length, 3, "switching jobs must not animate the previous job");
  context.reduceMotion.matches = true;
  preferenceChanged();
  assert.equal(observed, null);
  context.reduceMotion.matches = false;
  preferenceChanged();
  measure(210);
  assert.equal(calls.length, 3);
  measure(0);
  measure(310);
  assert.equal(calls.length, 3, "returning to a hidden panel starts fresh");
}

async function testStableEstimate() {
  const task = {...upload, id:"eta-upload", queued_bytes:600, queued_items:2, runtime:{}};
  const other = {...download, id:"eta-download", queued_bytes:120, runtime:{}};
  const estimate = expected => {
    assert.ok(!element("jd-eta").hidden);
    assert.equal(element("jd-eta-text").textContent, expected);
  };
  const tick = runtime => context.updateRuntime({job_id: task.id, runtime});
  const first = "До завершения — примерно 10 минут";
  assert.doesNotMatch(html, /id="jd-eta"[^>]*\bhidden\b/);
  jobs = [task, other];
  await context.refreshJobs();
  estimate("Оцениваем время до завершения…");
  tick({average_bps:1});
  estimate(first);
  nowMs = 29_999;
  tick({average_bps:2});
  estimate(first);
  assert.match(element("jd-meta").textContent, /2,0 Б\/с/);
  // An API refresh replaces the entire job object between progress events.
  jobs[0] = {...task, runtime:{average_bps:4}};
  await context.refreshJobs();
  estimate(first);
  nowMs = 30_000;
  tick({average_bps:2});
  const second = "До завершения — примерно 5 минут";
  estimate(second);
  nowMs = 60_000;
  for (const runtime of [
    {network_state:"offline"}, {network_state:"server_wait", http_status:503},
    {network_state:"recovering"}, {audit_phase:"final"}, {awaiting_confirmation:2},
    {average_bps:0}, {average_bps:NaN}, {},
  ]) {
    tick(runtime);
    estimate(second);
  }
  for (const status of ["paused", "paused_auth"]) {
    jobs[0] = {...task, status, runtime:{}};
    await context.refreshJobs();
    estimate(second);
  }
  context.selectJob(other.id);
  await context.refreshJobs();
  estimate("Оцениваем время до завершения…");
  context.updateRuntime({job_id:other.id, runtime:{average_bps:1}});
  estimate("До завершения — примерно 2 минуты");
  context.selectJob(task.id);
  jobs[0] = {...task, runtime:{}};
  await context.refreshJobs();
  estimate(second);
  tick({average_bps:20});
  estimate("До завершения — менее одной минуты");
  for (const [status, text] of [
    ["completed", "Копирование завершено."], ["cancelled", "Отменено"],
    ["ready", "Оценка времени появится после запуска"],
    ["paused", "Оценка времени появится после возобновления"],
    ["running", "Оцениваем время до завершения…"],
  ]) {
    jobs[0] = {...task, status, runtime:{}};
    await context.refreshJobs();
    estimate(text);
  }
  jobs = [];
  await context.refreshJobs();
}

async function testUploadReport() {
  const totals = (files, gb) => ({files, bytes:Math.round(gb * 1024 ** 3), unknown_sizes:0});
  const b = {
    scan_recorded:true, source:totals(9100,72.74), excluded:totals(213,2.35),
    reasons:{in_batch_duplicate:totals(201,2.24), excluded_format:totals(12,.11)},
    planned:totals(8887,70.39), completed:totals(5119,28.28), pending:totals(3768,42.11),
    failed:totals(0,0), unconfirmed:totals(0,0),
  };
  const job = {...upload, id:"job3", total_items:9088, skipped_items:201, completed_items:5119,
    breakdown:b, transfer_bytes:b.planned.bytes, transferred_bytes:b.completed.bytes, runtime:{}};
  jobs = [job];
  await context.refreshJobs();
  assert.equal(element("jd-percent").textContent, "40%");
  assert.equal(element("jd-volume").textContent, "28,28 ГБ из 70,39 ГБ");
  element("jd-info").click();
  await context.renderJobItems();
  assert.equal(element("jd-summary").hidden, false);
  assert.equal(element("jd-report-title").textContent, "Загружено 40% объёма и 57% файлов");
  assert.match(element("jd-explanation").textContent, /11,4 МБ.*5,7 МБ/);
  assert.match(element("jd-ledger-rows").innerHTML, /42,11 ГБ/);
  assert.match(element("jd-csv").href, /job3\/report\?format=csv/);
  assert.match(element("jd-json").href, /job3\/report\?format=json/);
  const hit = filter => element("jd-ledger-rows").click({target:{closest:()=>({dataset:{filter}})}});
  hit("expand");
  assert.doesNotMatch(element("jd-ledger-rows").innerHTML, /excluded_format/);
  hit("expand");
  assert.match(element("jd-ledger-rows").innerHTML, /excluded_format/);
  job.status="completed";
  job.transferred_bytes=job.transfer_bytes;
  job.completed_items=8887;
  b.completed=b.planned;
  b.pending=totals(0,0);
  context.renderSelectedJob();
  assert.equal(element("jd-percent").textContent,"100%");
  assert.match(element("jd-eta-text").textContent,/План выполнен.*2,35 ГБ/);
  assert.match(element("jd-explanation").textContent,/2,24 ГБ.*0,11 ГБ/);
  assert.equal(element("jd-result-title").textContent,"Завершено с замечаниями");
  job.audit={baseline:1,verified:8887};
  context.renderSelectedJob();
  assert.equal(element("jd-result-title").textContent,"Завершено и проверено");
  b.failed=totals(1,.32);
  context.renderSelectedJob();
  assert.equal(element("jd-result-title").textContent,"Завершено с ошибками");
  b.failed=totals(0,0);
  job.audit={different:1};
  context.renderSelectedJob();
  assert.match(element("jd-eta-text").textContent,/сверки/);
  job.failed_items=1;
  job.completed_items--;
  b.completed=totals(8886,70.07);
  job.transferred_bytes=b.completed.bytes;
  b.unconfirmed=totals(1,.32);
  b.scan_recorded=false;
  context.renderSelectedJob();
  assert.equal(element("jd-percent").textContent,"99%");
  assert.match(element("jd-eta-text").textContent,/Нет подтверждения.*0,32 ГБ/);
  assert.match(element("jd-scan-note").textContent,/нет данных/);
  assert.doesNotMatch(element("jd-ledger-rows").innerHTML,/при запуске/);
  assert.equal(context.reportSize({unknown_sizes:1,bytes:0}),"—");
  assert.equal(context.jobProgress({...job,transfer_bytes:0}),99);
  assert.equal(context.jobProgress({...job,skipped_items:job.total_items}),null);
  element("jd-info").click();
  assert.equal(element("jd-files").open,false);
  jobs=[];
  await context.refreshJobs();
}

async function test() {
  testPageEntrance();
  testJobLayout();
  await testStableEstimate();
  await testUploadReport();
  assert.equal(context.formatTimeLeft(0.2), "менее одной минуты");
  assert.equal(context.formatTimeLeft(59.99), "менее одной минуты");
  assert.equal(context.formatTimeLeft(60), "примерно 1 минута");
  assert.equal(context.formatTimeLeft(120), "примерно 2 минуты");
  assert.equal(context.formatTimeLeft(11 * 60), "примерно 11 минут");
  assert.equal(context.formatTimeLeft(3600), "примерно 1 час");
  assert.equal(context.formatTimeLeft(2 * 3600 + 21 * 60), "примерно 2 часа 21 минута");
  assert.equal(context.formatTimeLeft(12 * 3600), "примерно 12 часов");
  assert.equal(context.formatTimeLeft(25 * 3600 + 59 * 60), "примерно 25 часов 59 минут");
  assert.equal(context.formatTimeLeft(3599), "примерно 1 час");
  const pending = {...upload, queued_bytes: 600, queued_items: 2, failed_items: 1};
  const rates = {speed_bps: 0, average_bps: 1};
  const partial = [{bytes_done: 60}, {bytes_done: 120}];
  assert.equal(context.jobTimeLeft(pending, rates, partial), "До завершения — примерно 7 минут");
  assert.equal(context.jobTimeLeft({...download, queued_bytes: 600}, rates, [{bytes_done: 555}]),
               "До завершения — менее одной минуты");
  for (const status of ["paused", "paused_auth", "completed", "cancelled", "ready"]) {
    assert.equal(context.jobTimeLeft({...pending, status}, rates, []), "");
  }
  for (const network_state of ["offline", "server_wait", "recovering"]) {
    assert.equal(context.jobTimeLeft(pending, {...rates, network_state}, partial), "");
  }
  assert.equal(context.jobTimeLeft(pending, {...rates, awaiting_confirmation: 2}, []), "");
  assert.equal(context.jobTimeLeft(pending, rates, [{bytes_done: 600}]), "");
  await context.refreshJobs();
  assert.equal(element("jobs-empty").hidden, false);
  jobs = [upload];
  await context.refreshJobs();
  Object.assign(upload.runtime, {auto_concurrency: true, transfer_limit: 3});
  context.renderSelectedJob();
  assert.ok(!html.includes("jd-remaining"));
  assert.ok(!html.includes("jd-offline-banner"));
  const dot = element("jd-health");
  const checkHealth = (state, label) => {
    assert.equal(dot.hidden, false);
    assert.equal(dot["data-state"], state);
    assert.match(dot["aria-label"], label);
  };
  checkHealth("ok", /штатно/);
  assert.equal(element("jd-meta").textContent, "Загрузка");
  upload.runtime.auto_concurrency = false;
  context.renderSelectedJob();
  assert.equal(element("jobs-list").hidden, true);
  assert.equal(element("jd-title").textContent, "Лето → iCloud");
  assert.equal(element("jd-percent").textContent, "60%");
  assert.equal(element("jd-file-count").textContent, "144 из 240 файлов");
  context.updateRuntime({job_id:upload.id, runtime:{
    transfer_limit:2, auto_concurrency:true, auto_hold_sec:881
  }});
  assert.equal(element("jd-meta").textContent, "Загрузка");
  assert.equal(element("jd-eta-text").textContent, "Оцениваем время до завершения…");
  assert.equal(reads, 0);

  const first = {item_id:1, filename:"<demo>.mov", total_bytes:100, bytes_done:25, speed_bps:1024};
  const second = {...first, item_id:2, bytes_done:80, speed_bps:2048};
  const host = element("jd-transfers");
  const update = runtime => context.updateRuntime({job_id:upload.id, runtime});
  update({transfers:[first, second], speed_bps:1572864, average_bps:3072});
  assert.ok(!element("jd-eta").hidden);
  assert.equal(element("jd-eta-text").textContent, "До завершения — менее одной минуты");
  assert.equal(host.children.length, 2);
  const [a,b] = host.children;
  assert.equal(a.children[0].textContent, "<demo>.mov");
  assert.equal(a.children[2].textContent, "1,0 КиБ/с");
  assert.equal(b.children[2].textContent, "2,0 КиБ/с");
  assert.equal(a.children[3].firstElementChild.style.width, "25%");
  assert.equal(b.children[3].firstElementChild.style.width, "80%");
  assert.equal(element("jd-meta").textContent, "Загрузка · В среднем 3,0 КиБ/с");
  assert.equal(element("jd-percent").textContent, "60%");
  context.updateRuntime({job_id:"other", runtime:{transfers:[]}});
  assert.equal(host.children.length, 2);
  update({transfers:[{...second,bytes_done:100}]});
  assert.equal(host.children.length, 1);
  assert.equal(host.children[0], b);
  assert.equal(b.children[2].textContent, "Ждём iCloud");
  update({transfers:[second], awaiting_confirmation:2, speed_bps:0, average_bps:3072});
  assert.equal(host.children[0], b);
  assert.equal(b.children[2].textContent, "2,0 КиБ/с");
  assert.equal(element("jd-meta").textContent, "Загрузка · В среднем 3,0 КиБ/с");
  update({transfers:[], awaiting_confirmation:3, current_file:"previous.mov"});
  checkHealth("ok", /Ждём подтверждения/);
  assert.ok(host.hidden && !host.children.length);
  assert.ok(element("jd-activity-text").hidden);
  assert.equal(element("jd-meta").textContent, "Загрузка");
  assert.equal(element("jd-percent").textContent, "60%");
  context.renderRuntime({...upload, total_items:1, skipped_items:0, completed_items:0,
    runtime:{transfers:[], awaiting_confirmation:1}});
  assert.equal(element("jd-percent").textContent, "99%");
  context.renderSelectedJob();
  assert.equal(element("jd-percent").textContent, "60%");
  assert.equal(element("jd-meta").textContent, "Загрузка");
  update({transfers:[], network_state:"server_wait", http_status:503, retry_in_sec:14.6});
  assert.ok(!element("jd-eta").hidden);
  assert.equal(element("jd-eta-text").textContent, "До завершения — менее одной минуты");
  assert.equal(element("jd-meta").textContent, "Загрузка");
  assert.ok(host.hidden && !host.children.length);
  checkHealth("warning", /код 503.*15 с/);
  context.updateRuntime({job_id:"other", runtime:{network_state:"online"}});
  checkHealth("warning", /503/);
  update({network_state:"server_wait", http_status:503, retry_in_sec:0.2});
  checkHealth("warning", /503.*1 с/);
  for (const http_status of [421, 429]) {
    update({network_state:"server_wait", http_status, retry_in_sec:5});
    checkHealth("warning", new RegExp("ограничил.*" + http_status));
  }
  update({network_state:"recovering"});
  checkHealth("warning", /одной передачей.*503/);
  update({network_state:"offline", http_status:502});
  checkHealth("warning", /502.*автоматически/);
  update({network_state:"online", speed_bps:0});
  checkHealth("ok", /штатно/);
  update({network_state:"auth_expired"});
  checkHealth("error", /Войдите/);
  update({audit_phase:"final"});
  checkHealth("ok", /сверка/);
  assert.match(element("jd-activity-text").textContent, /Проверяем результат/);
  assert.ok(!element("jd-eta").hidden);
  assert.equal(element("jd-eta-text").textContent, "До завершения — менее одной минуты");
  const show = (status, runtime = {}, extra = {}) => context.renderRuntime({...upload, status, runtime, ...extra});
  for (const status of ["ready", "paused", "cancelled"]) {
    show(status, {network_state:"server_wait", http_status:503});
    assert.ok(dot.hidden);
  }
  show("paused_auth");
  checkHealth("error", /Войдите/);
  show("paused", {worker_failed:true});
  checkHealth("error", /внутренней ошибки/);
  show("paused", {audit_failed:true});
  checkHealth("error", /Сверка не завершена/);
  upload.failed_items = 1;
  const retry = element("btn-retry-all-q"), waiting = element("jd-retry-wait");
  update({audit_phase:"prepare"});
  assert.equal(retry.hidden, false);
  assert.equal(retry.textContent, "Повторить после сверки (1)");
  await retry.click();
  assert.equal(posts.pop(), "/api/jobs/job1/retry-failed");
  assert.equal(bodies.pop(), undefined);
  assert.match(context.lastToast, /после сверки.*1/);
  for (const runtime of [{audit_phase:"final"}, {audit_phase:"prepare", review_only:true}]) {
    update(runtime);
    assert.ok(retry.hidden && !waiting.hidden);
  }
  update({});
  assert.ok(!retry.hidden && waiting.hidden);
  assert.equal(retry.textContent, "Повторить все (1)");
  checkHealth("warning", /продолжается/);
  upload.failed_items = 0;
  show("completed", {}, {failed_items:3, completed_items:0});
  checkHealth("error", /ни одного файла/);
  show("completed", {}, {audit:{missing:1}});
  checkHealth("warning", /результат сверки/);
  update({network_state:"online"});
  checkHealth("ok", /штатно/);

  await element("jd-toggle-btn").click();
  assert.deepEqual(posts, ["/api/jobs/job1/pause"]);
  element("jd-cancel").click();
  assert.equal(posts.length, 1);
  element("jd-cancel-no").click();
  element("jd-cancel-yes").click();
  assert.equal(posts.length, 1);

  upload.status = "completed";
  upload.failed_items = 1;
  jobs.push(download);
  await context.refreshJobs();
  assert.equal(element("jd-errors").hidden, false);
  checkHealth("warning", /Не удалось скопировать 1 файл/);
  assert.equal(element("jd-close").hidden, false);
  assert.equal(element("job-detail-panel")["data-result"], "");
  assert.equal(element("jobs-list").hidden, false);
  assert.match(element("jobs-list").innerHTML, /&lt;demo&gt;/);
  items = [{filename: "<file>", primary_path: "demo", last_error_user_message: "Нет места", last_error_message: "debug"}];
  element("jd-show-errors").click();
  await context.renderJobItems();
  assert.equal(state.subtab, "quarantine");
  assert.match(element("jd-tbody").innerHTML, /Нет места/);
  assert.doesNotMatch(element("jd-tbody").innerHTML, /debug|<file>/);
  assert.doesNotMatch(element("jd-tbody").innerHTML, /data-resend/);
  const resend = {dataset: {resend: "42"}, addEventListener(name, cb) { this[name] = cb; }};
  element("jd-tbody").querySelectorAll = sel => sel === "[data-resend]" ? [resend] : [];
  items = [{...items[0], id: 42, upload_uncertain: true, last_error_code: "UploadUnconfirmed"}];
  await context.renderJobItems();
  assert.match(element("jd-tbody").innerHTML, /data-resend="42"/);
  context.window = {confirm: () => false};
  resend.click();
  assert.equal(posts.length, 1);
  context.window.confirm = () => true;
  resend.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(posts.pop(), "/api/jobs/job1/retry-failed");
  assert.equal(JSON.stringify(bodies.pop()), '{"item_ids":[42],"confirm_resend":true}');
  element("jd-tbody").querySelectorAll = () => [];

  let release;
  delayed = new Promise(resolve => { release = resolve; });
  const stale = context.renderJobItems();
  element("jd-close").click();
  assert.equal(element("jd-close")["aria-expanded"], "true");
  context.selectJob("job2");
  await context.refreshJobs();
  assert.equal(element("jd-close").hidden, true);
  await element("jd-close-yes").click();
  assert.equal(posts.length, 1);
  release({items, total: 1});
  await stale;
  delayed = null;
  assert.equal(element("jd-tbody").innerHTML, "");
  assert.equal(element("jd-files").open, false);
  assert.equal(element("jd-title").textContent, "iCloud → <demo>");
  assert.equal(element("jd-percent").textContent, "40%");
  context.updateRuntime({job_id:download.id, runtime:{...download.runtime, awaiting_confirmation:2}});
  assert.equal(element("jd-meta").textContent, "Скачивание");
  context.updateRuntime({job_id:download.id, runtime:{...download.runtime, speed_bps:0, average_bps:2048}});
  assert.equal(element("jd-meta").textContent, "Скачивание · В среднем 2,0 КиБ/с");
  assert.equal(element("jd-percent").textContent, "40%");
  context.jdActivity("demo.mov", 100, 100);
  assert.equal(element("jd-percent").textContent, "99%");
  assert.equal(element("job-detail-panel")["data-result"], "");
  Object.assign(download, {status:"completed", completed_items:1, transferred_bytes:100});
  context.renderSelectedJob();
  assert.equal(element("job-detail-panel")["data-result"], "success");
  checkHealth("ok", /завершено/);
  assert.equal(element("jd-close").hidden, false);
  element("jd-close").click();
  element("jd-close-no").click();
  await element("jd-close-yes").click();
  assert.equal(posts.length, 1);
  Object.assign(download, {status:"running", completed_items:0, transferred_bytes:0});
  context.renderSelectedJob();
  assert.equal(element("job-detail-panel")["data-result"], "");
  items = [{filename: "demo.mov", status: "queued", remote_asset_id: "technical-id"}];
  element("jd-files").open = true;
  await context.renderJobItems();
  assert.match(element("jd-tbody").innerHTML, /В очереди/);
  assert.doesNotMatch(element("jd-tbody").innerHTML, /technical-id|queued/);
  element("jd-report").click();
  assert.match(element("jd-tbody").innerHTML, /format=csv/);
  assert.match(element("jd-tbody").innerHTML, /format=json/);
  element("jd-cancel").click();
  element("jd-cancel-yes").click();
  assert.deepEqual(posts, ["/api/jobs/job1/pause", "/api/jobs/job2/cancel"]);
  await new Promise(resolve => setImmediate(resolve));
  download.status = "cancelled";
  await context.refreshJobs();
  assert.equal(element("jd-close").hidden, false);
  await removeTask("DELETE");
  assert.equal(posts.at(-1), "/api/jobs/job2/close");
  assert.equal(state.selectedJobId, "job1");
  assert.equal(element("nav-jobs-count").textContent, "1");
  await removeTask("УДАЛИТЬ");
  assert.equal(posts.at(-1), "/api/jobs/job1/close");
  assert.equal(state.selectedJobId, null);
  assert.equal(element("nav-jobs-count").textContent, "0");
  assert.equal(element("jobs-empty").hidden, false);
  assert.equal(element("job-detail-panel").hidden, true);
}
test().catch(error => { console.error(error); process.exitCode = 1; });
