// SSE real-time updates
function connectSSE() {
  let refreshTimer = null;
  const es = new EventSource(`/api/events?token=${encodeURIComponent(TOKEN)}`);
  es.addEventListener("restarting", () => es.close());
  es.addEventListener("open", refreshStorage);
  let connected = false;
  es.addEventListener("open", () => {
    if (connected) refreshJobs();
    connected = true;
  });
  es.addEventListener("catalog_idle", refreshStorage);
  es.addEventListener("remote_index_synced", event => {
    gallery.synced(JSON.parse(event.data).revision);
    if (!copyBusy && !state.selectedRemoteIds.size && !ui("new-download").hidden &&
        document.querySelector('[data-panel="new"].active')) refreshRemoteBrowser();
  });
  es.addEventListener("catalog_progress", ev => {
    const {count, verifying} = JSON.parse(ev.data);
    indexProgress({count, verifying});
    if (ui("dryrun-progress").hidden) return;
    ui("dr-step-label").textContent = verifying ? "[[js:ui.verifying_contents]]" : "[[js:ui.refreshing_icloud_catalog]]";
    ui("dr-step-detail").textContent = verifying ? `[[js:ui.file_number]] ${verifying}` : `[[js:ui.items]] ${count}`;
    ui("dr-step-fill").setAttribute("data-scanning", "");
    ui("dr-step-fill").style.width = "33%";
  });
  es.addEventListener("dry_run_progress", ev => {
    ui("dr-step-fill").removeAttribute("data-scanning");
    const d = JSON.parse(ev.data);
    const percent = Math.round(((d.step - 1) * 100 + d.percent) / 3);
    ui("dr-step-label").textContent = ["", "[[js:ui.finding_files]]", "[[js:ui.checking_for_copies]]", "[[js:ui.checking_storage]]"][d.step];
    ui("dr-step-fill").style.width = `${percent}%`;
    ui("dr-step-detail").textContent = `${percent}%`;
  });
  ["job_status", "job_closed", "item_completed", "item_failed", "network_offline", "network_online", "auth_expired"].forEach(name => {
    es.addEventListener(name, () => {
      if (refreshTimer !== null) return;
      refreshTimer = setTimeout(() => { refreshTimer = null; refreshJobs(); }, 300);
    });
  });
  es.addEventListener("job_runtime", ev => updateRuntime(JSON.parse(ev.data)));
  for (const event of ["auth_updated", "auth_expired"]) {
    es.addEventListener(event, () => {
      if (event === "auth_expired") gallery.expire();
      else gallery.reset();
      refreshAuth();
    });
  }
  es.addEventListener("update_status", ev => renderUpdateInfo(JSON.parse(ev.data)));
  es.addEventListener("update_progress", ev => {
    const d = JSON.parse(ev.data);
    const pct = d.total_bytes > 0 ? Math.min(100, Math.floor((d.bytes_done / d.total_bytes) * 100)) : 0;
    document.getElementById("upd-progress-bar").style.width = `${pct}%`;
    showUpdateProgress(pct === 100 ? "[[js:ui.preparing_update]]" : `[[js:ui.downloading_progress]] ${pct}%`);
  });
}

function startBootProgress() {
  const splash = document.getElementById("app-boot-splash");
  if (location.hash === "#native-splash" || location.hash === "#settings") {
    // No second splash after the native launcher or a language change.
    if (location.hash === "#settings") openPage("settings");
    splash.remove();
    history.replaceState(null, "", location.pathname + location.search);
    return () => {};
  }
  const bar = splash.querySelector(".m3-boot-bar");
  const track = bar.parentElement;
  const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const start = performance.now();
  let progress = 0, finish;
  function frame(now) {
    if (finish) {
      const t = reduced ? 1 : Math.min(1, Math.max(0, now - finish.start) / finish.duration);
      progress = finish.from + (1 - finish.from) * t * t * (3 - 2 * t);
    } else if (!reduced) {
      progress = 0.95 * (1 - Math.exp(-Math.max(0, now - start) / 2250));
    }
    bar.style.transform = `scaleX(${progress})`;
    track.setAttribute("aria-valuenow", Math.round(progress * 100));
    if (progress < 1) requestAnimationFrame(frame);
    else setTimeout(() => splash.classList.add("hidden"), reduced ? 0 : 120);
  }
  requestAnimationFrame(frame);
  return () => {
    finish ??= { start: performance.now(), from: progress, duration: 180 + 300 * (1 - progress) };
  };
}

(async function boot() {
  const finish = startBootProgress();
  const failsafe = setTimeout(finish, 1400);
  try {
    const s = await api("/api/settings");
    if (!prefRevision) displaySettings(s);
    rememberLogin.checked = s.remember_login !== false;
    updateRememberHint();
    showInstallOffer = s.show_install_offer !== false;
  } catch {}
  clearTimeout(failsafe);
  finish();
  api("/api/installation").then(info => {
    installation = info;
    renderInstallation();
  }).catch(() => {});
  api("/api/updates/status").then(renderUpdateInfo).catch(() => {});
  refreshAuth();
  refreshJobs();
  connectSSE();
  setInterval(() => {
    if (storageData && !storageData.refreshing && !manualRefresh) renderIndex(storageData);
  }, 10000);
})();
