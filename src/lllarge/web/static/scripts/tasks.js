function statusChip(st, failed, job) {
  if (job?.direction === "upload" && st === "completed") {
    const [level, title] = uploadResult(job);
    return `<span class="m3-chip ${level}">${escapeHtml(title)}</span>`;
  }
  const [cls, label] = failed ? ["err", `[[js:ui.errors_prefix]] ${failed}`] : jdStatuses[st] || ["neutral", "[[js:ui.wait_time]]"];
  return `<span class="m3-chip ${cls}">${escapeHtml(label)}</span>`;
}

const jdStatuses = {
  draft: ["neutral", "[[js:ui.draft]]"], scanning: ["info", "[[js:ui.checking]]"], ready: ["neutral", "[[js:ui.ready]]"],
  running: ["info", "[[js:ui.running]]"], paused: ["warn", "[[js:ui.paused]]"], paused_auth: ["err", "[[js:ui.sign_in_required]]"],
  completed: ["ok", "[[js:ui.done]]"], cancelled: ["neutral", "[[js:ui.canceled]]"],
  discovered: ["neutral", "[[js:ui.found]]"], queued: ["neutral", "[[js:ui.queued]]"], in_progress: ["info", "[[js:ui.copy]]"],
  verifying: ["info", "[[js:ui.checking_file]]"], retry_wait: ["warn", "[[js:ui.waiting_to_retry]]"],
  skipped: ["neutral", "[[js:ui.skipped]]"], failed: ["err", "[[js:ui.error]]"],
};
const jdSkipReasons = {
  in_batch_duplicate: "[[js:ui.duplicate_in_selection]]", already_uploaded_local: "[[js:ui.uploaded_earlier]]",
  already_in_icloud: "[[js:ui.already_in_icloud]]", already_exists_local: "[[js:ui.already_on_computer]]",
};
const jdMediaLabels = {
  live_photo_pair:"Live Photo", live_photo_video:"[[js:ui.live_photo_video]]",
  motion_still:"[[js:ui.ss_pair_still]]", motion_movie:"[[js:ui.ss_pair_movie]]",
};
function jdMediaChip(kind) {
  return Object.hasOwn(jdMediaLabels, kind)
    ? '<span class="m3-chip neutral">' + escapeHtml(jdMediaLabels[kind]) + '</span>' : "";
}
const jd = id => document.getElementById(id);
const jdSelected = () => state.jobs.find(j => j.id === state.selectedJobId);
function jdTitle(job) {
  const upload = job.direction === "upload";
  const root = upload ? job.source_root : job.target_root;
  const name = root.split(/[\\/]/).filter(Boolean).pop() || "[[js:ui.computer]]";
  const multiple = name.match(/^(\d+) selected paths$/);
  const local = multiple ? `[[js:ui.selected]] ${multiple[1]}` : name;
  return upload ? `${local} → iCloud` : `iCloud → ${local}`;
}

// Measure the natural stack, animate its parent. Progress ticks that leave the
// geometry unchanged never restart the transition or trigger a layout read.
function watchJobLayout(frame, stack) {
  const timing = {duration: 230, easing: "cubic-bezier(.2,.75,.22,1)"};
  let height = 0, positions = new Map();
  const animations = new Map();
  function play(node, frames) {
    animations.get(node)?.cancel();
    const animation = node.animate(frames, timing);
    animations.set(node, animation);
    animation.onfinish = () => {
      if (animations.get(node) === animation) animations.delete(node);
    };
  }
  function reset() {
    for (const animation of animations.values()) animation.cancel();
    animations.clear();
    positions.clear();
    height = 0;
  }
  const observer = new ResizeObserver(([entry]) => {
    const next = entry.contentRect.height;
    if (!next || reduceMotion.matches || document.hidden) return reset();
    // Rows can survive removal of an earlier transfer. Move those rows along
    // with the queue instead of snapping them to their new vertical position.
    const rows = stack.querySelectorAll(
      "#jd-eta, #jd-activity-text:not([hidden]), .jd-transfer, .m3-banner:not([hidden])"
    );
    const current = new Map(Array.from(rows, row => [row, row.offsetTop]));
    if (height && next !== height) {
      const from = animations.get(frame)?.playState === "running"
        ? frame.getBoundingClientRect().height : height;
      play(frame, [
        {height: from + "px", overflow: "clip"},
        {height: next + "px", overflow: "clip"},
      ]);
      for (const [row, top] of current) {
        const prev = positions.get(row);
        if (prev === top) continue;
        let shift = prev === undefined ? 5 : prev - top;
        let opacity = prev === undefined ? 0 : 1;
        if (animations.get(row)?.playState === "running") {
          // Retarget from the visible position when a second change interrupts the first.
          const style = getComputedStyle(row);
          if (style.transform !== "none") shift += new DOMMatrixReadOnly(style.transform).m42;
          opacity = Number(style.opacity);
        }
        play(row, [
          {transform: "translateY(" + shift + "px)", opacity},
          {transform: "none", opacity: 1},
        ]);
      }
    }
    height = next;
    positions = current;
  });
  function restart() {
    reset();
    observer.disconnect();
    if (!reduceMotion.matches && !document.hidden) observer.observe(stack);
  }
  restart();
  reduceMotion.addEventListener("change", restart);
  document.addEventListener("visibilitychange", restart);
  return restart;
}
const jobLayoutResets = typeof ResizeObserver === "function" ? [
  watchJobLayout(jd("jd-heading-frame"), jd("jd-heading-content")),
  watchJobLayout(jd("jd-live-frame"), jd("jd-live")),
] : [];

let jobsRequest = 0, itemRequest = 0;
function selectJob(id) {
  for (const reset of jobLayoutResets) reset();
  ++jobsRequest;
  state.selectedJobId = id;
  jd("job-detail-panel").hidden = true;
  jd("jd-files").open = false;
  jd("jd-cancel-box").classList.remove("open");
  jdConfirmClose(false);
  jdMenu(false);
  reportExpanded = true;
  jdSetTab("queue");
}
async function refreshJobs() {
  const request = ++jobsRequest;
  let data;
  try {
    data = await api("/api/jobs");
  } catch {
    if (request === jobsRequest) toast("[[js:ui.jobs_refresh_failed]]");
    return;
  }
  if (request !== jobsRequest) return;
  state.jobs = data.jobs;
  const activeIds = new Set(state.jobs.filter(keepsEstimate).map(j => j.id));
  for (const id of jobEstimates.keys()) {
    if (!activeIds.has(id)) jobEstimates.delete(id);
  }
  jd("nav-jobs-count").textContent = String(state.jobs.length);
  jd("jobs-empty").hidden = state.jobs.length !== 0;
  if (!jdSelected()) selectJob(state.jobs[0]?.id ?? null);
  const list = jd("jobs-list");
  list.hidden = state.jobs.length < 2;
  if (list.hidden) {
    list.replaceChildren();
  } else {
    const focus = document.activeElement?.dataset.jid;
    list.innerHTML = state.jobs.map(j => {
      const active = j.id === state.selectedJobId;
      const time = new Date(j.created_at).toLocaleString("[[js:locale]]", {dateStyle: "short", timeStyle: "short"});
      const path = j.direction === "upload" ? j.source_root : j.target_root;
      return `<button class="job-card ${active ? "selected" : ""}" aria-pressed="${active}" data-jid="${escapeHtml(j.id)}">
        <span class="job-title" title="${escapeHtml(path)}">${escapeHtml(jdTitle(j))}</span>${statusChip(j.status, j.failed_items, j)}
        <span class="muted">${time}</span><span class="muted">${j.breakdown?.completed.files ?? j.completed_items} [[markup:ui.of]] ${j.breakdown?.planned.files ?? (j.total_items - j.skipped_items)}</span>
      </button>`;
    }).join("");
    if (focus) Array.from(list.children).find(b => b.dataset.jid === focus)?.focus({preventScroll: true});
  }
  if (state.jobs.length) renderSelectedJob();
  else jd("job-detail-panel").hidden = true;
}

jd("jobs-list").addEventListener("click", event => {
  const button = event.target.closest("[data-jid]");
  if (!button || button.dataset.jid === state.selectedJobId) return;
  selectJob(button.dataset.jid);
  refreshJobs();
});

function jdProgress(pct, bytes, total) {
  jd("jd-percent").textContent = pct === null ? "—" : `${pct}%`;
  jd("jd-volume").textContent = pct === null ? "" : `${fmtBytes(bytes)} [[js:ui.of]] ${fmtBytes(total)}`;
  jd("jd-progress").hidden = pct === null;
  jd("jd-progress").setAttribute("aria-valuenow", pct || 0);
  jd("jd-prog-fill").style.width = `${pct || 0}%`;
}

function jdActivity(name, bytes, total) {
  const node = jd("jd-activity-text");
  node.hidden = !name;
  node.textContent = name || "";
  node.title = total ? `${fmtBytes(bytes)} [[js:ui.of]] ${fmtBytes(total)}` : "";
  // Для одного большого файла показываем ход копирования до подтверждения результата.
  const j = jdSelected();
  if (name && total && singleFileProgress(j)) {
    jdProgress(Math.min(99, Math.floor(100 * bytes / total)), bytes, total);
  }
}

const transferRows = new Map();
function renderTransfers(j, files) {
  const host = jd("jd-transfers");
  host.hidden = !files.length;
  const active = new Set(files.map(f => j.id + "/" + f.item_id));
  for (const [key, row] of transferRows) {
    if (active.has(key)) continue;
    row.remove();
    transferRows.delete(key);
  }
  for (const f of files) {
    const key = j.id + "/" + f.item_id;
    let row = transferRows.get(key);
    if (!row) {
      row = document.createElement("div");
      row.className = "jd-transfer";
      row.innerHTML = '<span class="jd-transfer-name"></span><span class="muted"></span>' +
        '<span class="jd-transfer-rate"></span><div class="m3-progress" role="progressbar">' +
        '<div class="m3-progress-bar"></div></div>';
      host.append(row);
      transferRows.set(key, row);
    }
    const [name, volume, rate, bar] = row.children;
    const total = f.total_bytes, done = f.bytes_done;
    const pct = total ? Math.min(100, Math.floor(100 * done / total)) : null;
    name.textContent = name.title = f.filename;
    volume.textContent = total ? fmtBytes(done) + " [[js:ui.of]] " + fmtBytes(total) + " · " + pct + "%" : fmtBytes(done);
    rate.textContent = pct === 100 ? (j.direction === "upload" ? "[[js:ui.waiting_for_icloud]]" : "[[js:ui.checking_file]]")
      : f.speed_bps ? fmtRate(f.speed_bps) : done ? "[[js:ui.zero_rate]]" : "[[js:ui.preparing]]";
    bar.hidden = pct === null;
    bar.setAttribute("aria-label", f.filename);
    bar.setAttribute("aria-valuenow", pct || 0);
    bar.firstElementChild.style.width = (pct || 0) + "%";
  }
}

function jobTimeLeft(j, rt, files) {
  if (j.status !== "running" || rt.audit_phase || (rt.network_state && rt.network_state !== "online")) return "";
  const queued = j.queued_bytes ?? (j.transfer_bytes - j.transferred_bytes);
  if (!queued || (!files.length && rt.awaiting_confirmation > 0 && rt.awaiting_confirmation >= j.queued_items)) return "";
  // File progress includes resume offsets. The average rate excludes these bytes.
  const inFlight = files.reduce((sum, f) => sum + f.bytes_done, 0);
  const seconds = (queued - inFlight) / rt.average_bps;
  if (!Number.isFinite(seconds) || seconds <= 0) return "";
  return "[[js:ui.time_remaining]] " + formatTimeLeft(seconds);
}

const ETA_REFRESH_MS = 30_000;
const jobEstimates = new Map();
const keepsEstimate = j => ["running", "paused", "paused_auth"].includes(j.status);

function jobEstimateText(j, rt, files) {
  if (j.status === "running" && rt.review_at) {
    const minutes = Math.max(1, Math.ceil((rt.review_at - Date.now()/1000) / 60));
    return "[[js:ui.review_wait]]".replace("{0}", minutes);
  }
  if (!keepsEstimate(j)) {
    jobEstimates.delete(j.id);
    if (j.status === "cancelled") return "[[js:ui.canceled]]";
    if (j.status === "completed") {
      if (j.breakdown) return reportOutcome(j);
      return j.failed_items ? "[[js:ui.completed_with_errors]]" : "[[js:ui.copy_complete]]";
    }
    return "[[js:ui.eta_after_start]]";
  }
  // Runtime events arrive twice a second. Only a usable sample starts the
  // next interval, so a temporary outage cannot erase or delay an estimate.
  const previous = jobEstimates.get(j.id);
  const now = performance.now();
  if (!previous || now - previous.at >= ETA_REFRESH_MS) {
    const text = jobTimeLeft(j, rt, files);
    if (text) {
      jobEstimates.set(j.id, {at: now, text});
      return text;
    }
  }
  if (previous) return previous.text;
  return j.status === "running" ? "[[js:ui.estimating_time_remaining]]" : "[[js:ui.eta_after_resume]]";
}

function jobHealth(j, rt) {
  if (j.status === "paused_auth" || (j.status === "running" && rt.network_state === "auth_expired")) {
    return ["error", "[[js:ui.auth_stopped]]"];
  }
  if (j.status === "paused" && rt.worker_failed) {
    return ["error", "[[js:ui.internal_error]]"];
  }
  if (j.status === "paused" && rt.audit_failed) {
    return ["error", "[[js:ui.verify_interrupted]]"];
  }
  if (j.status === "completed") {
    if (j.direction === "upload" && j.breakdown) {
      const [level, label] = uploadResult(j);
      return [level === "err" ? "error" : level === "warn" ? "warning" : "ok", label];
    }
    if (j.failed_items && !j.completed_items) return ["error", "[[js:ui.all_failed]]"];
    if (j.failed_items) return ["warning", "[[js:ui.copy_failed_prefix]] " + jdFiles(j.failed_items) + "."];
    if (needsReview(j.audit)) {
      return ["warning", "[[js:ui.review_audit]]"];
    }
    return j.completed_items ? ["ok", "[[js:ui.copy_complete]]"] : null;
  }
  // A manual pause, a cancelled job or an unstarted queue has no live transfer.
  if (j.status !== "running") return null;
  const code = rt.http_status ? " [[js:ui.code]] " + rt.http_status + ")" : "";
  if (rt.network_state === "server_wait") {
    const reason = rt.http_status === 503 ? "iCloud" : "[[js:ui.icloud_limited_requests]]";
    const retry = rt.retry_in_sec > 0 ? "[[js:ui.retrying_in]] " + Math.ceil(rt.retry_in_sec) + " [[js:ui.seconds_short]]" : "[[js:ui.will_retry_automatically]]";
    return ["warning", reason + code + " · " + retry];
  }
  if (rt.network_state === "recovering") {
    return ["warning", "[[js:ui.recovery_probe]]"];
  }
  if (rt.network_state === "offline") {
    return ["warning", "[[js:ui.temporary_transfer_error]]" + code + "[[js:ui.retry_suffix]]"];
  }
  if (j.failed_items) return ["warning", "[[js:ui.copy_warning]] " + j.failed_items + "."];
  if (rt.audit_phase) return ["ok", "[[js:ui.checking_against_icloud]]"];
  if (rt.awaiting_confirmation && !rt.transfers?.length) return ["ok", "[[js:ui.waiting_for_icloud_confirmation]]"];
  return ["ok", "[[js:ui.healthy]]"];
}

const healthDot = jd("jd-health");
healthDot.addEventListener("keydown", event => {
  if (event.key === "Escape") healthDot.classList.add("dismissed");
});
for (const event of ["pointerenter", "focus"]) {
  healthDot.addEventListener(event, () => healthDot.classList.remove("dismissed"));
}

function renderRuntime(j) {
  const running = j.status === "running", rt = j.runtime || {};
  const canRetry = j.failed_items > 0 && !["cancelled", "paused_auth"].includes(j.status);
  const reviewing = running && (rt.audit_phase === "final" || !!rt.review_only);
  const retry = jd("btn-retry-all-q");
  retry.hidden = !canRetry || reviewing;
  jd("jd-retry-wait").hidden = !canRetry || !reviewing;
  if (!retry.hidden) {
    const prefix = running && rt.audit_phase === "prepare" ? "[[js:ui.retry_after_check_prefix]]" : "[[js:ui.retry_count_prefix]]";
    const label = prefix + j.failed_items + ")";
    if (retry.textContent !== label) retry.textContent = label;
  }
  const files = running ? rt.transfers || [] : [];
  const awaiting = running && j.direction === "upload" && rt.awaiting_confirmation > 0;
  const eta = jobEstimateText(j, rt, files);
  if (jd("jd-eta-text").textContent !== eta) jd("jd-eta-text").textContent = eta;
  renderTransfers(j, files);
  if (running && rt.audit_phase) {
    jdActivity(rt.audit_phase === "final" ? "[[js:ui.verifying_icloud_uploads]]" : "[[js:ui.comparing_queue_with_icloud]]");
  } else {
    jdActivity(running && !awaiting && !files.length && rt.current_file, rt.current_file_bytes || 0, rt.current_file_total);
  }
  if (singleFileProgress(j)) {
    if (awaiting) jdProgress(99, j.transfer_bytes, j.transfer_bytes);
    else if (files.length === 1 && files[0].total_bytes) {
      const f = files[0];
      jdProgress(Math.min(99, Math.floor(100 * f.bytes_done / f.total_bytes)), f.bytes_done, f.total_bytes);
    }
  }
  if (running) {
    const operation = j.direction === "upload" ? "[[js:ui.uploading]]" : "[[js:ui.downloading]]";
    jd("jd-meta").textContent = operation + (rt.average_bps > 0 ? " [[js:ui.average_speed_prefix]] " + fmtRate(rt.average_bps) : "");
  }
  const health = jobHealth(j, rt);
  healthDot.hidden = !health;
  if (health) {
    healthDot.setAttribute("data-state", health[0]);
    healthDot.setAttribute("aria-label", health[1]);
  }
}

function updateRuntime(data) {
  const j = jdSelected();
  if (!j || j.id !== data.job_id || j.status !== "running") return;
  j.runtime = data.runtime;
  renderRuntime(j);
}

function renderSelectedJob() {
  const j = jdSelected();
  if (!j) return;
  const upload = j.direction === "upload", running = j.status === "running";
  const copying = upload ? "[[js:ui.uploading]]" : "[[js:ui.downloading]]";
  const done = j.status === "completed", cancelled = j.status === "cancelled";
  const total = Math.max(0, j.total_items - j.skipped_items);
  const remaining = Math.max(0, total - j.completed_items - j.failed_items);
  const pct = jobProgress(j);
  jd("job-detail-panel").hidden = false;
  const report = done && upload && j.audit;
  const review = done && upload && uploadResult(j)[0] !== "ok";
  renderUploadResult(j);
  state.smartReview?.renderJob(j);
  const success = done && !review && total > 0 && !j.failed_items && j.completed_items === total;
  jd("jd-audit").hidden = !report;
  if (report) {
    jd("jd-audit").className = review ? "m3-banner warn" : "row";
    const parts = ["[[js:ui.verified_by_content]] " + (report.verified || 0)];
    if (report.unknown) parts.push("[[js:ui.not_fully_verified]] " + report.unknown);
    if (report.missing) parts.push("[[js:ui.not_yet_indexed]] " + report.missing);
    if (report.different) parts.push("[[js:ui.different]] " + report.different);
    if (report.unresolved) parts.push("[[js:ui.unconfirmed]] " + report.unresolved);
    parts.push(report.baseline ? "[[js:ui.new_copies]] " + report.copies : "[[js:ui.no_initial_snapshot]]");
    if (report.incomplete) parts.push("[[js:ui.incomplete_library]] " + report.incomplete);
    jd("jd-audit-text").textContent = parts.join(" · ");
    jd("jd-duplicates").textContent = report.baseline ? "[[js:ui.view_duplicates]]" : "[[js:ui.entire_library]]";
  }
  jd("job-detail-panel").setAttribute("data-result", success ? "success" : "");
  jd("jd-arrow").setAttribute("d", upload ? "M12 15V4m-5 5 5-5 5 5" : "M12 4v11m-5-5 5 5 5-5");
  jd("jd-title").textContent = jdTitle(j);
  jd("jd-title").title = upload ? j.source_root : j.target_root;
  jd("jd-meta").textContent = running ? copying
    : done && upload ? uploadResult(j)[1] : done && j.failed_items ? "[[js:ui.completed_with_errors]]" : jdStatuses[j.status]?.[1] || copying;
  const planFiles = j.breakdown?.planned.files ?? total;
  const doneFiles = j.breakdown?.completed.files ?? j.completed_items;
  const counts = !planFiles && upload ? "[[js:ui.no_upload_needed]]" :
    !planFiles && j.skipped_items ? "[[js:ui.duplicates_only]]" :
    `${doneFiles.toLocaleString("[[js:locale]]")} [[js:ui.of]] ${jdFiles(planFiles, true, true)}`;
  jd("jd-file-count").textContent = counts;
  jd("jd-info").setAttribute("aria-label", counts + " · [[js:ui.report]]");
  jd("jd-outcome").hidden = !done;
  jd("jd-outcome").textContent = j.failed_items ? "[[js:ui.issues_link]]" : "[[js:ui.report]]";
  jd("jd-eta").setAttribute("data-result", done ? (j.failed_items || review ? "warning" : "done") : "");
  jd("jd-eta").title = done ? "" : "[[js:ui.eta_hint]]";
  jd("jd-state-icon").setAttribute("d", done ? (j.failed_items || review ? "M12 7v6m0 3v.5" : "m8 12 3 3 5-6") : "M12 7v5l3 2");
  jdProgress(pct, j.transferred_bytes, j.transfer_bytes);
  renderRuntime(j);

  jd("jd-toggle-btn").hidden = !["running", "ready", "paused"].includes(j.status) || (j.status === "ready" && !remaining);
  jd("jd-toggle-label").textContent = running ? "[[js:ui.pause]]" : j.status === "paused" ? "[[js:ui.resume]]" : "[[js:ui.start]]";
  jd("jd-toggle-icon").setAttribute("d", running ? "M6 5h3v14H6zm9 0h3v14h-3z" : "M7 4v16l12-8z");
  jd("jd-cancel").hidden = done || cancelled;
  jd("jd-close").hidden = !done && !cancelled;
  if (jd("jd-close").hidden) jdConfirmClose(false);
  if (done || cancelled) jd("jd-cancel-box").classList.remove("open");
  jd("jd-auth-banner").hidden = j.status !== "paused_auth";
  jd("jd-errors").hidden = !j.failed_items || (done && !!j.breakdown);
  jd("jd-failed-count").textContent = `[[js:ui.copy_failed_prefix]] ${jdFiles(j.failed_items)}`;
  if (jd("jd-files").open) renderJobItems();
}

function jdSetTab(tab, filter = "") {
  ++itemRequest;
  state.subtab = tab;
  state.reportFilter = filter;
  jd("jd-filter").hidden = !filter;
  jd("jd-filter-name").textContent = reportLabels[filter] || "";
  jd("jd-summary").hidden = true;
  jd("jd-items").hidden = false;
  jd("jd-tools").hidden = tab === "report";
  jd("jd-info").setAttribute("aria-expanded", tab === "report" && jd("jd-files").open);
  state.itemOffset = 0;
  document.querySelectorAll("#jd-subtabs button").forEach(button => {
    const active = button.dataset.sub === (tab === "exclusions" ? "report" : tab);
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", active);
  });
  jd("jd-search").value = "";
  jd("jd-search").hidden = tab === "report";
  jd("jd-sub-actions").hidden = tab !== "quarantine";
  for (const id of ["jd-thead", "jd-tbody", "jd-pages"]) jd(id).replaceChildren();
}
function jdOpenTab(tab, filter = "") {
  jdSetTab(tab, filter);
  if (jd("jd-files").open) renderJobItems();
  else jd("jd-files").open = true;
  document.querySelector("#jd-subtabs .active").focus();
}
jd("jd-files").addEventListener("toggle", () => {
  jd("jd-info").setAttribute("aria-expanded", state.subtab === "report" && jd("jd-files").open);
  if (jd("jd-files").open) renderJobItems();
  else ++itemRequest;
});
document.querySelectorAll("#jd-subtabs button").forEach(b => b.addEventListener("click", () => jdOpenTab(b.dataset.sub)));
jd("jd-show-errors").addEventListener("click", () => jdOpenTab("quarantine"));
jd("jd-report").addEventListener("click", () => jdOpenTab("report"));
jd("jd-search").addEventListener("input", () => {
  state.itemOffset = 0;
  renderJobItems();
});

async function renderJobItems() {
  const request = ++itemRequest, jid = state.selectedJobId;
  if (!jid || !jd("jd-files").open) return;
  const thead = jd("jd-thead"), tbody = jd("jd-tbody");
  const base = `/api/jobs/${encodeURIComponent(jid)}`;
  if (state.subtab === "report") {
    const job = jdSelected();
    if (job?.breakdown) {
      renderUploadReport(job, base);
      return;
    }
    thead.innerHTML = "<th>[[markup:ui.file_and_error_report]]</th><th>[[markup:ui.download]]</th>";
    tbody.innerHTML = ["csv", "json"].map(format => `<tr>
      <td>${format === "csv" ? "[[markup:ui.spreadsheet]]" : "[[markup:ui.data]]"}</td>
      <td><a class="m3-btn tonal sm" href="${base}/report?format=${format}&amp;token=${encodeURIComponent(TOKEN)}">[[markup:ui.download]] ${format.toUpperCase()}</a></td>
    </tr>`).join("");
    return;
  }

  const search = encodeURIComponent(jd("jd-search").value.trim());
  let data;
  try {
    const filter = state.reportFilter;
    const endpoint = scanReasons.includes(filter) ? "exclusions?" :
      "items?tab=" + (filter === "pending" ? "pending" : state.subtab) + "&";
    data = await api(`${base}/${endpoint}reason=${encodeURIComponent(filter)}&search=${search}&limit=50&offset=${state.itemOffset}`);
  } catch {
    if (request !== itemRequest) return;
    jd("jd-pages").replaceChildren();
    tbody.innerHTML = '<tr><td colspan="4">[[markup:ui.files_failed]] <button class="m3-btn sm">[[markup:ui.retry]]</button></td></tr>';
    tbody.querySelector("button").addEventListener("click", renderJobItems);
    return;
  }
  if (request !== itemRequest) return;
  if (state.itemOffset && state.itemOffset >= data.total) {
    state.itemOffset = 0;
    return renderJobItems();
  }
  renderPages("jd-pages", data, offset => { state.itemOffset = offset; renderJobItems(); });
  const empty = label => `<tr><td colspan="4" class="muted">${search ? "[[markup:ui.no_results]]" : label}</td></tr>`;
  if (scanReasons.includes(state.reportFilter)) {
    thead.innerHTML = "<th>[[markup:ui.scan_paths]]</th><th>[[markup:ui.file_size]]</th>";
    tbody.innerHTML = data.items.map(it =>
      `<tr><td>${escapeHtml(it.path)}</td><td class="nowrap">${it.size_bytes == null ? "—" : fmtBytes(it.size_bytes)}</td></tr>`
    ).join("") || empty("[[markup:ui.no_results]]");
  } else if (state.subtab === "skips") {
    thead.innerHTML = "<th>[[markup:ui.skipped]]</th><th>[[markup:ui.reason]]</th><th>[[markup:ui.original]]</th>";
    tbody.innerHTML = data.items.map(it => `<tr>
      <td>${[it.primary_path,it.companion_path].filter(Boolean).map(escapeHtml).join("<br>")} ${jdMediaChip(it.item_kind)}</td>
      <td>${jdSkipReasons[it.skip_reason] || "[[markup:ui.duplicate]]"}</td>
      <td class="muted">${escapeHtml(it.duplicate_of_path || "—")}</td>
    </tr>`).join("") || empty("[[markup:ui.no_duplicates]]");
  } else if (state.subtab === "quarantine") {
    thead.innerHTML = "<th>[[markup:ui.file]]</th><th>[[markup:ui.file_size]]</th><th>[[markup:ui.what_happened]]</th><th>[[markup:ui.action]]</th>";
    tbody.innerHTML = data.items.map(it => `<tr>
      <td>${escapeHtml(it.filename)} ${jdMediaChip(it.item_kind)}</td>
      <td class="nowrap">${fmtBytes(it.total_size_bytes)}</td>
      <td>${escapeHtml(it.last_error_user_message || "[[markup:ui.copy_error]]")}</td>
      <td><button class="m3-btn sm" data-reveal="${escapeHtml(it.primary_path)}">[[markup:ui.show]]</button>
        ${it.upload_uncertain && it.last_error_code === "UploadUnconfirmed" && ["paused", "completed"].includes(jdSelected()?.status)
          ? `<button class="m3-btn sm" data-resend="${it.id}">[[markup:ui.upload_again]]</button>` : ""}
      </td>
    </tr>`).join("") || empty("[[markup:ui.no_errors]]");
    tbody.querySelectorAll("[data-resend]").forEach(b => b.addEventListener("click", () => {
      const item = data.items.find(it => it.id === Number(b.dataset.resend));
      if (!item || jid !== state.selectedJobId) return;
      if (window.confirm(`[[js:ui.resend_confirmation]]\n\n${item.last_error_user_message}\n\n[[js:ui.resend_warning]]`)) {
        jdAction("retry-failed", {item_ids: [item.id], confirm_resend: true});
      }
    }));
    tbody.querySelectorAll("[data-reveal]").forEach(b =>
      b.addEventListener("click", () => revealFile(b.dataset.reveal)));
  } else {
    thead.innerHTML = "<th>[[markup:ui.file]]</th><th>[[markup:ui.file_size]]</th><th>[[markup:ui.status]]</th><th>[[markup:ui.date_taken]]</th>";
    tbody.innerHTML = data.items.map(it => `<tr>
      <td>${escapeHtml(it.filename)} ${jdMediaChip(it.item_kind)}</td>
      <td class="nowrap">${fmtBytes(it.total_size_bytes)}</td>
      <td class="nowrap">${statusChip(it.status)}${it.audit_status && jdSelected()?.audit ? "<br><small>" +
        ({verified:"[[markup:ui.sha_256_matches]]", missing:"[[markup:ui.not_indexed]]", different:"[[markup:ui.file_differs]]", unknown:"[[markup:ui.file_unverified]]"}[it.audit_status] || "") + "</small>" : ""}</td>
      <td class="muted">${escapeHtml(it.captured_at?.slice(0, 10) || "—")}</td>
    </tr>`).join("") || empty("[[markup:ui.queue_is_empty]]");
  }
}

function jdMenu(open) {
  jd("jd-more").hidden = !open;
  jd("jd-more-btn").setAttribute("aria-expanded", open);
}
jd("jd-more-btn").addEventListener("click", () => jdMenu(jd("jd-more").hidden));
document.addEventListener("click", event => {
  if (!jd("jd-more").hidden && !jd("jd-more-btn").contains(event.target)) jdMenu(false);
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !jd("jd-more").hidden) {
    jdMenu(false);
    jd("jd-more-btn").focus();
  }
});

// Bind both confirmations to the displayed job, even across background refreshes.
let removal = null;
const closeDialog = jd("jd-close-box"), closeWord = jd("jd-close-word"), closeOK = jd("jd-close-yes");
function jdConfirmClose(open) {
  if (removal?.timer) clearInterval(removal.timer);
  removal = null;
  if (closeDialog.open) closeDialog.close();
  jd("jd-close").setAttribute("aria-expanded", String(open));
  closeWord.value = "";
  closeOK.disabled = true;
  closeOK.textContent = "OK";
  jd("jd-close-input").hidden = false;
  jd("jd-close-final").hidden = true;
  if (!open) return;
  const job = jdSelected();
  removal = {id:job.id, updated:job.updated_at};
  jd("jd-close-target").textContent = jdTitle(job) + " · " + job.id;
  closeDialog.showModal();
  closeWord.focus();
}
const validRemoval = () => ["DELETE", "\u0423\u0414\u0410\u041B\u0418\u0422\u042C"].includes(closeWord.value);
closeWord.addEventListener("input", () => {
  closeOK.disabled = !removal || removal.busy || removal.challenge || !validRemoval();
});
jd("jd-close").addEventListener("click", () => {
  if (!jd("jd-close").hidden) jdConfirmClose(true);
});
closeDialog.addEventListener("cancel", () => jdConfirmClose(false));
jd("jd-close-no").addEventListener("click", () => jdConfirmClose(false));
closeOK.addEventListener("click", async () => {
  const r = removal;
  if (!r || r.busy || closeOK.disabled || !closeDialog.open) return;
  if (jdSelected()?.id !== r.id || jdSelected().updated_at !== r.updated) return jdConfirmClose(false);
  if (r.challenge) {
    if (performance.now() < r.ready) return;
    jdConfirmClose(false);
    return jdAction("close", {challenge:r.challenge});
  }
  if (!validRemoval()) return;
  closeOK.disabled = r.busy = true;
  try {
    const answer = await api("/api/jobs/" + encodeURIComponent(r.id) + "/close/prepare",
      {method:"POST", body:{word:closeWord.value}});
    if (r !== removal) return;
    r.challenge = answer.challenge;
    r.busy = false;
    closeWord.value = "";
    jd("jd-close-input").hidden = true;
    jd("jd-close-final").hidden = false;
    jd("jd-close-no").focus();
    r.ready = performance.now() + 5000;
    function tick() {
      if (removal !== r) return;
      const left = Math.ceil((r.ready - performance.now()) / 1000);
      closeOK.textContent = left > 0 ? "[[js:ui.confirm_remove_time]]".replace("{0}", left) : "OK";
      closeOK.disabled = left > 0;
      if (left <= 0) clearInterval(r.timer);
    }
    r.timer = setInterval(tick, 125);
    tick();
  } catch (err) {
    if (r === removal) {
      jdConfirmClose(false);
      toast(err.message);
    }
  }
});
jd("jd-cancel").addEventListener("click", () => {
  jd("jd-cancel-box").classList.add("open");
  jd("jd-cancel-no").focus();
});
jd("jd-cancel-no").addEventListener("click", () => {
  jd("jd-cancel-box").classList.remove("open");
  jd("jd-more-btn").focus();
});

async function jdAction(action, body) {
  const j = jdSelected();
  if (!j || jd("jd-toggle-btn").disabled) return;
  const controls = ["jd-toggle-btn", "jd-cancel", "jd-cancel-yes", "btn-retry-all-q",
    "jd-result-retry", "jd-deep", "jd-recheck",
    "jd-close", "jd-close-yes"].map(jd);
  controls.forEach(b => { b.disabled = true; });
  if (action === "pause") toast("[[js:ui.pausing]]");
  try {
    const res = await api(`/api/jobs/${encodeURIComponent(j.id)}/${action}`, {method: "POST", body});
    if (action === "close") {
      if (j.id === state.selectedJobId) selectJob(null);
      toast("[[js:ui.task_removed_from_list]]");
    }
    if (action === "retry-failed") {
      const preparing = j.status === "running" && j.runtime?.audit_phase === "prepare";
      toast((preparing ? "[[js:ui.queued_after_check]]" : "[[js:ui.requeued]]") + " " + res.requeued);
    }
    if (j.id === state.selectedJobId) jd("jd-cancel-box").classList.remove("open");
  } catch (e) {
    toast(e.message);
  } finally {
    await refreshJobs();
    controls.forEach(b => { b.disabled = false; });
  }
}
jd("jd-recheck").addEventListener("click", () => jdAction("start"));
jd("jd-toggle-btn").addEventListener("click", () => jdAction(jdSelected()?.status === "running" ? "pause" : "start"));
jd("btn-retry-all-q").addEventListener("click", () => jdAction("retry-failed"));
jd("jd-cancel-yes").addEventListener("click", () => {
  if (jd("jd-cancel-box").classList.contains("open")) jdAction("cancel");
});
