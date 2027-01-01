// A local export has its own destination and lifetime. It never starts an upload.
state.smartLive = (() => {
  const el = name => ui("ss-live-" + name);
  const dialog = el("dialog"), path = el("path"), pick = el("pick");
  const start = el("start"), close = el("close"), status = el("status"), issues = el("issues");
  const reasons = {
    unsupported:"[[js:ui.ss_live_unsupported]]", changed:"[[js:ui.ss_live_changed]]",
    disk:"[[js:ui.ss_live_disk]]", conflict:"[[js:ui.ss_live_conflict]]",
    invalid:"[[js:ui.ss_live_invalid]]", read:"[[js:ui.ss_unreadable]]",
  };
  let request, controller, picking;

  function ready() {
    path.disabled = pick.disabled = !!controller || !!picking || start.hidden;
    start.disabled = path.disabled || !path.value.trim();
  }
  function open(scope, url, body) {
    if (dialog.open) return;
    request = {url, body};
    el("scope").textContent = scope;
    path.value = status.textContent = "";
    issues.replaceChildren();
    close.textContent = "[[js:ui.cancel]]";
    start.hidden = false;
    ready();
    dialog.showModal();
  }
  function cancel() {
    if (controller) {
      controller.abort();
      controller = null;
      status.textContent = "[[js:ui.ss_live_cancelled]]";
      close.textContent = "[[js:ui.close]]";
      ready();
      return;
    }
    request = null;
    dialog.close();
  }
  close.addEventListener("click", cancel);
  dialog.addEventListener("cancel", event => { event.preventDefault(); cancel(); });
  path.addEventListener("input", ready);
  pick.addEventListener("click", async () => {
    if (pick.disabled || !request) return;
    const current = picking = request;
    ready();
    try {
      const {paths} = await api("/api/fs/pick", {method:"POST", body:{mode:"folder"}});
      if (current !== request || !paths.length) return;
      path.value = paths[0];
      status.textContent = "";
    } catch (error) {
      if (current === request) status.textContent = error.message;
    } finally {
      picking = null;
      ready();
      if (current === request && !start.disabled) start.focus();
    }
  });
  function results(result) {
    const summary = [
      "[[js:ui.ss_live_created]] " + result.created,
      "[[js:ui.ss_live_existing]] " + result.existing,
      "[[js:ui.skipped]] " + result.skipped,
      "[[js:ui.ss_live_failed]] " + result.failed,
    ];
    if (result.bytes) summary.push(fmtBytes(result.bytes));
    if (result.estimated) summary.push("[[js:ui.ss_live_estimated]] " + result.estimated);
    if (result.failed > result.issues.length) summary.push("[[js:ui.ss_live_listed]] " + result.issues.length);
    const found = result.created || result.existing || result.failed;
    status.textContent = (found ? "" : "[[js:ui.ss_live_empty]]\n") +
      summary.join(" · ") + (result.created || result.existing ? "\n" + result.target_dir : "");
    issues.innerHTML = result.issues.map(({filename,reason}) => {
      const message = Object.hasOwn(reasons, reason) ? reasons[reason] : "[[js:ui.error]]";
      return "<div>" + escapeHtml(filename) + " — " + escapeHtml(message) + "</div>";
    }).join("");
    issues.scrollTop = 0;
  }
  start.addEventListener("click", async () => {
    const target_dir = path.value.trim();
    if (!target_dir || !request || controller || pick.disabled || start.hidden) return;
    controller = new AbortController();
    const {signal} = controller;
    ready();
    close.textContent = "[[js:ui.cancel]]";
    close.focus();
    issues.replaceChildren();
    status.textContent = "[[js:ui.ss_live_running]]";
    try {
      const result = await api(request.url, {
        method:"POST", body:{...request.body, target_dir}, signal,
      });
      if (signal.aborted) return;
      results(result);
      start.hidden = !result.failed;
    } catch (error) {
      if (!signal.aborted) status.textContent = error.message;
    } finally {
      if (!signal.aborted) {
        controller = null;
        close.textContent = "[[js:ui.close]]";
        ready();
      }
    }
  });
  return {
    sources(paths, smart_switch) {
      open("[[js:ui.ss_live_selected]]", "/api/upload/live-photos", {paths, smart_switch});
    },
    plan(id, count, row = null) {
      if (!id || (!row && !count)) return;
      open(row ? row.path : "[[js:ui.ss_live_plan]] " + count,
        "/api/jobs/" + encodeURIComponent(id) + "/smart-switch/live-photos",
        row ? {file_id:row.id} : {});
    },
  };
})();
