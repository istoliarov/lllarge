// A plan owns its temporary edits. Closing the dialog discards unconfirmed changes.
state.smartReview = (()=>{
  const el = name => ui("ss-" + name);
  const dialog = el("dialog"), list = el("rows"), filter = el("filter"), search = el("search");
  const picker = state.smartSwitch;
  const statuses = {
    pending:"[[js:ui.ss_pending]]", matched:"[[js:ui.ss_matched]]", different:"[[js:ui.ss_different]]",
    unknown:"[[js:ui.ss_not_verified]]", confirmed:"[[js:ui.ss_confirmed]]", skipped:"[[js:ui.skipped]]",
    uncertain:"[[js:ui.ss_not_verified]]", failed:"[[js:ui.error]]",
  };
  const liveStatus = {
    joined:"[[js:ui.ss_joined]]", separate:"[[js:ui.ss_separate_files]]",
    unverified:"[[js:ui.ss_unverified_pair]]",
  };
  const dates = {
    taken:"Samsung Taken", exif:"EXIF", quicktime:"QuickTime", filename:"[[js:ui.ss_filename]]",
    modified:"Samsung DateModified", mtime:"[[js:ui.ss_mtime]]", unknown:"[[js:ui.ss_undated]]",
    linked:"[[js:ui.ss_linked_date]]", manual:"[[js:ui.ss_manual_date]]",
  };
  let current, loadRequest, delay;
  const previews = {row:{}, version:{}};
  let rows = [], linking, dirty, pageOffset = 0, jobMotion = 0;
  const base = id => "/api/jobs/" + encodeURIComponent(id) + "/smart-switch";
  const dateTime = value => {
    const d = new Date(value);
    if (!value || !Number.isFinite(d.getTime())) return "";
    return d.toLocaleString("[[js:locale]]", {timeZone:"UTC"}) + " UTC";
  };
  const isVideo = entry => /\.(mp4|mov|m4v|webm|avi|3gp|mkv)$/i.test(entry.path);
  const isAttachment = row => ["motion_clip", "motion_movie"].includes(row.item_kind);
  function summary(job) {
    if (!job?.config_json) return job?.smart_switch;
    try { return JSON.parse(job.config_json).smart_switch; }
    catch { return null; }
  }
  function needsReview(job) {
    const smart = summary(job);
    if (!smart) return false;
    const r = smart.results;
    return !r || r.different_dates || r.unknown_dates || r.incomplete_actions ||
      r.live_separate || r.live_unverified ||
      smart.actions > r.confirmed_actions;
  }
  function liveCounts(r) {
    const lines = [];
    if (r?.live_joined) lines.push("[[js:ui.ss_joined_count]] " + r.live_joined);
    if (r?.live_separate) lines.push("[[js:ui.ss_separate_count]] " + r.live_separate);
    if (r?.live_unverified) lines.push("[[js:ui.ss_unverified_count]] " + r.live_unverified);
    return lines;
  }
  function results(s) {
    const lines = [`[[js:ui.ss_photos]] ${s.photos}`, `[[js:ui.ss_videos]] ${s.videos}`];
    if (s.origins) lines.push(`[[js:ui.ss_versions]] ${s.origins}`);
    if (s.motion_photos) lines.push("Motion Photo " + s.motion_photos);
    if (s.clips) lines.push(`[[js:ui.ss_clips]] ${s.clips}`);
    lines.push(...picker.pairSummary(s));
    const r = s.results;
    if (r) {
      lines.push(...liveCounts(r));
      lines.push(`[[js:ui.ss_dates_ok]] ${r.confirmed_dates}`);
      if (r.different_dates) lines.push(`[[js:ui.ss_dates_different]] ${r.different_dates}`);
      if (r.unknown_dates) lines.push(`[[js:ui.ss_dates_unknown]] ${r.unknown_dates}`);
      if (s.actions) lines.push(`[[js:ui.ss_actions_done]] ${r.confirmed_actions}/${s.actions}`);
      if (r.incomplete_actions) lines.push(`[[js:ui.ss_incomplete]] ${r.incomplete_actions}`);
    }
    return lines.join(" · ");
  }
  function renderJob(job) {
    const s = summary(job);
    el("job").hidden = !s;
    jobMotion = s?.motion_photos || 0;
    el("export-job").hidden = !jobMotion;
    if (!s) return;
    el("job-meta").textContent = results(s);
    el("check-job").hidden = job.status !== "completed";
    el("retry-actions").hidden = job.status !== "completed" || !s.results?.incomplete_actions;
  }
  function clearPreview(slot = previews.row) {
    slot.request?.abort();
    if (slot.url) URL.revokeObjectURL(slot.url);
    slot.image?.remove();
    slot.image = slot.url = slot.request = null;
  }
  function canPreview(row) {
    return current.jobId && row?.id != null && !isAttachment(row) &&
      (row.source_size ?? row.size_bytes) <= 12 * 1024 * 1024 && /\.(png|jpe?g)$/i.test(row.path);
  }
  function release() {
    loadRequest?.abort();
    clearTimeout(delay);
    clearPreview();
    rows = [];
    list.replaceChildren();
    el("pages").replaceChildren();
  }
  function reset() {
    release();
    clearPreview(previews.version);
    if (dialog.open) dialog.close();
    current = linking = null;
    dirty = false;
    search.value = "";
    el("link-target").textContent = el("feedback").textContent = "";
  }
  function close() {
    if (!dirty || window.confirm("[[js:ui.ss_discard]]")) reset();
  }
  function change() {
    dirty = true;
    el("update").hidden = false;
    el("feedback").textContent = "[[js:ui.ss_apply_hint]]";
  }
  function editable(row) {
    if (!current.edits || isAttachment(row)) return "";
    const edits = current.edits;
    if (linking) return linking.backup_id === row.backup_id && !row.origin &&
      !edits.excluded_files.includes(row.path) && isVideo(linking) === isVideo(row)
      ? '<button class="m3-btn sm tonal" data-ss="choose">[[markup:ui.ss_link_here]]</button>' : "";
    const alt = (row.alternate_dates || []).map((date, i) =>
      `<button class="m3-btn sm" data-ss="alternative" data-choice="${i}">${escapeHtml(dateTime(date))}</button>`).join("");
    const actions = row.origin
      ? `<button class="m3-btn sm" data-ss="link">[[markup:ui.ss_link]]</button>
         <button class="m3-btn sm" data-ss="detach">[[markup:ui.ss_separate]]</button>` : "";
    const dateEdit = edits.date_overrides[row.path];
    return `<div class="row">
      <label class="ss-check"><input type="checkbox" data-ss="exclude" ${edits.excluded_files.includes(row.path) ? "checked" : ""}>
        [[markup:ui.ss_exclude]]</label>
      ${actions}
      <button class="m3-btn sm" data-ss="edit">[[markup:ui.ss_edit_date]]</button>
      ${dateEdit ? '<button class="m3-btn sm" data-ss="undo-date">[[markup:ui.ss_restore_date]]</button>' : ""}
      </div>
      <div class="ss-edit" hidden>${alt ? `<div class="row"><span>[[markup:ui.ss_alternatives]]</span>${alt}</div>` : ""}
        <div class="ss-fields">
          <label>[[markup:ui.date_taken]]<input type="datetime-local" step=".001" required></label>
          <label>[[markup:ui.ss_utc]]<select required><option value="">[[markup:ui.ss_offset_unknown]]</option></select></label>
        </div>
        <button class="m3-btn sm tonal" data-ss="save-date">[[markup:ui.ss_set_date]]</button>
      </div>`;
  }
  function markup(row, index) {
    const path = row.path || row.filename || "";
    const target = (row.item_kind === "motion_still" || isAttachment(row)) && row.filename;
    const override = current.edits?.date_overrides[path];
    const date = dateTime(override || row.captured_at) || row.date_local || "";
    const linked = current.edits?.version_links[path] ?? row.linked_path;
    const tags = [
      row.origin && "[[js:ui.ss_versions]]", row.favorite && !isAttachment(row) && "♥ [[js:ui.ss_liked]]",
      row.motion && !isAttachment(row) && "Motion Photo",
      row.item_kind === "motion_still" && "[[js:ui.ss_pair_still]]",
      row.item_kind === "motion_movie" && "[[js:ui.ss_pair_movie]]",
      row.item_kind === "motion_clip" && "[[js:ui.ss_clips]]",
      row.size_bytes != null && fmtBytes(row.size_bytes), row.status && jdStatuses[row.status]?.[1],
    ].filter(Boolean);
    const datesLabel = override ? dates.manual : dates[row.date_source];
    const info = [target ? path : row.folder, date, datesLabel].filter(Boolean);
    if (Object.hasOwn(liveStatus, row.live_status)) info.push(liveStatus[row.live_status]);
    if (!isAttachment(row) && (row.album_name || row.album_id)) {
      const album = row.album_id ? picker.albumTitle(row.album_id) : row.album_name;
      const label = row.album_id ? "[[js:ui.ss_album]]" : "[[js:ui.ss_new_album]]";
      info.push(label + " — " + album);
    }
    if (current.edits && !isAttachment(row) && row.album_status === "skipped") info.push("[[js:ui.ss_album_skipped]]");
    if (!current.edits) {
      for (const [key,title] of [["date_status","[[js:ui.date_taken]]"], ["album_status","[[js:ui.ss_album]]"],
                                 ["favorite_status","[[js:ui.ss_liked]]"]]) {
        if (isAttachment(row) && key !== "date_status") continue;
        if (Object.hasOwn(statuses, row[key])) info.push(title + " — " + statuses[row[key]]);
      }
    }
    const issue = picker.explain(row.warnings);
    return `<article class="ss-file" data-row="${index}">
      <div class="between"><strong>${escapeHtml(target || path)}</strong>
        ${current.jobId && row.id != null && row.motion && !isAttachment(row) && !linking
          ? '<button class="m3-btn sm tonal" data-ss="live">[[markup:ui.ss_live]]</button>' : ""}
        ${canPreview(row)
          ? '<button class="m3-btn sm" data-ss="preview">[[markup:ui.ss_preview]]</button>' : ""}
      </div>
      ${tags.length ? `<span>${escapeHtml(tags.join(" · "))}</span>` : ""}
      <span class="muted">${escapeHtml(info.join(" · "))}</span>
      ${linked ? `<span>[[markup:ui.ss_linked]] · ${escapeHtml(linked)}</span>` : ""}
      ${issue ? `<span class="ss-issue">${escapeHtml(issue)}</span>` : ""}
      ${editable(row)}
      ${!current.edits && row.remote_id ? `<div class="row"><button class="m3-btn sm tonal" data-ss="show">[[markup:ui.ss_show]]</button>
        ${row.linked_remote_id ? '<button class="m3-btn sm" data-ss="show-linked">[[markup:ui.ss_show_linked]]</button>' : ""}</div>` : ""}
    </article>`;
  }
  async function load(offset = 0) {
    if (!current) return;
    release();
    pageOffset = offset;
    loadRequest = new AbortController();
    const {signal} = loadRequest;
    const limit = 40;
    const query = new URLSearchParams({filter:filter.value, search:search.value.trim(), offset, limit});
    const reason = filter.value;
    const excluded = current.jobId && scanReasons.includes(reason);
    let url = current.jobId ? base(current.jobId) : "/api/smart-switch/collections";
    if (excluded) {
      url = "/api/jobs/" + encodeURIComponent(current.jobId) + "/exclusions";
      query.delete("filter");
      query.set("reason", reason);
    }
    el("feedback").textContent = "[[js:ui.loading_list]]";
    try {
      const response = await api(url + "?" + query, {signal, cache:"no-store"});
      if (signal.aborted) return;
      rows = response.items;
      list.innerHTML = excluded ? rows.map(row =>
        `<article class="ss-file"><strong>${escapeHtml(row.path)}</strong>
          <span class="muted">${escapeHtml(reportLabels[reason])} · ${row.size_bytes == null ? "—" : fmtBytes(row.size_bytes)}</span>
        </article>`).join("") : rows.map(markup).join("");
      list.scrollTop = 0;
      el("feedback").textContent = !response.total ? "[[js:ui.no_results]]" :
        dirty ? "[[js:ui.ss_apply_hint]]" : jdFiles(response.total, false, true);
      renderPages("ss-pages", {limit,offset,total:response.total}, load);
      el("forget").hidden = !!current.jobId || !response.total;
    } catch (error) {
      if (!signal.aborted) el("feedback").textContent = error.message;
    }
  }
  function open(jobId = null, selected = "all", edits = null) {
    reset();
    current = {jobId, edits};
    el("dialog-title").textContent = jobId ? "Samsung Smart Switch" : "[[js:ui.ss_collections]]";
    el("dialog-hint").textContent = jobId ? edits ? "[[js:ui.ss_review_hint]]" : "" : "[[js:ui.ss_local]]";
    el("update").hidden = el("link-box").hidden = el("forget").hidden = true;
    if (!filter.querySelector("[data-exclusion]")) {
      for (const reason of scanReasons) {
        const option = new Option(reportLabels[reason], reason);
        option.dataset.exclusion = "1";
        filter.add(option);
      }
    }
    for (const option of filter.options) {
      option.disabled = option.hidden = !jobId && !["all","favorites","origins","issues"].includes(option.value);
    }
    filter.value = selected;
    dialog.showModal();
    return load();
  }
  async function preview(row, card, slot = previews.row) {
    const hide = slot.image && card.contains(slot.image);
    clearPreview(slot);
    if (hide) return;
    slot.request = new AbortController();
    const {signal} = slot.request;
    try {
      const query = new URLSearchParams({file_id:row.id});
      const response = await fetch(base(current.jobId) + "/preview?" + query, {
        signal, cache:"no-store", headers:{"X-LLLarge-Token": TOKEN},
      });
      if (!response.ok) throw new Error();
      const blob = await response.blob();
      if (signal.aborted || !card.isConnected) return;
      if (!/^image\/(png|jpeg)$/i.test(blob.type)) throw new Error();
      slot.url = URL.createObjectURL(blob);
      const photo = slot.image = new Image();
      photo.alt = row.path;
      photo.src = slot.url;
      card.append(photo);
      await photo.decode();
      if (!signal.aborted) photo.scrollIntoView({block:"nearest"});
    } catch {
      if (!signal.aborted) {
        clearPreview(slot);
        el("feedback").textContent = "[[js:ui.gallery_unavailable]]";
      }
    }
  }
  function linkTo(row = null) {
    linking = row;
    clearPreview(previews.version);
    el("link-preview").hidden = !canPreview(row);
    el("link-box").hidden = !row;
    el("link-target").textContent = row ? "[[js:ui.ss_choose_main]] " + row.path : "";
    search.value = "";
    filter.value = row ? "all" : "origins";
    search.focus();
    return load();
  }
  function editDate(card, row) {
    const editor = card.querySelector(".ss-edit");
    editor.hidden = !editor.hidden;
    if (editor.hidden) return;
    const input = editor.querySelector("input"), zone = editor.querySelector("select");
    const manual = current.edits.date_overrides[row.path];
    const value = manual || row.captured_at;
    if (value) {
      input.value = new Date(value).toISOString().slice(0, -1);
    } else if (row.date_local) input.value = row.date_local;
    if (zone.options.length === 1) picker.offsets(zone, value ? "0" : el("offset").value);
    input.focus();
  }
  function click(event) {
    const target = event.target.closest("[data-ss]");
    if (!target || !current) return;
    const card = target.closest("[data-row]");
    const index = Number(card.dataset.row), row = rows[index];
    if (!row) return;
    const edits = current.edits;
    switch (target.dataset.ss) {
      case "live":
        if (isAttachment(row) || !row.motion || row.id == null) return;
        if (dirty) {
          el("feedback").textContent = "[[js:ui.ss_live_recheck]]";
          return;
        }
        return state.smartLive.plan(current.jobId, 1, row);
      case "preview": return preview(row, card);
      case "show":
      case "show-linked": {
        const id = target.dataset.ss === "show" ? row.remote_id : row.linked_remote_id;
        reset();
        return gallery.showAsset(id);
      }
      case "exclude":
        edits.excluded_files = edits.excluded_files.filter(p => p !== row.path);
        if (target.checked) {
          edits.excluded_files.push(row.path);
          for (const [version, main] of Object.entries(edits.version_links)) {
            if (main === row.path) edits.version_links[version] = "";
          }
        }
        return change();
      case "edit": return editDate(card, row);
      case "save-date": {
        const editor = card.querySelector(".ss-edit");
        const input = editor.querySelector("input"), zone = editor.querySelector("select");
        if (!input.reportValidity() || !zone.reportValidity()) return;
        const wallTime = input.value.length === 16 ? input.value + ":00" : input.value;
        edits.date_overrides[row.path] = wallTime + picker.offsetString(Number(zone.value));
        break;
      }
      case "alternative": edits.date_overrides[row.path] = row.alternate_dates[Number(target.dataset.choice)]; break;
      case "undo-date": delete edits.date_overrides[row.path]; break;
      case "link": return linkTo(row);
      case "choose":
        edits.version_links[linking.path] = row.path;
        change();
        return linkTo();
      case "detach": edits.version_links[row.path] = ""; break;
      default: return;
    }
    change();
    clearPreview();
    card.outerHTML = markup(row, index);
    list.children[index]?.querySelector("button")?.focus({preventScroll:true});
  }
  list.addEventListener("click", click);
  el("link-preview").addEventListener("click", () =>
    preview(linking, el("link-box"), previews.version));
  el("cancel-link").addEventListener("click", () => linkTo());
  el("close").addEventListener("click", close);
  dialog.addEventListener("cancel", event => { event.preventDefault(); close(); });
  el("update").addEventListener("click", () => {
    const edits = current.edits;
    reset();
    return picker.changeFiles(edits);
  });
  filter.addEventListener("change", () => load());
  search.addEventListener("input", () => {
    clearTimeout(delay);
    delay = setTimeout(() => load(), 180);
  });
  el("job-details").addEventListener("click", () => open(state.selectedJobId));
  el("export-job").addEventListener("click", () => state.smartLive.plan(state.selectedJobId, jobMotion));
  el("collections").addEventListener("click", () => open());
  async function recheck(event) {
    const button = event.currentTarget, jobId = state.selectedJobId;
    if (button.disabled || !jobId) return;
    setBusy(button, true);
    try {
      const retry = button === el("retry-actions") ? "?retry_actions=true" : "";
      const {summary:s} = await api(base(jobId) + "/recheck" + retry, {method:"POST"});
      if (state.selectedJobId === jobId) el("job-meta").textContent = results(s);
      await refreshJobs();
    } catch (error) { toast(error.message); }
    finally { setBusy(button, false); }
  }
  el("check-job").addEventListener("click", recheck);
  el("retry-actions").addEventListener("click", recheck);
  el("forget").addEventListener("click", async event => {
    if (!current || current.jobId || !window.confirm("[[js:ui.ss_forget_prompt]]")) return;
    const button = event.currentTarget;
    const request = current;
    setBusy(button, true);
    try {
      await api("/api/smart-switch/collections", {method:"DELETE"});
      if (current === request) await load();
    } catch (error) { if (current === request) el("feedback").textContent = error.message; }
    finally { setBusy(button, false); }
  });
  return {
    open, reset, renderJob, needsReview,
    liveResults(job) { return liveCounts(summary(job)?.results); },
    invalidate() { if (current?.edits) reset(); },
  };
})();
