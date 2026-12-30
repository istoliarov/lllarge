// Updates UI
function showUpdateProgress(message) {
  for (const id of ["btn-upd-install-top", "btn-upd-install-set", "btn-upd-check"]) {
    setBusy(ui(id), Boolean(message));
  }
  ui("upd-progress-wrap").style.display = message ? "block" : "none";
  ui("upd-progress-text").textContent = message;
  if (message) ui("upd-settings-sub").textContent = message;
}

let readyVersion = null;
function askUpdate() {
  const dialog = ui("confirm-update");
  if (dialog.open || !readyVersion) return;
  ui("update-heading").textContent = `[[js:ui.version]] ${readyVersion} [[js:ui.is_ready_to_install]]`;
  dialog.dataset.version = readyVersion;
  dialog.showModal();
}

function renderUpdateInfo(u) {
  ui("upd-settings").hidden = u.state === "disabled";
  if (u.state === "disabled") {
    ui("update-banner").style.display = "none";
    return;
  }
  const banner = document.getElementById("update-banner");
  const chip = document.getElementById("upd-status-chip");
  const sub = document.getElementById("upd-settings-sub");
  const btnSet = document.getElementById("btn-upd-install-set");

  if (u.update_available) {
    banner.style.display = "flex";
    document.getElementById("upd-banner-title").textContent =
      `[[js:ui.update_available_v]]${u.latest_version} [[js:ui.current_v]]${u.current_version})`;
    document.getElementById("upd-banner-sub").textContent =
      [u.asset_size ? fmtBytes(u.asset_size) : "", "[[js:ui.install_timing]]"].filter(Boolean).join(" · ");
    document.getElementById("upd-notes-box").textContent = u.release_notes || "[[js:ui.no_release_notes_available]]";
    chip.className = "m3-chip info";
    chip.textContent = `[[js:ui.available_v]]${u.latest_version}`;
    sub.textContent = `[[js:ui.current_version]]${u.current_version} [[js:ui.available_version]]${u.latest_version}`;
    btnSet.style.display = "inline-flex";
    if (u.state === "applying") showUpdateProgress("[[js:ui.restarting_app]]");
    if (u.state === "ready") {
      showUpdateProgress("");
      const first = u.is_frozen && readyVersion !== u.latest_version;
      if (u.is_frozen) readyVersion = u.latest_version;
      ui("update-on-exit").value = u.install_on_exit ? "cancel" : "on_exit";
      ui("update-on-exit").textContent = u.install_on_exit ? "[[js:ui.cancel_installation_on_exit]]" : "[[js:ui.install_on_exit]]";
      ui("update-help").textContent = u.install_on_exit
        ? "[[js:ui.scheduled_update]]"
        : "[[js:ui.update_needs_pause]]";
      sub.textContent = ui("upd-banner-sub").textContent = u.install_on_exit
        ? "[[js:ui.install_on_exit_hint]]" : "[[js:ui.update_downloaded_and_verified]]";
      if (first && !u.install_on_exit) askUpdate();
    }
    btnSet.textContent = ui("btn-upd-install-top").textContent =
      u.install_on_exit ? "[[js:ui.change_options]]" : readyVersion ? "[[js:ui.install_options]]" : "[[js:ui.download_update]]";
    if (u.state === "error") {
      readyVersion = null;
      btnSet.textContent = ui("btn-upd-install-top").textContent = "[[js:ui.refresh]]";
      showUpdateProgress("");
      sub.textContent = ui("upd-banner-sub").textContent = u.error || "[[js:ui.install_failed]]";
    }
  } else {
    banner.style.display = "none";
    btnSet.style.display = "none";
    if (u.error) {
      chip.className = "m3-chip warn";
      chip.textContent = "[[js:ui.update_check_failed]]";
      sub.textContent = u.error;
    } else {
      chip.className = "m3-chip neutral";
      chip.textContent = `[[js:ui.version]] ${u.current_version}`;
      sub.textContent = u.checked_at
        ? `[[js:ui.last_update_check]] ${u.checked_at.replace("T", " ").slice(0, 19)} UTC`
        : "[[js:ui.updates_unchecked]]";
    }
  }
}

async function triggerUpdateInstall() {
  if (ui("btn-upd-install-set").disabled) return;
  if (readyVersion) return askUpdate();
  ui("upd-progress-bar").style.width = "0%";
  showUpdateProgress("[[js:ui.downloading_progress]]");
  try {
    const res = await api("/api/updates/install", { method: "POST" });
    if (res.confirm) {
      renderUpdateInfo(res.info);
    } else {
      showUpdateProgress("");
      ui("upd-settings-sub").textContent = "[[js:ui.update_downloaded_and_verified]]";
      toast(`[[js:ui.downloaded_path]] ${res.downloaded_path}`);
    }
  } catch (e) {
    showUpdateProgress("");
    ui("upd-settings-sub").textContent = e.message;
    toast(e.message);
  }
}

ui("confirm-update").addEventListener("click", async event => {
  const dialog = event.currentTarget;
  const button = event.target.closest("button");
  if (!event.isTrusted || !dialog.open || !button || button.disabled) return;
  const choice = button.value;
  const version = dialog.dataset.version;
  dialog.close();
  if (!version || version !== readyVersion || !["restart", "on_exit", "cancel"].includes(choice)) return;
  showUpdateProgress(choice === "restart" ? "[[js:ui.preparing_installation]]" : "[[js:ui.saving_your_choice]]");
  try {
    const query = new URLSearchParams({action: choice, version});
    const res = await api("/api/updates/apply?" + query, {method:"POST"});
    if (res.will_restart) {
      showUpdateProgress("[[js:ui.restarting_app]]");
    } else {
      renderUpdateInfo(res.info);
      toast(res.info.install_on_exit ? "[[js:ui.update_will_install_on_exit]]" : "[[js:ui.installation_on_exit_canceled]]");
    }
  } catch (e) {
    showUpdateProgress("");
    toast(e.message);
    api("/api/updates/status").then(renderUpdateInfo).catch(() => {});
  }
});

document.getElementById("btn-upd-notes").addEventListener("click", () => {
  const el = document.getElementById("upd-notes-box");
  el.style.display = el.style.display === "none" ? "block" : "none";
});
document.getElementById("btn-upd-install-top").addEventListener("click", triggerUpdateInstall);
document.getElementById("btn-upd-install-set").addEventListener("click", triggerUpdateInstall);
document.getElementById("btn-upd-check").addEventListener("click", async event => {
  const button = event.currentTarget;
  setBusy(button, true);
  try {
    const u = await api("/api/updates/check", { method: "POST" });
    renderUpdateInfo(u);
    if (u.error) toast(u.error);
    else toast(u.update_available ? `[[js:ui.found_version_v]]${u.latest_version}!` : "[[js:ui.you_re_up_to_date]]");
  } catch (e) { toast(e.message); }
  finally { setBusy(button, false); }
});
