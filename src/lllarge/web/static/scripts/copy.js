document.querySelectorAll("#dir-seg button").forEach(button => button.addEventListener("click", () => {
  const changed = !button.classList.contains("active");
  for (const item of ui("dir-seg").children) {
    item.classList.toggle("active", item === button);
    item.setAttribute("aria-pressed", String(item === button));
  }
  const upload = button.dataset.dir === "upload";
  ui("new-upload").hidden = !upload;
  gallery.syncView(upload);
  if (changed && !reduceMotion.matches) {
    const surface = ui(upload ? "new-upload" : gallery.visible ? "gallery" : "new-download");
    surface.animate([
      {opacity: .42, transform: `translateX(${upload ? -8 : 8}px)`},
      {opacity: 1, transform: "none"},
    ], {duration: 210, easing: "cubic-bezier(.2,.75,.22,1)"});
  }
  copyError(null);
  if (!upload && !gallery.visible) refreshRemoteBrowser();
}));
ui("copy-settings").addEventListener("click", () => {
  openPage("settings");
  ui("copy-options").open = true;
  ui("copy-options").scrollIntoView({block: "center"});
});

function resetPlan() {
  ++planRevision;
  state.smartSwitch?.resetPlan();
  ui("dr-skip-list").replaceChildren();
  ui("dr-skip-pages").replaceChildren();
  state.lastDryRunJobId = null;
  ui("btn-start-from-dryrun").disabled = true;
  ui("dryrun-result").hidden = true;
  ui("up-source").hidden = false;
  copyError(null);
}
ui("btn-change-source").addEventListener("click", resetPlan);
function manualPaths() {
  return ui("up-path").value.split(";").map(s => s.trim()).filter(Boolean);
}
function updateCheckButton() {
  ui("btn-run-dryrun").disabled = !manualPaths().length &&
    (!pickedPaths.length || !!state.smartSwitch?.blocked);
}
function renderSources(offset = 0) {
  state.smartSwitch?.discover(pickedPaths);
  const total = pickedPaths.length, limit = 50;
  ui("up-selection").hidden = !total;
  ui("up-count").textContent = `[[js:ui.selected_sources]] ${total}`;
  const list = ui("up-list");
  list.innerHTML = pickedPaths.slice(offset, offset + limit).map(path =>
    `<div class="between"><span>${escapeHtml(path)}</span>
      <button class="m3-btn sm" aria-label="[[markup:ui.remove_from_list]] ${escapeHtml(path)}">[[markup:ui.remove]]</button></div>`
  ).join("");
  list.scrollTop = 0;
  list.querySelectorAll("button").forEach((button, i) => button.addEventListener("click", () => {
    pickedPaths.splice(offset + i, 1);
    resetPlan();
    renderSources(offset >= pickedPaths.length ? Math.max(0, offset - limit) : offset);
  }));
  renderPages("up-pages", {offset, limit, total}, renderSources);
  updateCheckButton();
}
function addSources(paths) {
  if (!paths.length) return;
  resetPlan();
  pickedPaths = [...new Set([...pickedPaths, ...paths])];
  renderSources(Math.floor((pickedPaths.length - 1) / 50) * 50);
}
function addManualPaths() {
  const paths = manualPaths();
  ui("up-path").value = "";
  addSources(paths);
}
function clearSources() {
  pickedPaths = [];
  state.smartReview?.reset();
  ui("up-path").value = "";
  setAutoStart(false);
  resetPlan();
  renderSources();
}
ui("btn-clear-sources").addEventListener("click", clearSources);
ui("btn-add-path").addEventListener("click", addManualPaths);
ui("up-path").addEventListener("input", () => {
  resetPlan();
  updateCheckButton();
});

function pick(id, mode, download = false) {
  ui(id).addEventListener("click", event => copyAction(event.currentTarget, async () => {
    const {paths} = await api("/api/fs/pick", {method: "POST", body: {mode}});
    if (!paths.length) return;
    if (download) {
      ui("dl-target").value = paths[0];
      return;
    }
    // A semicolon is legal in a filename. Never split native dialog results.
    addSources(paths);
  }));
}
pick("btn-pick-folder", "folder");
pick("btn-pick-files", "files");
pick("btn-pick-dl-dir", "folder", true);

function setAutoStart(enabled) {
  ui("up-auto-start").checked = enabled;
  if (ui("up-auto-start").disabled) return;
  ui("btn-run-dryrun").textContent = enabled ? "[[js:ui.check_and_upload]]" : "[[js:ui.check]]";
  ui("up-start-hint").textContent = enabled
    ? "[[js:ui.quick_upload_hint]]"
    : "[[js:ui.plan_hint]]";
}
ui("up-auto-start").addEventListener("change", () => setAutoStart(ui("up-auto-start").checked));
setAutoStart(false);

function duplicateSummary(count, bytes) {
  if (count === 0) return '<span class="kpi-v" aria-label="[[markup:ui.no_copies]]">—</span>';
  return `<span class="kpi-v">${count}</span><span class="kpi-s">${fmtBytes(bytes)}</span>`;
}

document.getElementById("btn-run-dryrun").addEventListener("click", event => {
  if (copyBusy) return;
  addManualPaths();
  if (!pickedPaths.length) return toast("[[js:ui.select_a_folder_or_files]]");
  if (state.smartSwitch?.blocked) return state.smartSwitch.afterManual();
  const autoStart = ui("up-auto-start").checked;
  const revision = planRevision;
  return copyAction(event.currentTarget, () => {
    if (revision === planRevision) return analyzeUpload(autoStart);
  });
});
ui("up-path").addEventListener("keydown", e => {
  if (e.key === "Enter") addManualPaths();
});
async function analyzeUpload(autoStart = false, verifyContent = false) {
  const smart = state.smartSwitch?.options();
  if (smart) autoStart = false;
  resetPlan();
  const revision = planRevision;
  ui("up-source").hidden = true;
  setAutoStart(false);
  ui("dryrun-progress").hidden = false;
  ui("dr-step-fill").style.width = "0%";
  ui("dr-step-label").textContent = autoStart ? "[[js:ui.checking_files_before_upload]]" : "[[js:ui.checking_files]]";
  ui("dr-step-detail").textContent = "";
  try {
    const body = {paths: pickedPaths, preview: true, verify_content: verifyContent};
    if (smart) body.smart_switch = smart;
    const s = await api("/api/jobs/dry-run/upload", {method: "POST", body});
    if (revision !== planRevision) return;
    showPlan(s, verifyContent);
    if (autoStart && !s.requires_review && !s.smart_switch && s.catalog_refreshed && s.unverified_upload_files === 0 &&
        s.to_transfer_count > 0 && s.quota_sufficient &&
        s.quota_available_bytes != null && !s.unreadable_count) {
      ui("dr-step-label").textContent = "[[js:ui.starting_upload]]";
      ui("dr-step-detail").textContent = "";
      try {
        await startUploadPlan(s.job_id);
      } catch (error) {
        if (revision === planRevision) ui("dryrun-result").hidden = false;
        throw error;
      }
      return;
    }
    ui("dryrun-result").hidden = false;
    if (autoStart && s.to_transfer_count > 0 && s.quota_sufficient) {
      toast("[[js:ui.review_the_plan_before_uploading]]");
    }
  } finally {
    ui("dr-step-fill").removeAttribute("data-scanning");
    ui("dryrun-progress").hidden = true;
    ui("up-source").hidden = !ui("dryrun-result").hidden;
  }
}

async function showSkipped(offset = 0) {
  const id = state.lastDryRunJobId, list = ui("dr-skip-list");
  if (!id || !ui("dr-duplicates").open) return;
  list.textContent = "[[js:ui.loading_list]]";
  ui("dr-skip-pages").replaceChildren();
  try {
    const page = await api(`/api/jobs/${encodeURIComponent(id)}/items?tab=skips&limit=50&offset=${offset}`);
    if (id !== state.lastDryRunJobId) return;
    list.innerHTML = page.items.map(it => {
      const paths = [it.primary_path, it.companion_path].filter(Boolean).map(escapeHtml).join("<br>");
      const reason = it.duplicate_of_path ? "[[js:ui.matches]] " + escapeHtml(it.duplicate_of_path)
        : jdSkipReasons[it.skip_reason] || "[[js:ui.duplicate_file]]";
      return `<div>${paths}<br><span class="muted">${reason}</span></div>`;
    }).join("");
    list.scrollTop = 0;
    renderPages("dr-skip-pages", page, showSkipped);
  } catch (error) {
    if (id === state.lastDryRunJobId) list.textContent = error.message;
  }
}
ui("dr-duplicates").addEventListener("toggle", () => showSkipped());

function showPlan(s, verified = false) {
  state.lastDryRunJobId = s.job_id;
  const hasFiles = s.to_transfer_count > 0;
  ui("btn-start-from-dryrun").disabled = !s.quota_sufficient || !hasFiles;
  ui("dr-source").textContent = pickedPaths.length === 1
    ? pickedPaths[0].split(/[\\/]/).filter(Boolean).pop() || pickedPaths[0] : `[[js:ui.sources]] ${pickedPaths.length}`;
  ui("dr-source").title = pickedPaths.length === 1 ? pickedPaths[0] : "";
  ui("dr-found").textContent = `${jdFiles(s.discovered_files)} · ${fmtBytes(s.discovered_bytes)}`;
  if (s.catalog_refreshed) ui("dr-found").textContent += ` [[js:ui.in_icloud_catalog]] ${s.catalog_total}`;
  ui("dr-total").textContent = hasFiles
    ? jdFiles(s.to_transfer_count + s.live_pairs_to_transfer) : "[[js:ui.no_new_files]]";
  ui("dr-volume").textContent = hasFiles ? fmtBytes(s.to_transfer_bytes) : "";
  const quota = ui("dr-quota-badge");
  quota.hidden = !hasFiles;
  quota.className = "copy-status " + (!s.quota_sufficient ? "short" : s.quota_available_bytes == null ? "unknown" : "ok");
  quota.querySelector("span").textContent = !s.quota_sufficient ? "[[js:ui.low_icloud_storage]]"
    : s.quota_available_bytes == null ? "[[js:ui.storage_not_checked]]" : "[[js:ui.enough_space]]";
  quota.title = s.quota_available_bytes == null ? "" : `[[js:ui.available]] ${fmtBytes(s.quota_available_bytes)}`;
  const previous = s.previous_duplicate_files ?? (s.remote_duplicate_count + s.local_db_duplicate_count);
  const local = s.in_batch_duplicate_files ?? s.in_batch_duplicate_count;
  const skipped = previous + local;
  ui("dr-duplicates").open = false;
  ui("dr-duplicates").hidden = !skipped;
  const noun = {one:"[[js:ui.copy_one]]", few:"[[js:ui.copy_few]]", many:"[[js:ui.copy_many]]"}[jdPlural(skipped)];
  ui("dr-skipped").textContent = `[[js:ui.will_skip]] ${skipped} ${noun}`;
  document.getElementById("dr-kpis").innerHTML = `
    <div class="between">[[markup:ui.in_this_selection]]<span>${duplicateSummary(local, s.in_batch_duplicate_bytes)}</span></div>
    <div class="between">[[markup:ui.in_icloud_or_upload_history]]<span>${duplicateSummary(previous, s.remote_duplicate_bytes + s.local_db_duplicate_bytes)}</span></div>`;
  const warnings = [];
  if (!s.discovered_files) warnings.push("[[js:ui.unsupported_files]]");
  if (hasFiles && !s.catalog_refreshed) warnings.push("[[js:ui.cloud_check_disabled]]");
  if (s.unverified_upload_files) {
    warnings.push(`[[js:ui.possible_duplicates]] ${jdFiles(s.unverified_upload_files)}.`);
    warnings.push(verified ? "[[js:ui.incomplete_catalog]]"
      : "[[js:ui.verification_cost]]");
  }
  if (s.unreadable_count) warnings.push(`[[js:ui.unreadable_prefix]] ${jdFiles(s.unreadable_count)}[[js:ui.see_errors_in_tasks]]`);
  if (s.live_pairs_to_transfer) warnings.push("[[js:ui.live_photo_hint]]");
  if (!s.smart_switch && ui("set-live").value === "still_only") warnings.push("[[js:ui.still_only_hint]]");
  if (!s.quota_sufficient) warnings.push(`[[js:ui.available]] ${fmtBytes(s.quota_available_bytes)}[[js:ui.select_fewer_files]]`);
  ui("dr-extra").hidden = !warnings.length;
  ui("dr-warning").textContent = warnings.join(" ");
  ui("btn-verify-content").hidden = verified || !hasFiles || !s.unverified_upload_files;
  if (s.smart_switch || s.requires_review) {
    ui("btn-start-from-dryrun").disabled = true;
    state.smartSwitch?.review(s, verified);
  }
}

async function startPlan(id, query = "") {
  await api(`/api/jobs/${encodeURIComponent(id)}/start` + query, {method: "POST"});
  selectJob(id);
  openPage("jobs");
}
async function startUploadPlan(id) {
  if (!id || id !== state.lastDryRunJobId) return;
  const query = state.smartSwitch?.confirm(id) || "";
  try {
    await startPlan(id, query);
  } catch (error) {
    if (query && error.status === 409 && id === state.lastDryRunJobId) {
      resetPlan();
      state.smartSwitch.discover(pickedPaths, true);
    }
    throw error;
  }
  if (id === state.lastDryRunJobId) clearSources();
}
ui("btn-start-from-dryrun").addEventListener("click", event => {
  const id = state.lastDryRunJobId;
  if (!id || event.currentTarget.disabled) return;
  return copyAction(event.currentTarget, () => startUploadPlan(id));
});

let remoteRequest = 0, remotePending = false;
function updateSelectionInfo() {
  ui("dl-still-only").hidden = ui("set-live").value !== "still_only";
  const n = state.selectedRemoteIds.size;
  const bytes = Array.from(state.selectedRemoteIds.values()).reduce((x, y) => x + y, 0);
  ui("dl-info").textContent = n ? `[[js:ui.selection_count]] ${n} · ${fmtBytes(bytes)}`
    : state.remoteTotal ? `[[js:ui.all_results]] ${state.remoteTotal}` : "[[js:ui.no_files]]";
  const start = ui("btn-start-download");
  start.disabled = remotePending || copyBusy || !state.remoteTotal;
  start.querySelector("span").textContent = n || !state.remoteTotal ? "[[js:ui.download]]" : "[[js:ui.download_all]]";
}
function resetRemoteFilter() {
  state.dlOffset = 0;
  state.selectedRemoteIds.clear();
  return refreshRemoteBrowser();
}
function renderFacets(f) {
  const select = ui("dl-facets");
  select.replaceChildren(new Option(`[[js:ui.all_files_prefix]]${f.total})`, ""));
  const add = (field, value, label) => {
    const option = new Option(label, value, false, state.dlFilter[field] === value);
    option.dataset.field = field;
    select.add(option);
  };
  add("media_type", "photo", "[[js:ui.photo]]");
  add("media_type", "video", `[[js:ui.video]]${f.videos})`);
  for (const y of f.years) add("year", String(y.year), `${y.year} [[js:ui.year_count_prefix]]${y.count})`);
  for (const a of f.albums) add("album", a.album, `${a.album} (${a.count})`);
}
ui("dl-facets").addEventListener("change", event => {
  const opt = event.target.selectedOptions[0];
  state.dlFilter = {album: null, year: null, media_type: null};
  if (opt.dataset.field) state.dlFilter[opt.dataset.field] = opt.value;
  resetRemoteFilter();
});
async function refreshRemoteBrowser() {
  const request = ++remoteRequest;
  remotePending = true;
  ui("btn-start-download").disabled = true;
  ui("dl-list").inert = true;
  copyError(null);
  const q = new URLSearchParams({offset: state.dlOffset, search: ui("dl-search").value.trim()});
  for (const [key, value] of Object.entries(state.dlFilter)) if (value) q.set(key, value);
  const tb = ui("dl-tbody");
  try {
    const data = await api(`/api/remote/browse?${q}`);
    if (request !== remoteRequest) return;
    state.catalogRevision = data.catalog_revision;
    state.remoteTotal = data.total;
    renderPages("dl-pages", data, offset => { state.dlOffset = offset; refreshRemoteBrowser(); });
    renderFacets(data.facets);
    tb.closest(".table-wrap").scrollTop = 0;
    tb.innerHTML = data.items.map(it => {
      const bytes = it.size_bytes + (ui("set-live").value === "still_only" ? 0 : it.live_video_size_bytes || 0);
      return `<tr>
        <td><label><input type="checkbox" class="dl-pick" data-rid="${escapeHtml(it.remote_asset_id)}" data-bytes="${bytes}"
          ${state.selectedRemoteIds.has(it.remote_asset_id) ? "checked" : ""}>
          ${escapeHtml(it.filename)} ${it.is_live_photo ? '<span class="m3-chip neutral">Live Photo</span>' : ""}
        </label></td>
        <td class="muted nowrap dl-date">${escapeHtml(it.created_at?.slice(0, 10) || "—")}</td>
        <td class="muted nowrap">${fmtBytes(bytes)}</td>
      </tr>`;
    }).join("") || `<tr><td colspan="3" class="muted">${data.facets.total ? "[[markup:ui.no_results]]" : "[[markup:ui.refresh_prompt]]"}</td></tr>`;
  } catch (error) {
    if (request !== remoteRequest) return;
    state.remoteTotal = 0;
    tb.replaceChildren();
    ui("dl-pages").replaceChildren();
    copyError(error);
  } finally {
    if (request === remoteRequest) {
      ui("dl-list").inert = false;
      remotePending = false;
      updateSelectionInfo();
    }
  }
}
ui("dl-tbody").addEventListener("change", event => {
  const cb = event.target;
  if (cb.checked) state.selectedRemoteIds.set(cb.dataset.rid, Number(cb.dataset.bytes));
  else state.selectedRemoteIds.delete(cb.dataset.rid);
  updateSelectionInfo();
});
ui("dl-search").addEventListener("input", resetRemoteFilter);
async function syncCatalog() {
  const r = await api("/api/remote/sync-index", {method: "POST"});
  toast(`[[js:ui.catalog_refreshed]] ${r.indexed}`);
  state.dlFilter = {album: null, year: null, media_type: null};
  state.dlOffset = 0;
  state.selectedRemoteIds.clear();
  resetPlan();
}
ui("btn-sync-remote").addEventListener("click", event => copyAction(event.currentTarget, async () => {
  await syncCatalog();
  await refreshRemoteBrowser();
}));
ui("btn-verify-content").addEventListener("click", event => {
  const id = state.lastDryRunJobId;
  if (!id) return;
  return copyAction(event.currentTarget, () => {
    if (id === state.lastDryRunJobId) return analyzeUpload(false, true);
  });
});

function confirmAll(count, target) {
  const dialog = ui("confirm-download");
  ui("dl-heading").textContent = `[[js:ui.download_all_results]]${count})?`;
  ui("dl-destination").textContent = `[[js:ui.to_folder]]${target}[[js:ui.folder_end]]`;
  dialog.returnValue = "cancel";
  dialog.showModal();
  return new Promise(resolve => dialog.addEventListener("close", () => {
    resolve(dialog.returnValue === "start");
  }, {once: true}));
}
ui("btn-start-download").addEventListener("click", event => copyAction(event.currentTarget, async () => {
  const target = ui("dl-target").value.trim();
  if (!target) {
    toast("[[js:ui.destination_required]]");
    return;
  }
  const selected = Array.from(state.selectedRemoteIds.keys());
  if (!selected.length && !await confirmAll(state.remoteTotal, target)) return;
  const s = await api("/api/jobs/dry-run/download", {
    method: "POST",
    body: {
      target_dir: target,
      catalog_revision: state.catalogRevision,
      preview: true,
      search: ui("dl-search").value.trim() || null,
      remote_asset_ids: selected.length ? selected : null,
      ...state.dlFilter,
    },
  });
  if (!s.quota_sufficient) throw new Error(`[[js:ui.required]] ${fmtBytes(s.to_transfer_bytes)}[[js:ui.available_suffix]] ${fmtBytes(s.quota_available_bytes)}[[js:ui.choose_a_different_folder]]`);
  if (!s.to_transfer_count) return toast(s.discovered_files ? "[[js:ui.already_downloaded]]" : "[[js:ui.no_files_to_download]]");
  await startPlan(s.job_id);
  state.selectedRemoteIds.clear();
  ui("dl-tbody").querySelectorAll("input").forEach(cb => cb.checked = false);
}));
