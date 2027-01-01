let storageRequest = 0;
let storageData = null, manualRefresh = false;
function storageStatus(text) {
  ui("storage-status").hidden = !text;
  ui("storage-status").textContent = text;
}
function indexDate(iso) {
  return iso ? new Date(iso).toLocaleString("[[js:locale]]", {dateStyle:"short", timeStyle:"short"}) : "—";
}
function nextIndexCheck(s, now = Date.now()) {
  if (!s.automatic) return "[[js:ui.manual]]";
  if (s.needs_login || copyAccount === null) return "[[js:ui.after_sign_in]]";
  if (s.refreshing) return "[[js:ui.when_complete]]";
  if (s.deferred) return "[[js:ui.after_the_current_operation]]";
  if (!s.next_check_at) return "—";
  const minutes = Math.ceil((Date.parse(s.next_check_at) - now) / 60000);
  return minutes < 1 ? "[[js:ui.now]]" : minutes === 1 ? "[[js:ui.in_less_than_a_minute]]" : "[[js:ui.in]] " + minutes + " [[js:ui.min]]";
}
function renderIndex(s) {
  gallery.status(s);
  const login = s.needs_login || copyAccount === null;
  const busy = s.refreshing || manualRefresh;
  const current = s.confirmed && Date.now() - Date.parse(s.verified_at) < 3600000;
  const [color, label] = busy ? ["info", s.verifying ? "[[js:ui.verifying]]" : "[[js:ui.indexing]]"]
    : login ? ["warn", "[[js:ui.sign_in_required]]"]
    : s.unavailable ? ["err", "[[js:ui.no_data]]"]
    : s.failed ? ["err", "[[js:ui.error]]"]
    : s.deferred ? ["neutral", "[[js:ui.index_idle]]"]
    : current ? ["ok", "[[js:ui.up_to_date]]"]
    : !s.automatic ? ["neutral", "[[js:ui.manual]]"]
    : ["neutral", "[[js:ui.index_idle]]"];
  const count = (s.processed || 0).toLocaleString("[[js:locale]]");
  ui("storage-state").className = "m3-chip " + color;
  if (ui("storage-state").textContent !== label) ui("storage-state").textContent = label;
  ui("drawer-index-dot").className = "status-dot " + color;
  ui("drawer-index-label").textContent = busy
    ? (s.verifying ? "[[js:ui.verifying_progress]] " + s.verifying : "[[js:ui.index_progress]] " + count)
    : "[[js:ui.index]] " + label;
  ui("storage-progress").hidden = !busy;
  ui("storage-refresh").disabled = !!busy;
  ui("storage-refresh").textContent = busy ? "[[js:ui.refreshing_index]]" : login ? "[[js:ui.sign_in]]" : "[[js:ui.refresh_now]]";
  ui("storage-next").textContent = s.unavailable ? "—" : nextIndexCheck({...s, refreshing:busy});
  storageStatus(busy ? (s.verifying ? "[[js:ui.verifying_file]] " + s.verifying : "[[js:ui.processed]] " + count)
    : login ? "[[js:ui.sign_in_to_refresh]]"
    : s.unavailable ? "[[js:ui.index_status_failed]]"
    : s.failed ? (s.checked_at ? "[[js:ui.catalog_refresh_failed]]"
      : "[[js:ui.catalog_load_failed]]") : "");
}
function showStorage(s) {
  storageData = s;
  ui("storage-index").textContent = (s.estimated && s.catalog_bytes ? "≈ " : "") + fmtBytes(s.catalog_bytes);
  ui("storage-database").textContent = fmtBytes(s.database_bytes);
  const noun = {one:"[[js:ui.item_one]]", few:"[[js:ui.item_few]]", many:"[[js:ui.item_many]]"}[jdPlural(s.objects)];
  ui("storage-count").textContent = s.objects.toLocaleString("[[js:locale]]") + " " + noun;
  ui("storage-time").textContent = indexDate(s.verified_at);
  ui("storage-full").textContent = indexDate(s.checked_at);
  ui("storage-note").textContent = (s.estimated ? "[[js:ui.index_size_is_approximate]] " : "") +
    "[[js:ui.database_size_hint]]";
  renderIndex(s);
}
async function refreshStorage() {
  const request = ++storageRequest;
  try {
    const data = await api("/api/storage");
    if (request === storageRequest) showStorage(data);
  } catch {
    if (request === storageRequest) {
      storageData = {unavailable:true};
      renderIndex(storageData);
    }
  }
}
function indexProgress({count, verifying}) {
  storageData = {...storageData, refreshing:true, processed:count, verifying};
  renderIndex(storageData);
}
ui("drawer-index").addEventListener("click", () => {
  openPage("settings");
  const heading = ui("storage-card");
  heading.focus({preventScroll:true});
  heading.scrollIntoView({block:"start"});
});
let duplicateRequest = 0;
async function showDuplicates(jobId = "", deep = false, offset = 0) {
  const dialog = ui("duplicate-dialog"), summary = ui("duplicate-summary"), list = ui("duplicate-list");
  const next = ui("duplicate-next"), check = ui("duplicate-deep");
  const request = ++duplicateRequest;
  ui("duplicate-heading").textContent = jobId ? "[[js:ui.task_duplicates]]" : "[[js:ui.library_duplicates]]";
  next.hidden = check.hidden = true;
  if (!offset) list.replaceChildren();
  summary.textContent = deep ? "[[js:ui.reading_originals_for_comparison]]" : "[[js:ui.checking_catalog]]";
  if (!dialog.open) dialog.showModal();
  try {
    const query = new URLSearchParams({deep, offset});
    if (jobId) query.set("job_id", jobId);
    const result = await api("/api/remote/duplicates?" + query, {method: "POST"});
    if (request !== duplicateRequest || !dialog.open) return;
    summary.textContent = "[[js:ui.groups]] " + result.total + " [[js:ui.extra_copies]] " + result.copies + " · " + fmtBytes(result.bytes)
      + (result.unknown ? " [[js:ui.without_a_full_hash]] " + result.unknown : "");
    for (const group of result.groups) {
      const article = document.createElement("article");
      article.innerHTML = "<strong>" + (group.live ? "Live Photo · " : "") + fmtBytes(group.bytes) + " × " + group.members.length + "</strong>"
        + group.members.map(m => "<p>" + escapeHtml(m.name) + (m.before === null ? "" : m.before ? " [[markup:ui.already_present]]" : " [[markup:ui.added_later]]")
          + (m.job ? " [[markup:ui.id_found_in_task]]" : "") + "</p>").join("");
      list.appendChild(article);
    }
    const cursor = offset + result.groups.length;
    next.hidden = cursor >= result.total;
    next.onclick = () => showDuplicates(jobId, deep, cursor);
    check.hidden = deep || !result.unknown;
    check.onclick = () => {
      if (confirm("[[js:ui.verification_prompt]]")) showDuplicates(jobId, true);
    };
  } catch (err) {
    if (request === duplicateRequest) summary.textContent = err.message;
  }
}
ui("storage-duplicates").addEventListener("click", () => showDuplicates());
ui("jd-duplicates").addEventListener("click", () => {
  const job = jdSelected();
  showDuplicates(job?.audit?.baseline ? job.id : "");
});
ui("storage-refresh").addEventListener("click", async () => {
  if (manualRefresh || storageData?.refreshing) return;
  if (copyAccount === null || storageData?.needs_login) return openPage("account");
  manualRefresh = true;
  renderIndex({...storageData, processed:0, verifying:0});
  try {
    const r = await api("/api/remote/sync-index", {method:"POST"});
    toast("[[js:ui.catalog_refreshed]] " + r.indexed);
  } catch (err) {
    toast(err.message);
    if (err.status === 401) refreshAuth();
  } finally {
    manualRefresh = false;
    await refreshStorage();
  }
});
