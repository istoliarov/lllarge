// Local recognition precedes hashing. A new selection invalidates every pending result.
state.smartSwitch = (()=>{
  const col = id => ui("ss-" + id);
  const warnings = {
    photo_manifest: "[[js:ui.ss_photo_manifest]]", video_manifest: "[[js:ui.ss_video_manifest]]",
    missing_files: "[[js:ui.ss_missing]]", invalid_records: "[[js:ui.ss_records]]",
    unsafe_path: "[[js:ui.ss_unsafe]]", protected: "[[js:ui.ss_protected]]",
    unknown_structure: "[[js:ui.ss_unknown]]", unreadable: "[[js:ui.ss_unreadable]]",
    motion_invalid: "[[js:ui.ss_invalid_motion]]", motion_conflict: "[[js:ui.ss_invalid_motion]]",
    live_unsupported: "[[js:ui.ss_pair_unsupported]]", live_inferred: "[[js:ui.ss_pair_inferred]]",
    motion_unknown: "[[js:ui.ss_unknown_motion]]", date_conflict: "[[js:ui.ss_date_conflict]]",
    date_local: "[[js:ui.ss_date_local]]", date_approximate: "[[js:ui.ss_date_approx]]",
    taken_invalid: "[[js:ui.ss_taken_invalid]]", origin_unlinked: "[[js:ui.ss_unlinked]]",
    origin_ambiguous: "[[js:ui.ss_ambiguous_version]]", unlisted: "[[js:ui.ss_unlisted]]",
    favorite_conflict: "[[js:ui.ss_favorite_conflict]]", ambiguous_remote: "[[js:ui.ss_multi_remote]]",
  };
  function explain(codes = []) {
    return [...new Set(codes.map(code =>
      Object.hasOwn(warnings, code) ? warnings[code] : String(code)))].join(" · ");
  }
  const check = ui("btn-run-dryrun");
  const chosen = new Set(), folders = new Set(), names = new Map(), albums = new Map();
  const skippedAlbums = new Set();
  let key = "", pending, controller, data, albumChoices, loadingAlbums = false, error = false;
  let edits, activePlan, currentOffset = 0;
  const fmtDate = str => {
    if (!str) return "";
    const t = new Date(str);
    return Number.isFinite(t.getTime())
      ? t.toLocaleDateString("[[js:locale]]", {timeZone:"UTC"}) : "";
  };
  function offsetString(minutes) {
    const two = n => String(n).padStart(2, "0");
    return (minutes < 0 ? "-" : "+") + two(Math.floor(Math.abs(minutes) / 60)) + ":" +
      two(Math.abs(minutes) % 60);
  }
  function offsets(select, initial) {
    for (let m = -720; m <= 840; m += 15) select.add(new Option("UTC" + offsetString(m), String(m)));
    select.value = initial;
  }
  offsets(col("offset"), "");

  function resetPlan() {
    activePlan = null;
    col("summary").hidden = true;
    col("counts").replaceChildren();
    col("warnings").textContent = "";
    col("actions").textContent = "";
    state.smartReview?.invalidate();
  }
  function resetEdits() {
    edits = {excluded_files: [], date_overrides: {}, version_links: {}};
    col("overrides").hidden = true;
  }
  const remote = ui("up-check-remote");
  const needsCloud = () => (col("albums").checked || col("favorites").checked) && !remote.checked;
  function selectionError() {
    if (!data) return "";
    if (!chosen.size && !col("ordinary").checked) return "[[js:ui.ss_choose_backup]]";
    if (chosen.size && col("scope").value === "custom" && !allFolders().some(f => folders.has(f)))
      return "[[js:ui.ss_choose_folder]]";
    if (col("from").validity?.badInput || col("to").validity?.badInput) return "[[js:ui.invalid_input]]";
    if (col("from").value && col("to").value && col("from").value > col("to").value)
      return "[[js:ui.ss_date_order]]";
    return "";
  }
  function valid() {
    const notice = selectionError();
    if (notice || !col("albums").checked) return notice;
    if (loadingAlbums) return "[[js:ui.loading_list]]";
    for (const [folder, name] of names) {
      if (!name && !skippedAlbums.has(folder) && albumKeys().has(folder))
        return "[[js:ui.ss_album_required]] " + (folder === "__origins__" ? "[[js:ui.ss_versions]]" : folder);
    }
    return "";
  }
  function includedFolders() {
    return allFolders().filter(f => col("scope").value === "custom" ? folders.has(f)
      : col("scope").value !== "camera" || /^dcim[\\/]camera([\\/]|$)/i.test(f));
  }
  function albumKeys(included = includedFolders()) {
    const keys = new Set(included);
    if (col("origins").checked) keys.add("__origins__");
    return keys;
  }
  function options(local = false) {
    if (!data) return null;
    const included = includedFolders();
    const keys = albumKeys(included);
    const mapping = map => !local && col("albums").checked
      ? Object.fromEntries([...map].filter(([k]) => keys.has(k))) : {};
    return {
      backup_ids: [...chosen],
      camera_only: col("scope").value === "camera",
      folders: col("scope").value === "custom" ? included : null,
      media_type: col("media").value,
      favorites_only: col("liked").checked,
      include_origins: col("origins").checked,
      include_ordinary: !local && col("ordinary").checked,
      allow_unlisted: col("unlisted").checked,
      from_date: col("from").value || null, to_date: col("to").value || null,
      include_undated: col("undated").checked,
      utc_offset_minutes: col("offset").value === "" ? null : Number(col("offset").value),
      motion: local ? "original" : col("motion").value,
      albums: !local && col("albums").checked, favorites: !local && col("favorites").checked,
      apply_existing: !local && col("existing").checked,
      album_names: mapping(names), album_ids: mapping(albums),
      ...edits,
    };
  }
  function allFolders() {
    return [...new Set(data.backups.filter(b => chosen.has(b.id)).flatMap(b => b.folders || []))];
  }

  function showBackups(offset = 0) {
    const limit = 6;
    const list = col("backups");
    list.innerHTML = data.backups.slice(offset, offset + limit).map(b => {
      const counts = [`[[js:ui.ss_photos]] ${b.photos}`, `[[js:ui.ss_videos]] ${b.videos}`,
        fmtBytes(b.bytes), b.favorites ? `♥ ${b.favorites}` : "",
        b.has_origins ? "[[js:ui.ss_versions]]" : ""];
      const dates = [...new Set([fmtDate(b.first_date), fmtDate(b.last_date)].filter(Boolean))];
      return `<label class="ss-check"><input type="checkbox" data-backup="${escapeHtml(b.id)}" ${chosen.has(b.id) ? "checked" : ""}>
        <span><strong>${escapeHtml(b.label)}</strong><small class="muted">${escapeHtml(b.path || "")}</small>
        <small class="muted">${escapeHtml([dates.join(" – "), ...counts].filter(Boolean).join(" · "))}</small>
        <small class="ss-issue">${escapeHtml(explain(b.warnings))}</small></span></label>`;
    }).join("");
    list.scrollTop = 0;
    renderPages("ss-backup-pages", {offset, limit, total:data.backups.length}, showBackups);
  }

  function showFolders(offset = 0) {
    currentOffset = offset;
    const custom = col("scope").value === "custom", mapping = col("albums").checked;
    col("folders-panel").hidden = !custom && !mapping;
    if (col("folders-panel").hidden) return;
    col("mapping-hint").hidden = !mapping;
    col("all").hidden = col("none").hidden = !custom;
    const query = col("folder-search").value.trim().toLocaleLowerCase();
    const all = allFolders().filter(f => col("scope").value !== "camera" || /^dcim[\\/]camera([\\/]|$)/i.test(f));
    if (mapping && col("origins").checked) all.push("__origins__");
    const display = folder => folder === "__origins__" ? "[[js:ui.ss_versions]]" : folder;
    const results = all.filter(f => display(f).toLocaleLowerCase().includes(query));
    const limit = 12;
    const list = col("folders");
    list.innerHTML = results.slice(offset, offset + limit).map(folder => {
      const value = escapeHtml(folder);
      const label = escapeHtml(display(folder));
      const selectable = custom && folder !== "__origins__";
      const selected = !selectable || folders.has(folder);
      const origin = folder === "__origins__";
      const name = names.get(folder) ?? (origin ? "[[js:msg.smart_versions]]" : display(folder));
      const id = albums.get(folder);
      const title = selectable ? `<label class="ss-check"><input type="checkbox" data-folder="${value}"
          ${selected ? "checked" : ""}>${label}</label>` : `<span>${label}</span>`;
      const choose = id ? "existing" : skippedAlbums.has(folder) ? "skip" : "create";
      const controls = !mapping || !selected ? "" : `
        <select aria-label="[[markup:ui.ss_album]] · ${label}" data-target="${value}">
          <option value="create" ${choose === "create" ? "selected" : ""}>[[markup:ui.ss_new_album]]</option>
          <option value="skip" ${choose === "skip" ? "selected" : ""}>[[markup:ui.ss_skip_album]]</option>
          ${(albumChoices || []).map(([key, title]) => `<option value="id:${escapeHtml(key)}" ${id === key ? "selected" : ""}>${escapeHtml(title)}</option>`).join("")}
        </select>
        ${choose === "create" ? `<input type="text" value="${escapeHtml(name)}" maxlength="255" required
          aria-label="[[markup:ui.ss_album_name]] · ${label}" data-name="${value}">` : ""}`;
      return `<div class="ss-folder">${title}${controls}</div>`;
    }).join("") || "[[markup:ui.no_results]]";
    list.scrollTop = 0;
    renderPages("ss-folder-pages", {offset, limit, total:results.length}, showFolders);
  }
  function inform() {
    const notice = valid();
    col("notice").hidden = !notice;
    col("notice").textContent = notice;
    col("cloud-check").hidden = !needsCloud();
    col("enable-cloud").disabled = remote.disabled;
    const videoOnly = col("media").value === "video";
    col("export").disabled = !chosen.size || videoOnly || !!selectionError();
    col("live-hint").textContent = videoOnly ? "[[js:ui.ss_live_photos_only]]" : "[[js:ui.ss_live_hint]]";
    updateCheckButton();
  }
  function change() {
    const showOrigins = data.backups.some(b => chosen.has(b.id) && b.has_origins);
    col("origins-box").hidden = !showOrigins;
    if (!showOrigins) col("origins").checked = false;
    col("camera-hint").hidden = col("scope").value !== "camera";
    col("pair-hint").hidden = col("motion").value !== "pair";
    const editCloud = col("albums").checked || col("favorites").checked;
    col("existing").disabled = !editCloud;
    if (!editCloud) col("existing").checked = false;
    inform();
  }
  async function albumsForAccount() {
    if (albumChoices || loadingAlbums || !col("albums").checked || needsCloud()) return;
    const {signal} = controller;
    loadingAlbums = true;
    inform();
    try {
      const result = await api("/api/upload/albums", {signal, cache:"no-store"});
      if (signal.aborted) return;
      const entries = Object.entries(result.albums);
      const seen = new Set(), sameName = new Set();
      for (const [, title] of entries) {
        if (seen.has(title)) sameName.add(title);
        seen.add(title);
      }
      albumChoices = entries.map(([id, title]) => [id, sameName.has(title) ? `${title} · ${id}` : title]);
      showFolders(currentOffset);
    } catch (err) {
      if (!signal.aborted) {
        col("albums").checked = false;
        change();
        showFolders();
        copyError(err);
      }
    } finally {
      if (!signal.aborted) {
        loadingAlbums = false;
        inform();
      }
    }
  }
  col("picker").addEventListener("change", event => {
    const field = event.target, d = field.dataset;
    if (d.name !== undefined || field === col("folder-search")) return;
    if (d.backup !== undefined) {
      if (field.checked) chosen.add(d.backup); else chosen.delete(d.backup);
    }
    if (d.folder !== undefined) {
      if (field.checked) folders.add(d.folder); else folders.delete(d.folder);
    }
    if (d.target !== undefined) {
      albums.delete(d.target);
      names.delete(d.target);
      skippedAlbums.delete(d.target);
      if (field.value === "skip") {
        skippedAlbums.add(d.target);
        names.set(d.target, "");
      }
      if (field.value.startsWith("id:")) albums.set(d.target, field.value.slice(3));
    }
    resetPlan();
    change();
    if (d.folder !== undefined || d.target !== undefined) {
      const top = col("folders").scrollTop;
      showFolders(currentOffset);
      col("folders").scrollTop = top;
      const key = d.folder !== undefined ? "folder" : "target";
      [...col("folders").querySelectorAll("[data-" + key + "]")].find(el => el.dataset[key] === d[key])?.focus({preventScroll:true});
    } else if (d.backup !== undefined || ["ss-scope", "ss-albums", "ss-origins"].includes(field.id)) showFolders();
    if (field.id === "ss-albums") albumsForAccount();
  });
  col("picker").addEventListener("input", event => {
    const field = event.target;
    if (field.dataset.name !== undefined) {
      names.set(field.dataset.name, field.value.trim());
      resetPlan();
      inform();
    }
  });
  col("folder-search").addEventListener("input", () => showFolders());
  col("all").addEventListener("click", () => {
    for (const folder of allFolders()) folders.add(folder);
    showFolders();
    inform();
  });
  col("none").addEventListener("click", () => {
    folders.clear();
    showFolders();
    inform();
  });
  col("reset-changes").addEventListener("click", resetEdits);
  col("enable-cloud").addEventListener("click", () => {
    if (needsCloud() && !remote.disabled) {
      col("enable-cloud").disabled = true;
      remote.click();
    }
  });
  col("export").addEventListener("click", () => {
    if (!data || col("export").disabled || copyBusy) return;
    state.smartLive.sources([...pickedPaths], options(true));
  });
  col("export-plan").addEventListener("click", () => {
    if (activePlan) state.smartLive.plan(activePlan.id, activePlan.motion);
  });

  function display(response) {
    data = response;
    setAutoStart(false);
    ui("up-auto-start").disabled = true;
    ui("up-start-hint").textContent = "[[js:ui.ss_manual]]";
    for (const backup of data.backups) chosen.add(backup.id);
    for (const folder of allFolders()) folders.add(folder);
    const caps = data.capabilities || {};
    col("ordinary-box").hidden = !data.ordinary_count;
    col("albums").disabled = !caps.albums;
    col("favorites").disabled = !caps.favorites;
    col("clip").disabled = !caps.clips;
    col("pair").disabled = col("pair").hidden = !caps.live_pair;
    const missing = [];
    if (!caps.albums) missing.push("[[js:ui.ss_albums]]");
    if (!caps.favorites) missing.push("[[js:ui.ss_liked]]");
    if (!caps.clips) missing.push("[[js:ui.ss_clip]]");
    col("platform").textContent = ["[[js:ui.ss_local]]",
      missing.length ? "[[js:ui.ss_unavailable]] " + missing.join(", ") + "." : "",
      caps.dates ? "" : "[[js:ui.ss_local_date]]"].filter(Boolean).join(" ");
    col("picker").hidden = false;
    showBackups();
    change();
  }
  function clear() {
    controller?.abort();
    controller = new AbortController();
    pending = data = albumChoices = null;
    error = loadingAlbums = false;
    for (const collection of [chosen, folders, names, albums, skippedAlbums]) collection.clear();
    resetEdits();
    for (const id of ["ordinary","liked","origins","albums","favorites","existing","unlisted"]) col(id).checked = false;
    col("undated").checked = true;
    col("scope").value = col("media").value = "all";
    col("motion").value = "original";
    for (const id of ["from","to","offset","folder-search"]) col(id).value = "";
    col("dates").open = col("advanced").open = false;
    for (const id of ["backups","folders","backup-pages","folder-pages"]) col(id).replaceChildren();
    col("picker").hidden = col("wait").hidden = col("folders-panel").hidden = true;
    if (ui("up-auto-start").disabled) {
      ui("up-auto-start").disabled = false;
      setAutoStart(false);
    }
  }
  function failed(message) {
    error = true;
    col("wait").hidden = col("retry").hidden = false;
    col("stop").hidden = true;
    col("progress").textContent = message;
    pending = null;
    updateCheckButton();
  }
  function discover(paths, force = false) {
    const next = JSON.stringify(paths);
    if (!force && key === next) return;
    key = next;
    clear();
    if (!paths.length) return;
    const {signal} = controller;
    col("wait").hidden = col("stop").hidden = false;
    col("retry").hidden = true;
    col("progress").textContent = "[[js:ui.ss_scanning]]";
    pending = api("/api/upload/sources", {method:"POST", body:{paths:[...paths]}, signal}).then(result => {
      if (signal.aborted) return;
      if (result.backups?.length) display(result);
      col("wait").hidden = true;
      pending = null;
      updateCheckButton();
    }).catch(err => { if (!signal.aborted) failed(err.message); });
    updateCheckButton();
  }
  col("stop").addEventListener("click", () => { controller?.abort(); failed("[[js:ui.ss_stopped]]"); });
  col("retry").addEventListener("click", () => discover(pickedPaths, true));

  async function afterManual() {
    const request = pending, revision = planRevision;
    if (!request) return;
    await request;
    if (revision !== planRevision || pending || error) return;
    if (data) col("title").focus();
    else if (!check.disabled) check.click();
  }
  function pairSummary(s) {
    const lines = [];
    if (s.live_pairs) lines.push("[[js:ui.ss_pair_count]] " + s.live_pairs);
    if (s.live_fallback) lines.push("[[js:ui.ss_pair_fallback]] " + s.live_fallback);
    if (s.live_inferred) lines.push("[[js:ui.ss_live_estimated]] " + s.live_inferred);
    return lines;
  }
  function review(summary, verified) {
    const s = summary.smart_switch;
    if (!s?.revision) return;
    if (!data && s.backups?.length) display(s);
    activePlan = {id:summary.job_id, revision:s.revision, verified, motion:s.motion_photos};
    col("summary").hidden = false;
    col("export-plan").hidden = !s.motion_photos;
    const counts = [
      ["photos", "[[js:ui.ss_photos]]", s.photos], ["videos", "[[js:ui.ss_videos]]", s.videos],
      ["origins", "[[js:ui.ss_versions]]", s.origins], ["favorites", "[[js:ui.ss_liked]]", s.favorites],
      ["motion", "Motion Photo", s.motion_photos], ["clips", "[[js:ui.ss_clips]]", s.clips],
      ["undated", "[[js:ui.ss_undated]]", s.undated],
      ["conflicts", "[[js:ui.ss_conflicts]]", s.conflicts],
    ];
    for (const [reason,count] of Object.entries(s.exclusions || {})) {
      if (scanReasons.includes(reason)) counts.push([reason, reportLabels[reason], count]);
    }
    col("counts").innerHTML = counts.filter(([, , count]) => count)
      .map(([key, label, count]) => `<button data-filter="${key}"><strong>${escapeHtml(count || 0)}</strong>${escapeHtml(label)}</button>`).join("");
    const lines = [...pairSummary(s), "[[js:ui.ss_check_dates]]"];
    if (s.clip_bytes) lines.push("[[js:ui.ss_clip_bytes]] " + fmtBytes(s.clip_bytes));
    if (s.actions) lines.push("[[js:ui.ss_actions]] " + s.actions);
    if (s.existing_actions) lines.push("[[js:ui.ss_existing_actions]] " + s.existing_actions);
    col("actions").textContent = lines.join(" · ");
    col("warnings").textContent = [s.live_pairs && "[[js:ui.live_photo_hint]]", explain(s.warnings)]
      .filter(Boolean).join(" · ");
    col("warnings").hidden = !col("warnings").textContent;
    ui("btn-start-from-dryrun").disabled = !summary.quota_sufficient ||
      !(summary.to_transfer_count || s.actions);
  }
  function open(filter) {
    if (activePlan) state.smartReview.open(activePlan.id, filter, structuredClone(edits));
  }
  col("counts").addEventListener("click", event => {
    const key = event.target.closest("button")?.dataset.filter;
    if (key) open(key);
  });
  col("open-review").addEventListener("click", () => open("all"));
  return {
    get blocked() { return error || !!pending || needsCloud() || !!valid(); },
    changeFiles(newEdits) {
      const plan = activePlan;
      if (!plan || plan.id !== state.lastDryRunJobId) return;
      edits = newEdits;
      const n = edits.excluded_files.length + Object.keys(edits.date_overrides).length + Object.keys(edits.version_links).length;
      col("changed").textContent = "[[js:ui.ss_changes]] " + n;
      col("overrides").hidden = !n;
      return copyAction(check, () => {
        if (state.lastDryRunJobId === plan.id) return analyzeUpload(false, plan.verified);
      });
    },
    confirm(id) {
      if (!activePlan) return "";
      if (id !== activePlan.id) throw new Error("[[js:ui.ss_stale]]");
      return "?smart_revision=" + encodeURIComponent(activePlan.revision);
    },
    settings() {
      if (data) {
        inform();
        albumsForAccount();
      }
    },
    albumTitle(id) { return albumChoices?.find(([key]) => key === id)?.[1] || id; },
    discover, options, afterManual, review, resetPlan, explain, pairSummary, offsets, offsetString,
  };
})();
