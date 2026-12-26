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
      querySelectorAll() { return []; },
      showModal() { this.open = true; },
    });
  }
  return controls.get(id);
}
const panel = {};
const state = {selectedRemoteIds: new Map(), remoteTotal: 12, dlFilter: {}};
const calls = [];
const summary = {
  job_id: "plan", discovered_files: 2, discovered_bytes: 200,
  in_batch_duplicate_count: 1, in_batch_duplicate_bytes: 100,
  remote_duplicate_count: 0, remote_duplicate_bytes: 0,
  local_db_duplicate_count: 0, local_db_duplicate_bytes: 0,
  to_transfer_count: 1, to_transfer_bytes: 100, live_pairs_to_transfer: 0,
  quota_available_bytes: null, quota_sufficient: true, catalog_total: 0,
};
const ctx = vm.createContext({
  state, settingsWrites: Promise.resolve(),
  document: {getElementById: el, querySelector: () => panel, querySelectorAll: () => []},
  selectJob() {}, openPage() {}, toast() {},
  async api(path, request) {
    calls.push({path, body:request.body});
    if (path === "/api/fs/pick") return {paths:["frame;1.jpg", "demo.jpg"]};
    if (path.includes("/dry-run/")) return summary;
    assert.equal(path, "/api/jobs/plan/start");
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
const press = id => el(id).click({currentTarget:el(id)});
const starts = () => calls.filter(c => c.path.endsWith("/start")).length;
async function test() {
  await press("btn-pick-files");
  assert.equal(starts(), 0);
  assert.deepEqual(calls[1].body.paths, ["frame;1.jpg", "demo.jpg"]);
  assert.equal(calls[1].body.preview, true);
  assert.equal(el("dr-quota-badge").querySelector("span").textContent, "Место не проверено");
  assert.equal(el("btn-refresh-plan").hidden, false);
  assert.equal(el("dr-skipped").textContent, "Пропустим 1 копию");
  el("up-path").input();
  assert.equal(state.lastDryRunJobId, null);
  assert.equal(el("btn-start-from-dryrun").disabled, true);
  summary.quota_available_bytes = 3;
  summary.quota_sufficient = false;
  await press("btn-pick-files");
  assert.equal(el("btn-start-from-dryrun").disabled, true);
  summary.quota_available_bytes = 500;
  summary.quota_sufficient = true;
  await press("btn-pick-files");
  assert.equal(starts(), 0);
  assert.equal(el("btn-start-from-dryrun").disabled, false);
  await Promise.all([press("btn-start-from-dryrun"), press("btn-start-from-dryrun")]);
  assert.equal(starts(), 1);
  assert.equal(state.lastDryRunJobId, null);
  assert.equal(panel.inert, false);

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
  await press("btn-start-download");
  assert.deepEqual([...calls.at(-2).body.remote_asset_ids], ["chosen"]);
  assert.equal(starts(), 2);
  const all = press("btn-start-download");
  await new Promise(resolve => setImmediate(resolve));
  dialog.returnValue = "start";
  dialog.close();
  await all;
  assert.equal(calls.at(-2).body.remote_asset_ids, null);
  assert.equal(starts(), 3);
}
test().catch(e => { console.error(e); process.exitCode = 1; });
