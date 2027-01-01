// Synthetic Smart Switch sources, isolated DOM, no network.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = process.argv[2];
const html = fs.readFileSync(source, "utf8");
const nodes = new Map();
const el = id => {
  if (!nodes.has(id)) {
    assert.ok(html.includes(`id="${id}"`), id);
    const span = {};
    nodes.set(id, {
      id, value:"", checked:false, disabled:false, dataset:{}, options:[], children:[], style:{},
      addEventListener(name, callback) { this[name] = callback; },
      replaceChildren() { this.innerHTML = ""; },
      querySelector() { return span; },
      querySelectorAll() { return []; },
      setAttribute(k,v) { this[k] = v; },
      removeAttribute(k) { delete this[k]; },
      add(option) { this.options.push(option); },
      focus() { this.focused = true; },
      showModal() { this.open = true; },
      close() { this.open = false; },
    });
  }
  return nodes.get(id);
};
const calls = [];
const sourceInfo = {
  backups:[{id:"one",label:"<backup>",path:"X:/one",photos:4,videos:1,bytes:15000,
    folders:["DCIM/Camera","<sample>"],favorites:1,has_origins:true,warnings:["protected"]}],
  capabilities:{albums:false,favorites:false,clips:true,live_photo:false,dates:true}, ordinary_count:4,
};
const summary = {
  job_id:"task",discovered_files:3,discovered_bytes:15000,to_transfer_count:2,
  live_pairs_to_transfer:0, to_transfer_bytes:13000,quota_available_bytes:20000,quota_sufficient:true,
  previous_duplicate_files:0,in_batch_duplicate_files:1,catalog_refreshed:true,catalog_total:12,
  unverified_upload_files:0,smart_switch:{revision:"rev+1",requires_review:true,
    photos:2,videos:1,origins:1,favorites:1,clips:0,motion_photos:1,conflicts:1,actions:0,undated:1,
    exclusions:{smart_size:1},warnings:["date_conflict"]},
};
const entry = {id:21,path:"X:/<photo>.jpg",backup_id:"one",folder:"<sample>",origin:false,favorite:true,
  captured_at:"2021-01-02T10:00:00.000Z",date_source:"taken",size_bytes:8000,alternate_dates:["2020-01-01T00:00:00Z"],
  warnings:["date_conflict"],motion:true,status:"queued"};
const target = "X:/Destination;with semicolon";
const live = {created:1,existing:0,failed:0,skipped:0,estimated:1,bytes:8000,
  target_dir:target + "/Live Photos",issues:[]};
let resolveSlow, resolveExport, stale = false, slowExport = false, picked = [target];
const state = {selectedRemoteIds:new Map(), jobs:[], remoteTotal:0};
const ctx = vm.createContext({
  state, AbortController, URLSearchParams, clearTimeout, setTimeout, structuredClone,
  settingsWrites:Promise.resolve(),window:{confirm:()=>true},
  document:{getElementById:el, querySelector:()=>({}), querySelectorAll:()=>[]},
  Option:function(name,value){ this.label=name; this.value=value; this.dataset={}; },
  openPage(){},selectJob(){},renderPages(){},toast(){},refreshJobs(){},jdStatuses:{},
  async api(url, args={}) {
    calls.push({url, ...args});
    if (url === "/api/upload/sources") {
      if (args.body.paths[0] === "slow") return new Promise(resolve => { resolveSlow = resolve; });
      if (args.body.paths[0] === "ordinary") return {backups:[]};
      return sourceInfo;
    }
    if (url === "/api/upload/albums") return {albums:{existing:"<album>",a:"Twin",b:"Twin"}};
    if (url === "/api/fs/pick") return {paths:picked};
    if (url === "/api/upload/live-photos" || url === "/api/jobs/task/smart-switch/live-photos") {
      if (slowExport) return new Promise(resolve => { resolveExport = resolve; });
      if (args.body.target_dir === "unsafe") throw new Error("Choose a different folder");
      return live;
    }
    if (url === "/api/jobs/dry-run/upload") return summary;
    if (url === "/api/jobs/task/start?smart_revision=rev%2B1") {
      if (stale) throw Object.assign(new Error("stale"), {status:409});
      return {};
    }
    if (url.startsWith("/api/jobs/task/smart-switch?")) return {total:1,items:[entry]};
    if (url.startsWith("/api/jobs/task/exclusions?")) return {total:1,items:[{path:"<skipped>.jpg",size_bytes:56}]};
    if (url.startsWith("/api/smart-switch/collections?")) return {total:1,items:[entry]};
    if (url === "/api/smart-switch/collections" && args.method === "DELETE") return {cleared:1};
    if (url === "/api/jobs/task/smart-switch/recheck") return {summary:summary.smart_switch};
    throw new Error(`Unexpected URL ${url}`);
  },
});
ctx.jd=el;
for (const name of ["format","selection","copy","report","smart-switch","smart-live","smart-review"]) {
  vm.runInContext(fs.readFileSync(path.join(path.dirname(source), name + ".js"), "utf8"), ctx);
}
const flush = () => new Promise(resolve => setImmediate(resolve));
const click = id => el(id).click({currentTarget:el(id)});
const add = async path => { ctx.addSources([path]); await flush(); };
const changed = field => el("ss-picker").change({target:el(field)});
const starts = () => calls.filter(r => r.url.includes("/start")).length;
const exportsMade = () => calls.filter(r => r.url.endsWith("/live-photos"));
const rowClick = (ss, checked) => {
  const card = {dataset:{row:"0"}};
  const action = {dataset:{ss},checked,closest:()=>card};
  return el("ss-rows").click({target:{closest:()=>action}});
};
const plan = () => calls.filter(r => r.url.endsWith("/dry-run/upload")).at(-1).body;
async function localExport() {
  assert.equal(el("ss-motion").value,"original");
  assert.ok(!html.includes('id="ss-live"'));
  assert.equal(el("ss-export").disabled,false);
  el("ss-media").value="video";
  changed("ss-media");
  assert.equal(el("ss-export").disabled,true);
  el("ss-media").value="photo";
  changed("ss-media");
  await click("ss-export");
  assert.equal(el("ss-live-dialog").open,true);
  assert.equal(el("ss-live-start").disabled,true);
  picked = [];
  await click("ss-live-pick");
  assert.equal(calls.at(-1).body.mode,"folder");
  assert.equal(el("ss-live-start").disabled,true);
  el("ss-live-path").value="unsafe";
  el("ss-live-path").input();
  await click("ss-live-start");
  assert.match(el("ss-live-status").textContent,/different folder/);
  picked = [target];
  await click("ss-live-pick");
  assert.equal(el("ss-live-path").value,target);
  assert.equal(el("ss-live-start").disabled,false);
  live.failed=2;
  live.issues=[{filename:"<file>.jpg",reason:"unsupported"},{filename:"x.jpg",reason:"conflict"}];
  await click("ss-live-start");
  assert.equal(calls.at(-1).url,"/api/upload/live-photos");
  assert.equal(calls.at(-1).method,"POST");
  assert.equal(calls.at(-1).body.target_dir,target);
  assert.deepEqual([...calls.at(-1).body.paths],["backup"]);
  assert.deepEqual([...calls.at(-1).body.smart_switch.backup_ids],["one"]);
  assert.equal(calls.at(-1).body.smart_switch.media_type,"photo");
  assert.match(el("ss-live-status").textContent,/Создано пар 1/);
  assert.match(el("ss-live-status").textContent,/Ошибок 2/);
  assert.match(el("ss-live-status").textContent,/ключевого кадра 1/);
  assert.ok(el("ss-live-status").textContent.includes(live.target_dir));
  assert.match(el("ss-live-issues").innerHTML,/&lt;file&gt;.*кодек/);
  assert.match(el("ss-live-issues").innerHTML,/x\.jpg.*другие файлы/);
  assert.equal(el("ss-live-start").disabled,false);
  live.failed=0;
  live.issues=[];
  slowExport=true;
  const slow = click("ss-live-start");
  const last = calls.at(-1);
  assert.equal(el("ss-live-start").disabled,true);
  assert.equal(el("ss-live-path").disabled,true);
  await click("ss-live-start");
  assert.equal(last,calls.at(-1));
  await click("ss-live-close");
  assert.equal(last.signal.aborted,true);
  assert.match(el("ss-live-status").textContent,/остановлен/);
  resolveExport(live);
  await slow;
  assert.match(el("ss-live-status").textContent,/остановлен/);
  slowExport=false;
  await click("ss-live-close");
  assert.equal(el("ss-live-dialog").open,false);
  assert.equal(calls.some(r => r.url.includes("dry-run") || r.url.includes("auth")),false);
  assert.equal(starts(),0);
  el("ss-media").value="all";
  changed("ss-media");
}
async function plannedExport(fileId) {
  assert.equal(el("ss-live-dialog").open,true);
  assert.equal(el("ss-live-path").value,"");
  await click("ss-live-pick");
  await click("ss-live-start");
  assert.equal(calls.at(-1).url,"/api/jobs/task/smart-switch/live-photos");
  const body = {...calls.at(-1).body};
  assert.deepEqual(body,fileId ? {target_dir:target,file_id:fileId} : {target_dir:target});
  assert.equal(el("ss-live-start").hidden,true);
  await click("ss-live-close");
}
async function test() {
  ctx.addSources(["slow"]);
  assert.equal(el("btn-run-dryrun").disabled,true);
  await click("ss-stop");
  assert.ok(calls[0].signal.aborted);
  assert.equal(el("ss-retry").hidden,false);
  ctx.clearSources();
  await add("ordinary");
  resolveSlow(sourceInfo);
  await flush();
  assert.equal(el("ss-picker").hidden,true);
  assert.equal(el("btn-run-dryrun").disabled,false);
  ctx.clearSources();
  ctx.setAutoStart(true);
  await add("backup");
  assert.equal(el("ss-picker").hidden,false);
  assert.equal(el("up-auto-start").checked,false);
  assert.equal(el("up-auto-start").disabled,true);
  assert.equal(el("ss-albums").disabled,true);
  assert.equal(el("ss-pair").hidden,true);
  assert.equal(el("ss-pair").disabled,true);
  await localExport();
  assert.equal(el("ss-clip").disabled,false);
  assert.match(el("ss-backups").innerHTML,/&lt;backup&gt;/);
  assert.match(el("ss-backups").innerHTML,/Защищённая папка/);
  assert.equal(el("ss-ordinary-box").hidden,false);
  el("ss-scope").value="custom";
  changed("ss-scope");
  assert.match(el("ss-folders").innerHTML,/&lt;sample&gt;/);
  click("ss-none");
  assert.equal(el("btn-run-dryrun").disabled,true);
  assert.equal(el("ss-export").disabled,true);
  click("ss-all");
  el("ss-from").value="2024-02-18";
  el("ss-to").value="2023-01-01";
  changed("ss-to");
  assert.equal(el("btn-run-dryrun").disabled,true);
  el("ss-to").value="2024-05-01";
  changed("ss-to");
  assert.equal(el("btn-run-dryrun").disabled,false);
  el("ss-origins").checked=true;
  el("ss-motion").value="clip";
  el("ss-offset").value="330";
  el("ss-liked").checked=true;
  el("up-auto-start").checked=true;
  await click("btn-run-dryrun");
  assert.equal(starts(),0);
  assert.equal(plan().smart_switch.include_origins,true);
  assert.equal(plan().smart_switch.include_ordinary,false);
  assert.equal(plan().smart_switch.utc_offset_minutes,330);
  assert.equal(plan().smart_switch.motion,"clip");
  assert.deepEqual([...plan().smart_switch.folders],sourceInfo.backups[0].folders);
  assert.equal(el("ss-summary").hidden,false);
  assert.match(el("ss-counts").innerHTML,/smart_size/);
  assert.match(el("ss-counts").innerHTML,/data-filter="motion"/);
  assert.equal(el("ss-export-plan").hidden,false);
  click("ss-export-plan");
  await plannedExport();
  assert.equal(starts(),0);
  assert.match(el("ss-warnings").textContent,/Даты съёмки/);
  assert.equal(el("btn-start-from-dryrun").disabled,false);
  await click("btn-verify-content");
  assert.equal(plan().verify_content,true);
  assert.equal(plan().smart_switch.favorites_only,true);
  assert.equal(starts(),0);
  click("ss-open-review");
  await flush();
  assert.equal(el("ss-dialog").open,true);
  assert.match(el("ss-rows").innerHTML,/&lt;photo&gt;/);
  el("ss-filter").value = "smart_size";
  await el("ss-filter").change();
  assert.match(calls.at(-1).url,/reason=smart_size/);
  assert.match(el("ss-rows").innerHTML,/&lt;skipped&gt;/);
  el("ss-filter").value = "motion";
  await el("ss-filter").change();
  assert.match(calls.at(-1).url,/filter=motion/);
  assert.match(el("ss-rows").innerHTML,/data-ss="live"/);
  rowClick("live");
  assert.equal(el("ss-live-scope").textContent,entry.path);
  await plannedExport(21);
  assert.equal(el("ss-dialog").open,true);
  entry.item_kind="motion_clip";
  el("ss-filter").value = "clips";
  await el("ss-filter").change();
  assert.doesNotMatch(el("ss-rows").innerHTML,/data-ss="live"/);
  entry.item_kind="media";
  el("ss-filter").value = "all";
  await el("ss-filter").change();
  rowClick("exclude",true);
  rowClick("live");
  assert.equal(el("ss-live-dialog").open,false);
  assert.match(el("ss-feedback").textContent,/примените изменения/);
  assert.equal(el("ss-update").hidden,false);
  await click("ss-update");
  assert.equal(el("ss-dialog").open,false);
  assert.deepEqual([...plan().smart_switch.excluded_files],[entry.path]);
  assert.equal(plan().verify_content,true);
  stale = true;
  await click("btn-start-from-dryrun");
  assert.equal(starts(),1);
  assert.equal(state.lastDryRunJobId,null);
  assert.equal(el("btn-start-from-dryrun").disabled,true);
  stale = false;
  ctx.clearSources();
  sourceInfo.capabilities.albums=true;
  sourceInfo.capabilities.favorites=true;
  sourceInfo.capabilities.live_pair=true;
  await add("backup");
  assert.equal(el("ss-pair").hidden,false);
  assert.equal(el("ss-pair").disabled,false);
  assert.equal(el("ss-motion").value,"original");
  assert.equal(el("ss-pair-hint").hidden,true);
  el("ss-motion").value="pair";
  changed("ss-motion");
  assert.equal(el("ss-pair-hint").hidden,false);
  assert.equal(state.smartSwitch.options(true).motion,"original");
  assert.equal(el("ss-export").disabled,false);
  Object.assign(summary.smart_switch, {motion_photos:2,live_pairs:1,live_fallback:1,live_inferred:1,
    warnings:["live_unsupported","live_inferred"]});
  el("ss-favorites").checked=true;
  changed("ss-favorites");
  assert.equal(el("btn-run-dryrun").disabled,true);
  assert.equal(el("ss-cloud-check").hidden,false);
  el("ss-favorites").checked=false;
  changed("ss-favorites");
  el("ss-albums").checked=true;
  changed("ss-albums");
  assert.equal(el("btn-run-dryrun").disabled,true);
  assert.equal(el("ss-export").disabled,false);
  assert.ok(!calls.some(c => c.url === "/api/upload/albums"));
  el("up-check-remote").click=() => {
    el("up-check-remote").checked=true;
    state.smartSwitch.settings();
  };
  click("ss-enable-cloud");
  await flush();
  assert.equal(el("ss-cloud-check").hidden,true);
  assert.equal(el("btn-run-dryrun").disabled,false);
  assert.match(el("ss-folders").innerHTML,/&lt;album&gt;/);
  assert.match(el("ss-folders").innerHTML,/Twin · b/);
  el("ss-picker").change({target:{dataset:{target:"DCIM/Camera"},value:"id:existing"}});
  el("ss-picker").input({target:{dataset:{name:"<sample>"},value:"   "}});
  assert.equal(el("btn-run-dryrun").disabled,true);
  assert.match(el("ss-notice").textContent,/Введите название/);
  assert.equal(el("ss-export").disabled,false);
  el("ss-picker").change({target:{dataset:{target:"<sample>"},value:"skip"}});
  assert.equal(el("btn-run-dryrun").disabled,false);
  assert.equal(state.smartSwitch.options().album_names["<sample>"],"");
  el("ss-picker").change({target:{dataset:{target:"<sample>"},value:"create"}});
  el("ss-picker").input({target:{dataset:{name:"<sample>"},value:"   <Travel>  "}});
  assert.equal(state.smartSwitch.options(true).albums,false);
  assert.equal(Object.keys(state.smartSwitch.options(true).album_ids).length,0);
  summary.to_transfer_count=0;
  summary.smart_switch.actions=2;
  await click("btn-run-dryrun");
  assert.equal(plan().smart_switch.motion,"pair");
  assert.match(el("ss-actions").textContent,/Пар фото и MOV 1/);
  assert.match(el("ss-actions").textContent,/Останутся в исходном виде 1/);
  assert.match(el("ss-actions").textContent,/ключевого кадра 1/);
  assert.match(el("ss-warnings").textContent,/iCloud отдельно/);
  assert.match(el("ss-warnings").textContent,/исходный файл/);
  assert.match(el("ss-warnings").textContent,/приблизительно/);
  assert.equal(plan().smart_switch.album_names["<sample>"],"<Travel>");
  assert.equal(plan().smart_switch.album_ids["DCIM/Camera"],"existing");
  assert.equal(plan().smart_switch.apply_existing,false);
  entry.album_name="<Travel>";
  entry.item_kind="motion_still";
  click("ss-open-review");
  await flush();
  assert.match(el("ss-rows").innerHTML,/Снимок из пары/);
  assert.match(el("ss-rows").innerHTML,/data-ss="live"/);
  assert.match(el("ss-rows").innerHTML,/data-ss="edit"/);
  assert.match(el("ss-rows").innerHTML,/Новый альбом — &lt;Travel&gt;/);
  entry.item_kind="motion_movie";
  entry.filename="<photo>.MOV";
  await el("ss-filter").change();
  assert.match(el("ss-rows").innerHTML,/Видео MOV из пары/);
  assert.match(el("ss-rows").innerHTML,/<strong>&lt;photo&gt;\.MOV<\/strong>/);
  assert.doesNotMatch(el("ss-rows").innerHTML,/data-ss="(live|preview|edit|exclude)"|Motion Photo|Новый альбом/);
  rowClick("live");
  assert.equal(el("ss-live-dialog").open,false);
  entry.item_kind="motion_still";
  entry.filename="<photo>.jpg";
  entry.album_id="existing";
  await el("ss-filter").change();
  assert.match(el("ss-rows").innerHTML,/Альбом — &lt;album&gt;/);
  click("ss-close");
  assert.equal(el("btn-start-from-dryrun").disabled,false);
  await click("btn-start-from-dryrun");
  assert.equal(starts(),2);
  assert.equal(el("ss-picker").hidden,true);
  assert.equal(el("up-auto-start").disabled,false);
  state.selectedJobId="task";
  const completed = {status:"completed",config_json:JSON.stringify({smart_switch:summary.smart_switch})};
  state.smartReview.renderJob(completed);
  assert.match(el("ss-job-meta").textContent,/Пар фото и MOV 1/);
  assert.doesNotMatch(el("ss-job-meta").textContent,/Подтверждено Live Photo/);
  assert.equal(el("ss-job").hidden,false);
  assert.equal(el("ss-export-job").hidden,false);
  click("ss-export-job");
  await plannedExport();
  assert.equal(exportsMade().length,6);
  assert.ok(state.smartReview.needsReview(completed));
  summary.smart_switch.results = {confirmed_dates:2,different_dates:0,unknown_dates:0,
    confirmed_actions:2,incomplete_actions:0};
  assert.ok(!state.smartReview.needsReview({smart_switch:summary.smart_switch}));
  Object.assign(summary.smart_switch.results,{live_joined:3,live_separate:2,live_unverified:1});
  assert.ok(state.smartReview.needsReview({smart_switch:summary.smart_switch}));
  await click("ss-check-job");
  assert.equal(calls.at(-1).url,"/api/jobs/task/smart-switch/recheck");
  ctx.renderUploadResult({status:"completed",direction:"upload",completed_items:12,
    config_json:JSON.stringify({smart_switch:summary.smart_switch})});
  for (const id of ["ss-job-meta","jd-result-detail"]) {
    assert.match(el(id).textContent,/Подтверждено Live Photo в iCloud 3/);
    assert.match(el(id).textContent,/Пар с двумя отдельными объектами 2/);
    assert.match(el(id).textContent,/Пар без данных об объединении 1/);
  }
  assert.equal(state.smartReview.liveResults({smart_switch:{results:{live_joined:0}}}).length,0);
  await click("ss-job-details");
  assert.doesNotMatch(el("ss-rows").innerHTML,/iCloud подтвердил|Пока нет данных/);
  for (const [status, label] of [
    ["joined", /iCloud подтвердил одну Live Photo/],
    ["separate", /iCloud подтвердил два отдельных объекта/],
    ["unverified", /Пока нет данных/],
  ]) {
    entry.live_status=status;
    entry.item_kind=status === "separate" ? "motion_movie" : "motion_still";
    await el("ss-filter").change();
    assert.match(el("ss-rows").innerHTML,label);
  }
  delete entry.live_status;
  click("ss-close");
  await click("ss-collections");
  assert.doesNotMatch(el("ss-rows").innerHTML,/data-ss="live"/);
  assert.equal(el("ss-forget").hidden,false);
  await click("ss-forget");
  assert.equal(calls.at(-2).method,"DELETE");
  ctx.clearSources();
  assert.equal(el("ss-dialog").open,false);
  assert.equal(state.smartSwitch.offsetString(-210),"-03:30");
  assert.equal(state.smartSwitch.offsetString(345),"+05:45");
}
test().catch(error => { console.error(error); process.exitCode=1; });
