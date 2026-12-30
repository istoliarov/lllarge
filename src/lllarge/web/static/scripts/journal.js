// Diagnostics are built exclusively from the bounded, redacted journal.
let journalItems = [];
const dateFormat = new Intl.DateTimeFormat("[[js:locale]]", {
  day:"2-digit", month:"2-digit", hour:"2-digit", minute:"2-digit", second:"2-digit",
});
function renderJournal() {
  const query = ui("log-search").value.trim().toLowerCase();
  const level = ui("log-filter").value;
  const host = ui("log-entries");
  const levels = {info: ["info", "[[js:ui.information]]"], warning: ["warn", "[[js:ui.warning]]"], error: ["err", "[[js:ui.error]]"]};
  host.replaceChildren();
  for (const row of journalItems) {
    const time = dateFormat.format(new Date(row.timestamp));
    if (level && level !== row.level) continue;
    if (![time, row.category, row.message, row.detail].join(" ").toLowerCase().includes(query)) continue;
    const [color, label] = levels[row.level] || levels.info;
    const entry = document.createElement("details");
    entry.className = "disclosure log-event";
    entry.innerHTML = `<summary>
      <time>${escapeHtml(time)}</time>
      <span class="log-category"><span class="status-dot ${color}" role="img" aria-label="${label}" title="${label}"></span>${escapeHtml(row.category)}</span>
      <span class="log-message">${escapeHtml(row.message)}</span>
    </summary><code class="inset">${escapeHtml(row.detail || row.message)}</code>`;
    host.append(entry);
  }
  if (!host.childElementCount) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = journalItems.length ? "[[js:ui.no_matches]]" : "[[js:ui.no_journal_events_yet]]";
    host.append(empty);
  }
}
function renderStageStats(stages = [], peaks = {}) {
  const table = ui("log-stage-rows");
  table.replaceChildren();
  ui("log-stages").hidden = !stages.length;
  const number = new Intl.NumberFormat("[[js:locale]]", {maximumFractionDigits: 2});
  const duration = ms => ms < 1000 ? number.format(ms) + " [[js:ui.ms]]" : number.format(ms / 1000) + " [[js:ui.seconds_short]]";
  const services = [["photosupload", "photosupload"], ["cloudkit", "CloudKit"], ["media", "[[js:ui.file_requests]]"]]
    .filter(([key]) => peaks[key] > 0)
    .map(([key, label]) => label + " " + number.format(peaks[key]));
  ui("log-peaks").textContent = services.length ? "[[js:ui.peak_requests_per_second]] " + services.join(" · ") : "";
  let http = 0, inner = 0;
  for (const stage of stages) {
    http += stage.http_503;
    inner += stage.body_503 || 0;
    const row = table.insertRow();
    for (const value of [stage.label, number.format(stage.count), stage.count ? duration(stage.mean_ms) : "—",
                         duration(stage.wait_ms), number.format(stage.errors), number.format(stage.http_503),
                         number.format(stage.body_503 || 0), number.format(stage.deferred || 0)]) {
      row.insertCell().textContent = value;
    }
  }
  const chip = ui("log-503");
  chip.hidden = !(http || inner);
  chip.textContent = [http && "HTTP 503 · " + number.format(http),
                      inner && "[[js:ui.nested_503_prefix]] " + number.format(inner)].filter(Boolean).join(" / ");
}
function activeTime(ms) {
  const seconds = Math.floor(ms / 1000);
  return seconds < 1 ? "< [[js:ui.one_second]]" : seconds < 60 ? seconds + " [[js:ui.seconds_short]]"
    : Math.floor(seconds / 60) + " [[js:ui.min]] " + seconds % 60 + " [[js:ui.seconds_short]]";
}
function renderLimitStats(limits = [], cache = {}) {
  const table = ui("log-limit-rows");
  table.replaceChildren();
  ui("log-limits").hidden = !limits.length;
  if (!limits.length) return;
  ui("log-stages").hidden = false;
  ui("log-receipts").textContent = "[[js:ui.deferred_registrations_saved]] " + (cache.saved || 0)
    + " [[js:ui.restored]] " + (cache.restored || 0) + " [[js:ui.expired]] " + (cache.expired || 0)
    + (cache.evicted ? " [[js:ui.evicted]] " + cache.evicted : "");
  for (const level of limits) {
    const row = table.insertRow();
    for (const value of [level.mode === "auto" ? "[[js:ui.auto]]" : "[[js:ui.manual]]", level.limit, activeTime(level.active_ms),
                         level.requests, level.errors, level.http_503, level.body_503,
                         level.confirmed_items + " · " + fmtBytes(level.confirmed_bytes),
                         fmtRate(level.confirmed_bps)]) {
      row.insertCell().textContent = value;
    }
  }
}
function renderUploadIntervals(intervals = [], pending = {}, speeds = []) {
  const text = ui("log-pending");
  const counts = [pending.registration || 0, pending.confirmation || 0, pending.verification || 0];
  text.hidden = !counts.some(Boolean) && !intervals.length;
  text.textContent = "[[js:ui.open_tasks_awaiting_registration]] " + counts[0]
    + " [[js:ui.confirmation]] " + counts[1] + " [[js:ui.verification]] " + counts[2];
  const table = ui("log-interval-rows");
  table.replaceChildren();
  ui("log-intervals").hidden = !intervals.length;
  if (!text.hidden) ui("log-stages").hidden = false;
  const number = new Intl.NumberFormat("[[js:locale]]", {maximumFractionDigits: 2});
  const speedRows = ui("log-speed-rows");
  speedRows.replaceChildren();
  ui("log-throughput").hidden = !speeds.length;
  for (const sample of speeds) {
    const row = speedRows.insertRow();
    for (const value of [number.format(sample.gap_ms / 1000) + " [[js:ui.seconds_short]]", activeTime(sample.active_ms),
                         sample.confirmed_items, fmtBytes(sample.confirmed_bytes),
                         sample.active_ms ? fmtRate(sample.confirmed_bps) : "—"]) {
      row.insertCell().textContent = value;
    }
  }
  for (const group of intervals) {
    const row = table.insertRow();
    const share = group.count ? number.format(100 * group.http_503 / group.count) + "%" : "—";
    for (const value of [group.label, number.format(group.gap_ms / 1000) + " [[js:ui.seconds_short]]",
                         group.count, group.successes, group.http_503, share, group.body_503]) {
      row.insertCell().textContent = value;
    }
  }
}
function renderUploadDiagnostics(data) {
  const line = (id, message) => {
    ui(id).hidden = !message;
    ui(id).textContent = message;
    if (message) ui("log-stages").hidden = false;
  };
  const count = group => Object.values(group || {}).reduce((sum, n) => sum + n, 0);
  const previous = count(data.pending_previous), added = count(data.pending_since_start);
  line("log-backlog", previous + added
    ? "[[js:ui.already_pending_at_startup]] " + previous + " [[js:ui.added_this_session]] " + added : "");
  const reasons = data.verification_reasons || {};
  const labels = {timeout:"[[js:ui.confirmation_timed_out]]", conflict:"[[js:ui.409_conflict]]", unavailable:"[[js:ui.service_unavailable]]",
                  network:"[[js:ui.network_failure]]", rate_limit:"[[js:ui.request_limit]]", unconfirmed:"[[js:ui.no_confirmation]]", unknown:"[[js:ui.unknown_reason]]"};
  const parts = Object.entries(labels).filter(([key]) => reasons[key])
    .map(([key, label]) => label + " " + reasons[key]);
  line("log-reasons", parts.length ? "[[js:ui.reasons_for_verification]] " + parts.join(" · ") : "");
  const checks = data.registration_checks || {};
  line("log-checks", checks.scheduled || checks.verified || checks.unresolved
    ? "[[js:ui.targeted_checks]] " + (checks.scheduled || 0)
      + " [[js:ui.verified]] " + checks.verified
      + " [[js:ui.deferred_to_final_check]] " + checks.unresolved
      + (data.checksum_hints ? " [[js:ui.checksum_hints]] " + data.checksum_hints : "") : "");
  const replies = data.registration_503 || {};
  const kinds = {pair:"[[js:ui.both_ids]]", missing:"[[js:ui.no_ids]]", partial:"[[js:ui.one_id_only]]",
                 invalid:"[[js:ui.invalid_ids]]", object:"[[js:ui.object_instead_of_list]]",
                 non_json:"[[js:ui.non_json_response]]", unexpected:"[[js:ui.other_format]]"};
  const summary503 = Object.entries(kinds).filter(([key]) => replies[key])
    .map(([key, label]) => label + " " + replies[key]);
  line("log-registration-503", summary503.length
    ? "[[js:ui.registration_with_code_503]] " + summary503.join(" · ") : "");
  const types = {empty:"[[js:ui.empty]]", html:"HTML", json:"JSON", text:"[[js:ui.text]]", other:"[[js:ui.other]]"};
  const responses = (data.photosupload_503 || []).map(row => {
    const stage = row.stage === "register" ? "[[js:ui.registration]]" : "[[js:ui.address]]";
    const size = row.min_bytes === row.max_bytes ? row.min_bytes : row.min_bytes + "–" + row.max_bytes;
    return stage + " · " + types[row.kind] + " × " + row.count + " (" + size + " [[js:ui.bytes_suffix]]";
  });
  line("log-responses-503", responses.length ? "[[js:ui.http_503_responses]] " + responses.join(" · ") : "");
  const pending = data.audit_checks || {};
  line("log-audit-checks", pending.verified || pending.unresolved || pending.live_video
    ? "[[js:ui.audit_verified]] " + pending.verified
      + " [[js:ui.audit_unconfirmed]] " + pending.unresolved + " [[js:ui.live_photo_videos_queued]] " + pending.live_video : "");
  const audit = data.last_audit;
  line("log-last-audit", audit
    ? "[[js:ui.last_final_check_matched]] " + audit.verified + " [[js:ui.missing]] " + audit.missing
      + " [[js:ui.audit_different]] " + audit.different + " [[js:ui.without_hash]] " + audit.unknown
      + " [[js:ui.unresolved]] " + audit.unresolved + " [[js:ui.audit_new_copies]] " + audit.copies : "");
  const a = data.confirmation_attempts || {};
  const times = ms => (ms / 1000).toLocaleString("[[js:locale]]", {maximumFractionDigits: 2}) + " [[js:ui.seconds_short]]";
  const summary = [];
  if (a.confirmed || a.timeout || a.deferred || a.failed) {
    summary.push("[[js:ui.confirmed_this_session]] " + a.confirmed);
    if (a.confirmed) summary.push("[[js:ui.average]] " + times(a.mean_ms), "[[js:ui.maximum]] " + times(a.max_ms));
    summary.push("[[js:ui.timeouts]] " + a.timeout, "[[js:ui.deferred]] " + a.deferred, "[[js:ui.error_count]] " + a.failed);
  }
  if (summary.length || data.retried_bytes) summary.push("[[js:ui.retransmitted]] " + fmtBytes(data.retried_bytes || 0));
  line("log-confirmations", summary.join(" · "));
}
async function refreshJournal() {
  const button = ui("log-refresh");
  if (button.disabled) return;
  setBusy(button, true);
  const notice = ui("log-notice");
  notice.hidden = true;
  try {
    const data = await api("/api/journal");
    journalItems = data.items;
    renderStageStats(data.upload_stages, data.service_peaks);
    renderLimitStats(data.upload_limits, data.registration_cache);
    renderUploadIntervals(data.photosupload_intervals, data.pending_uploads, data.photosupload_throughput);
    renderUploadDiagnostics(data);
    renderJournal();
    notice.hidden = data.persisted;
    notice.textContent = "[[js:ui.journal_memory_only]]";
  } catch {
    notice.hidden = false;
    notice.textContent = "[[js:ui.journal_refresh_failed]]";
  } finally {
    setBusy(button, false);
  }
}
ui("log-filter").addEventListener("change", renderJournal);
ui("log-search").addEventListener("input", renderJournal);
ui("log-refresh").addEventListener("click", refreshJournal);

async function revealFile(path) {
  try {
    const result = await api("/api/fs/reveal", {method: "POST", body: {path}});
    if (!result.ok) toast("[[js:ui.reveal_failed]]");
  } catch { toast("[[js:ui.reveal_failed]]"); }
}

let exportedJournalPath = null;
ui("log-export").addEventListener("click", async () => {
  const button = ui("log-export");
  if (button.disabled) return;
  setBusy(button, true);
  ui("log-saved").hidden = true;
  exportedJournalPath = null;
  try {
    const {path} = await api("/api/journal/export", {method: "POST"});
    if (path) {
      exportedJournalPath = path;
      ui("log-saved").hidden = false;
    }
  } catch (error) {
    toast(error.status ? error.message : "[[js:ui.export_failed]]");
  } finally {
    setBusy(button, false);
  }
});
ui("log-reveal").addEventListener("click", () => revealFile(exportedJournalPath));
