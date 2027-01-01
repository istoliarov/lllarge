// Values come from the same snapshot as the card. Never contact iCloud or
// count network attempts (including retries) as additional source bytes.
const scanReasons = ["excluded_format", "system_file", "still_only", "smart_unlisted",
  "smart_manifest", "smart_ambiguous", "smart_size", "smart_filtered", "smart_invalid_media",
  "smart_unreadable", "smart_unsafe"];
const reportLabels = {
  smart_unlisted: "[[js:ui.ss_unlisted]]",
  smart_manifest: "[[js:ui.ss_manifest]]",
  smart_ambiguous: "[[js:ui.ss_ambiguous]]",
  smart_size: "[[js:ui.ss_size]]",
  smart_filtered: "[[js:ui.ss_filtered]]",
  smart_invalid_media: "[[js:ui.ss_invalid_media]]",
  smart_unreadable: "[[js:ui.ss_unreadable]]",
  smart_unsafe: "[[js:ui.ss_unsafe]]",
  in_batch_duplicate: "[[js:ui.batch_copies]]",
  already_in_icloud: "[[js:ui.already_in_icloud]]",
  already_uploaded_local: "[[js:ui.past_uploads]]",
  excluded_format: "[[js:ui.excluded_format]]",
  system_file: "[[js:ui.system_file]]",
  still_only: "[[js:ui.still_only]]",
  other: "[[js:ui.other_excluded]]",
  pending: "[[js:ui.pending_size]]",
  issues: "[[js:ui.errors]]",
  review: "[[js:ui.review_files]]",
};
let reportExpanded = true;

function singleFileProgress(j) {
  return (j.breakdown?.planned.files ?? j.total_items - j.skipped_items) === 1 && !j.completed_items;
}

function jobProgress(j) {
  const planned = j.total_items - j.skipped_items;
  if (!planned) return null;
  const ratio = j.transfer_bytes > 0 ? j.transferred_bytes / j.transfer_bytes : j.completed_items / planned;
  // A zero-byte failure must not produce a successful 100% result.
  return Math.min(j.completed_items === planned ? 100 : 99, Math.floor(100 * ratio));
}

function needsReview(a) {
  return a && (a.missing || a.different || a.unresolved || a.unknown || a.copies);
}

function uploadResult(j) {
  const failed = j.breakdown?.failed.files ?? j.failed_items;
  if (failed) return ["err", "[[js:ui.completed_with_errors]]"];
  const audit = j.audit;
  if (j.failed_items || !audit || needsReview(audit) || !audit.baseline || state.smartReview?.needsReview(j) ||
      (audit.verified || 0) !== j.completed_items) {
    return ["warn", "[[js:ui.result_review]]"];
  }
  return ["ok", "[[js:ui.result_verified]]"];
}

function renderUploadResult(j) {
  const panel = jd("jd-result");
  panel.hidden = j.status !== "completed" || j.direction !== "upload";
  if (panel.hidden) return;
  const [level, title] = uploadResult(j);
  panel.setAttribute("data-level", level);
  jd("jd-result-title").textContent = title;
  const a = j.audit, b = j.breakdown;
  const parts = ["[[js:ui.result_files]] " + (b?.completed.files ?? j.completed_items)];
  if (b?.failed.files) parts.push("[[js:ui.failed_size]] " + b.failed.files);
  if (b?.unconfirmed.files) parts.push("[[js:ui.uncertain_size]] " + b.unconfirmed.files);
  if (state.smartReview) parts.push(...state.smartReview.liveResults(j));
  if (a) {
    parts.push("[[js:ui.verified_by_content]] " + (a.verified || 0));
    if (a.recovery_attempted) parts.push("[[js:ui.recovery_count]] " + a.recovery_attempted);
    if (a.missing) parts.push("[[js:ui.not_yet_indexed]] " + a.missing);
    if (a.unknown) parts.push("[[js:ui.not_fully_verified]] " + a.unknown);
    if (a.different) parts.push("[[js:ui.different]] " + a.different);
    parts.push(a.baseline ? "[[js:ui.new_copies]] " + (a.copies || 0) : "[[js:ui.no_initial_snapshot]]");
  } else parts.push("[[js:ui.audit_no_data]]");
  jd("jd-result-detail").textContent = parts.join(" · ");
  jd("jd-result-issues").hidden = !j.failed_items;
  jd("jd-result-retry").hidden = !j.failed_items;
  jd("jd-result-copies").hidden = !a;
  jd("jd-result-copies").textContent = a?.baseline ? "[[js:ui.view_duplicates]]" : "[[js:ui.entire_library]]";
  jd("jd-result-review").hidden = !(a?.missing || a?.unknown || a?.different);
  jd("jd-deep").hidden = !j.completed_items && !b?.unconfirmed.files;
}

jd("jd-result-report").addEventListener("click", () => jdOpenTab("report"));
jd("jd-result-issues").addEventListener("click", () => jdOpenTab("quarantine"));
jd("jd-result-review").addEventListener("click", () => jdOpenTab("queue", "review"));
jd("jd-result-retry").addEventListener("click", () => jdAction("retry-failed"));
jd("jd-result-copies").addEventListener("click", () => jd("jd-duplicates").click());
jd("jd-deep").addEventListener("click", () => {
  if (window.confirm("[[js:ui.full_prompt]]")) return jdAction("start?deep=true");
});

function reportSize(totals, scale = totals.bytes) {
  const bytes = totals.bytes;
  if (totals.unknown_sizes && !bytes) return "—";
  // Keep comparable values in the same unit, but never round a small file down to zero.
  const unit = scale >= 1024 ** 4 ? 4 : scale >= 1024 ** 3 ? 3 : 0;
  const value = unit && bytes >= .01 * 1024 ** unit ?
    (bytes / 1024 ** unit).toFixed(2).replace(".", "[[js:ui.decimal]]") +
      (unit === 4 ? " [[js:ui.tb]]" : " [[js:ui.gb]]") : fmtBytes(bytes);
  return (totals.unknown_sizes ? "≥ " : "") + value;
}

function reportOutcome(j) {
  const {failed, unconfirmed, excluded, planned} = j.breakdown;
  if (failed.files || unconfirmed.files) {
    return [[failed, "[[js:ui.failed_size]]"], [unconfirmed, "[[js:ui.uncertain_size]]"]]
      .filter(([t]) => t.files)
      .map(([t,label]) => label + " · " + jdFiles(t.files) + " · " + reportSize(t, planned.bytes)).join(" · ");
  }
  if (needsReview(j.audit)) return "[[js:ui.review_audit]]";
  if (!planned.files) return "[[js:ui.no_upload_needed]]";
  return "[[js:ui.all_planned]]" + (excluded.files ? " · [[js:ui.excluded_short]] " + reportSize(excluded, j.breakdown.source.bytes) : "");
}

function reportCopy(j) {
  const b = j.breakdown;
  const fill = (text, first, second) => text.replace("{0}", first).replace("{1}", second);
  const done = j.status === "completed";
  const known = b.scan_recorded && !b.source.unknown_sizes;
  const notes = [];
  let title;
  if (!b.planned.files) {
    title = "[[js:ui.no_upload_needed]]";
  } else if (done || j.status === "cancelled") {
    const explain = done && known && b.excluded.files && !j.failed_items &&
      reportSize(b.source) !== reportSize(b.completed);
    title = fill(explain ? "[[js:ui.why_volume]]" : "[[js:ui.amount_done]]",
      reportSize(b.completed), reportSize(known ? b.source : b.planned));
  } else if (j.status === "running" && singleFileProgress(j)) {
    title = "[[js:ui.plan_size]] · " + reportSize(b.planned);
    notes.push("[[js:ui.size_progress_note]]");
  } else {
    const files = Math.floor(100 * b.completed.files / b.planned.files);
    title = fill("[[js:ui.two_ratios]]", jobProgress(j), files);
    if (b.completed.files && b.pending.files && !j.failed_items) {
      notes.push(fill("[[js:ui.size_comparison]]", fmtBytes(b.pending.bytes / b.pending.files),
        fmtBytes(b.completed.bytes / b.completed.files)));
    } else if (j.status === "running" && !j.failed_items) {
      notes.push("[[js:ui.size_progress_note]]");
    }
  }
  if (done) {
    const filters = scanReasons.reduce((sum, key) => sum + (b.reasons[key]?.bytes || 0), 0);
    const duplicates = b.excluded.bytes - filters;
    if (duplicates) notes.push("[[js:ui.skip_duplicates]]".replace("{0}", reportSize({bytes:duplicates}, b.source.bytes)));
    if (filters && !b.source.unknown_sizes) notes.push("[[js:ui.skip_filters]]".replace("{0}", reportSize({bytes:filters}, b.source.bytes)));
    if (!j.failed_items && !b.excluded.files && b.planned.files) notes.push("[[js:ui.plan_unchanged]]");
  }
  if (b.failed.files) notes.push("[[js:ui.failure_hint]]");
  if (b.unconfirmed.files) notes.push("[[js:ui.uncertain_hint]]");
  if (done && needsReview(j.audit)) notes.push("[[js:ui.review_audit]]");
  return {title, detail:notes.join(" ")};
}

function renderUploadReport(j, base) {
  const b = j.breakdown;
  const copy = reportCopy(j);
  jd("jd-summary").hidden = false;
  jd("jd-items").hidden = true;
  jd("jd-report-title").textContent = copy.title;
  jd("jd-explanation").textContent = copy.detail;
  jd("jd-explanation").hidden = !copy.detail;
  const rows = [];
  function row(label, amount, style, filter = "") {
    const expand = filter === "expand" ? ` aria-expanded="${reportExpanded}"` : "";
    const action = filter ? `<button class="jd-text-btn" data-filter="${filter}"${expand}>${escapeHtml(label)}</button>` : escapeHtml(label);
    rows.push(`<tr class="${style}"><td>${action}</td><td>${amount.files.toLocaleString("[[js:locale]]")}</td><td>${reportSize(amount,b.source.bytes)}</td></tr>`);
  }
  row(b.scan_recorded ? "[[js:ui.scan_source]]" : "[[js:ui.scan_known]]", b.source, "jd-total");
  if (b.excluded.files) {
    row("[[js:ui.omitted]]", b.excluded, "jd-omitted", "expand");
    if (reportExpanded) {
      for (const key of Object.keys(reportLabels)) {
        const value = b.reasons[key];
        if (value) row(reportLabels[key], value, "jd-reason", key);
      }
    }
  }
  row("[[js:ui.plan_size]]", b.planned, "jd-plan");
  row("[[js:ui.uploaded_label]]", b.completed, "jd-uploaded");
  if (b.pending.files) row(j.status === "cancelled" ? "[[js:ui.not_processed]]" : reportLabels.pending,
    b.pending, "jd-pending", "pending");
  if (b.failed.files) row("[[js:ui.failed_size]]", b.failed, "jd-issue", "issues");
  if (b.unconfirmed.files) row("[[js:ui.uncertain_size]]", b.unconfirmed, "jd-issue", "issues");
  const tbody = jd("jd-ledger-rows");
  const focused = document.activeElement?.dataset.filter;
  tbody.innerHTML = rows.join("");
  if (focused) Array.from(tbody.querySelectorAll("button")).find(b => b.dataset.filter === focused)?.focus({preventScroll:true});
  const notes = [];
  if (!b.scan_recorded) notes.push("[[js:ui.legacy_scan]]");
  if (b.source.unknown_sizes) notes.push("[[js:ui.unknown_sizes]]");
  if (b.reasons.already_uploaded_local) notes.push("[[js:ui.past_hint]]");
  const filtered = scanReasons.reduce((sum,key) => sum + (b.reasons[key]?.files || 0), 0);
  if (b.source.files - filtered > j.total_items) notes.push("[[js:ui.live_count_note]]");
  jd("jd-scan-note").textContent = notes.join(" ");
  jd("jd-scan-note").hidden = !notes.length;
  jd("jd-audit-phase").textContent = j.status === "completed" && j.audit ? "" :
    j.runtime?.audit_phase === "final" ? "[[js:ui.verifying_icloud_uploads]]" :
    j.status === "running" && JSON.parse(j.config_json || "{}").check_remote ? "[[js:ui.audit_later]]" : "[[js:ui.audit_no_data]]";
  for (const format of ["csv","json"]) {
    jd("jd-" + format).href = `${base}/report?format=${format}&token=${encodeURIComponent(TOKEN)}`;
  }
}

jd("jd-info").addEventListener("click", () => {
  if (jd("jd-files").open && state.subtab === "report") jd("jd-files").open = false;
  else jdOpenTab("report");
});
jd("jd-outcome").addEventListener("click", () => {
  if (jdSelected()?.failed_items) jdOpenTab("quarantine", "issues");
  else jdOpenTab("report");
});
jd("jd-back-report").addEventListener("click", () => jdOpenTab("report"));
jd("jd-ledger-rows").addEventListener("click", event => {
  const filter = event.target.closest("[data-filter]")?.dataset.filter;
  if (!filter) return;
  if (filter === "expand") {
    reportExpanded = !reportExpanded;
    renderJobItems();
  } else if (filter === "issues") jdOpenTab("quarantine", filter);
  else if (filter === "pending") jdOpenTab("queue", filter);
  else jdOpenTab(scanReasons.includes(filter) ? "exclusions" : "skips", filter);
});
