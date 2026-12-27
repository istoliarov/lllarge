// Exercise the actual copy controls with an in-memory DOM and no network or picker.
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const html = fs.readFileSync(process.argv[2], "utf8");
const controls = new Map();
function el(id) {
  if (!controls.has(id)) {
    assert.ok(html.includes(`id="${id}"`), id);
    const span = {};
    controls.set(id, {
      value: "", style: {}, hidden: false,
      addEventListener(event, cb) { this[event] = cb; },
      setAttribute(k, v) { this[k] = v; },
      removeAttribute(k) { delete this[k]; },
      querySelector() { return span; },
      replaceChildren() { this.innerHTML = ""; },
      querySelectorAll(selector) {
        if (selector !== "button") return [];
        return this.buttons = Array.from(this.innerHTML.matchAll(/<button/g),
          () => ({addEventListener(event, cb) { this[event] = cb; }}));
      },
      showModal() { this.open = true; },
    });
  }
  return controls.get(id);
}
const panel = {};
const state = {selectedRemoteIds: new Map(), remoteTotal: 12, dlFilter: {}};
const calls = [];
let selection = [];
let failStart = false, duringScan = null;
const summary = {
  job_id: "plan", discovered_files: 2, discovered_bytes: 200,
  in_batch_duplicate_count: 1, in_batch_duplicate_bytes: 100,
  remote_duplicate_count: 0, remote_duplicate_bytes: 0,
  local_db_duplicate_count: 0, local_db_duplicate_bytes: 0,
  to_transfer_count: 1, to_transfer_bytes: 100, live_pairs_to_transfer: 0,
  quota_available_bytes: null, quota_sufficient: true, catalog_total: 0,
  catalog_refreshed: true, unverified_upload_files: 0,
};
const ctx = vm.createContext({
  state, settingsWrites: Promise.resolve(), copyAccount:"mock",
  document: {getElementById: el, querySelector: () => panel, querySelectorAll: () => []},
  selectJob() {}, openPage() {}, toast() {}, renderPages() {},
  async api(path, request = {}) {
    calls.push({path, body:request.body});
    if (path === "/api/fs/pick") return {paths:selection};
    if (path.includes("tab=skips")) return {items:[
      {primary_path:"Y:/test/<copy>.jpg", duplicate_of_path:"X:/test/frame.jpg"},
    ]};
    if (path.includes("/dry-run/")) {
      if (duringScan) await duringScan();
      return summary;
    }
    assert.equal(path, "/api/jobs/plan/start");
    if (failStart) throw new Error("Quota changed");
    return {};
  },
});
function run(from, until) {
  const a = html.indexOf(from), b = html.indexOf(until, a);
  assert.ok(a >= 0 && b > a);
  vm.runInContext(html.slice(a, b), ctx);
}
run("function fmtBytes(", "function renderPages(");
run("const jdPlurals =", "function jdTitle(");
run("const ui = id =>", "// Windows installation.");
run("let storageRequest =", "// Serialize small preference updates");
const press = id => el(id).click({currentTarget:el(id)});
const starts = () => calls.filter(c => c.path.endsWith("/start")).length;
function enableAutoStart() {
  const toggle = el("up-auto-start");
  assert.equal(toggle.checked, false);
  toggle.checked = true;
  toggle.change();
  assert.equal(el("btn-run-dryrun").textContent, "Проверить и загрузить");
}
async function test() {
  const usage = {catalog_bytes: 1048576, database_bytes: 3145728, objects: 14000, estimated:true,
    checked_at:new Date(Date.now()-7200000).toISOString(), verified_at:new Date().toISOString(),
    automatic:true, confirmed:true, next_check_at:"2026-01-01T12:00:00Z"};
  ctx.showStorage({...usage, refreshing:true, processed:128});
  assert.equal(el("storage-index").textContent, "≈ 1,0 МБ");
  assert.equal(el("storage-database").textContent, "3,0 МБ");
  assert.equal(el("storage-count").textContent.replace(/\s/g,""), "14000объектов");
  assert.match(el("storage-status").textContent, /128/);
  assert.equal(el("storage-progress").hidden, false);
  assert.equal(el("storage-refresh").disabled, true);
  ctx.indexProgress({count:256, verifying:0});
  assert.equal(el("drawer-index-label").textContent, "Индексация · 256");
  ctx.indexProgress({count:256, verifying:3});
  assert.match(el("storage-status").textContent, /№ 3/);
  assert.match(el("drawer-index-label").textContent, /Сверка/);
  ctx.showStorage({...usage, estimated:false, failed:true});
  assert.equal(el("storage-index").textContent, "1,0 МБ");
  assert.match(el("storage-status").textContent, /сохранены/);
  assert.match(el("drawer-index-dot").className, /err/);
  ctx.showStorage({...usage, needs_login:true});
  assert.equal(el("storage-refresh").textContent, "Войти");
  assert.equal(el("storage-next").textContent, "После входа");
  ctx.showStorage({...usage, deferred:true});
  assert.equal(el("storage-next").textContent, "После текущей операции");
  ctx.showStorage({...usage, automatic:false, confirmed:false});
  assert.equal(el("storage-state").textContent, "Вручную");
  ctx.showStorage(usage);
  assert.equal(ctx.nextIndexCheck(usage, Date.parse("2026-01-01T11:13:00Z")), "Через 47 мин");
  assert.equal(el("storage-status").hidden, true);
  assert.notEqual(el("storage-time").textContent, "—");
  assert.notEqual(el("storage-time").textContent, el("storage-full").textContent);
  assert.equal(el("drawer-index-label").textContent, "Индекс · Актуален");
  assert.equal(el("storage-progress").hidden, true);
  let destination, scrolled = false;
  ctx.openPage = name => { destination = name; };
  el("storage-card").focus = () => {};
  el("storage-card").scrollIntoView = () => { scrolled = true; };
  press("drawer-index");
  assert.equal(destination, "settings");
  assert.ok(scrolled);
  const original = ctx.api;
  let requests = 0;
  ctx.api = async (path, opts) => {
    if (path === "/api/storage") return usage;
    assert.equal(path, "/api/remote/sync-index");
    assert.equal(opts.method, "POST");
    requests++;
    return {indexed:14000};
  };
  await Promise.all([press("storage-refresh"), press("storage-refresh")]);
  assert.equal(requests, 1);
  assert.equal(el("storage-refresh").disabled, false);
  ctx.api = original;
  assert.equal(el("up-auto-start").checked, false);
  for (const paths of [["X:/test"], ["Y:/test"], ["X:/test"], []]) {
    selection = paths;
    await press("btn-pick-folder");
  }
  selection = ["frame;1.jpg", "demo.jpg"];
  await press("btn-pick-files");
  assert.equal(el("up-list").buttons.length, 4);
  el("up-list").buttons[3].click();
  el("up-path").value = "Z:/archive; X:/test";
  el("up-path").input();
  assert.ok(calls.every(c => c.path === "/api/fs/pick"));
  await press("btn-run-dryrun");
  assert.equal(starts(), 0);
  assert.deepEqual([...calls.at(-1).body.paths], ["X:/test","Y:/test","frame;1.jpg","Z:/archive"]);
  assert.equal(calls.at(-1).body.preview, true);
  assert.equal(calls.filter(c => c.path.includes("/dry-run/")).length, 1);
  assert.equal(el("dr-quota-badge").querySelector("span").textContent, "Место не проверено");
  assert.equal(el("btn-verify-content").hidden, true);
  assert.equal(el("dr-skipped").textContent, "Пропустим 1 копию");
  el("dr-duplicates").open = true;
  await el("dr-duplicates").toggle();
  assert.match(el("dr-skip-list").innerHTML, /&lt;copy&gt;/);
  assert.match(el("dr-skip-list").innerHTML, /Совпадает с X:/);
  await press("btn-change-source");
  assert.equal(el("up-list").buttons.length, 4);
  await press("btn-clear-sources");
  assert.equal(el("btn-run-dryrun").disabled, true);
  assert.equal(state.lastDryRunJobId, null);
  assert.equal(el("btn-start-from-dryrun").disabled, true);
  summary.quota_available_bytes = 3;
  summary.quota_sufficient = false;
  await press("btn-pick-files");
  await press("btn-run-dryrun");
  assert.equal(el("btn-start-from-dryrun").disabled, true);
  summary.quota_available_bytes = 500;
  summary.quota_sufficient = true;
  await press("btn-change-source");
  await press("btn-run-dryrun");
  assert.equal(starts(), 0);
  assert.equal(el("btn-start-from-dryrun").disabled, false);
  await Promise.all([press("btn-start-from-dryrun"), press("btn-start-from-dryrun")]);
  assert.equal(starts(), 1);
  assert.equal(state.lastDryRunJobId, null);
  assert.equal(panel.inert, false);
  assert.equal(el("up-selection").hidden, true);

  el("dl-target").value = "synthetic";
  const dialog = el("confirm-download");
  const cancelled = press("btn-start-download");
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(dialog.open);
  assert.match(el("dl-heading").textContent, /12/);
  dialog.close();
  await cancelled;
  assert.equal(starts(), 1);
  assert.ok(!calls.some(c => c.path.endsWith("/download")));

  state.selectedRemoteIds.set("chosen", 100);
  state.catalogRevision = "version";
  await press("btn-start-download");
  assert.equal(calls.at(-2).body.catalog_revision, "version");
  assert.deepEqual([...calls.at(-2).body.remote_asset_ids], ["chosen"]);
  assert.equal(starts(), 2);
  const all = press("btn-start-download");
  await new Promise(resolve => setImmediate(resolve));
  dialog.returnValue = "start";
  dialog.close();
  await all;
  assert.equal(calls.at(-2).body.remote_asset_ids, null);
  assert.equal(starts(), 3);

  selection = ["X:/one", "Y:/two"];
  await press("btn-pick-folder");
  enableAutoStart();
  assert.equal(starts(), 3);
  const before = calls.length;
  await Promise.all([press("btn-run-dryrun"), press("btn-run-dryrun")]);
  assert.deepEqual(calls.slice(before).map(c => c.path), [
    "/api/jobs/dry-run/upload", "/api/jobs/plan/start"
  ]);
  assert.deepEqual([...calls[before].body.paths], selection);
  assert.equal(calls[before].body.preview, true);
  assert.equal(calls[before].body.verify_content, false);
  assert.equal(state.lastDryRunJobId, null);
  assert.equal(el("up-auto-start").checked, false);
  assert.equal(el("btn-run-dryrun").textContent, "Проверить");
  assert.equal(el("btn-run-dryrun").disabled, true);

  await press("btn-pick-folder");
  for (const change of [{to_transfer_count:0}, {quota_sufficient:false}, {catalog_refreshed:false},
                        {quota_available_bytes:null}, {unreadable_count:1}]) {
    const original = {...summary};
    Object.assign(summary, change);
    enableAutoStart();
    await press("btn-run-dryrun");
    assert.equal(starts(), 4);
    assert.equal(el("dryrun-result").hidden, false);
    assert.equal(el("up-auto-start").checked, false);
    await press("btn-change-source");
    delete summary.unreadable_count;
    Object.assign(summary, original);
  }
  enableAutoStart();
  summary.unverified_upload_files = 1;
  await press("btn-run-dryrun");
  assert.equal(starts(), 4);
  assert.equal(el("btn-verify-content").hidden, false);
  summary.unverified_upload_files = 0;
  await press("btn-verify-content");
  assert.equal(calls.at(-1).body.verify_content, true);
  assert.equal(el("btn-verify-content").hidden, true);
  assert.equal(starts(), 4);
  await press("btn-change-source");
  enableAutoStart();
  duringScan = () => vm.runInContext("resetPlan()", ctx);
  await press("btn-run-dryrun");
  assert.equal(starts(), 4);
  assert.equal(state.lastDryRunJobId, null);
  duringScan = null;
  enableAutoStart();
  failStart = true;
  await press("btn-run-dryrun");
  assert.equal(starts(), 5);
  assert.equal(el("copy-error").hidden, false);
  assert.equal(el("dryrun-result").hidden, false);
  assert.equal(state.lastDryRunJobId, "plan");
  failStart = false;
  await press("btn-change-source");
  await press("btn-run-dryrun");
  assert.equal(starts(), 5);
  assert.equal(el("dryrun-result").hidden, false);
}
test().catch(e => { console.error(e); process.exitCode = 1; });
