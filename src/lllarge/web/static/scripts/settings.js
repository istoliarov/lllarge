// Serialize small preference updates. A theme change must not reset other options.
const preferences = {
  "set-language": "language",
  "set-warm-cloud": "warm_cloud_catalog",
  "set-sleep": "prevent_sleep", "up-check-remote": "check_remote", "set-conc": "concurrency",
  "set-speed": "speed_limit_mbps", "set-live": "live_photo_mode",
  "set-auto-check": "auto_check_updates", "set-auto-install": "auto_install_updates",
};
let settingsWrites = Promise.resolve(), prefRevision = 0, savedSettings = null;
function displaySettings(s) {
  savedSettings = s;
  for (const [id, key] of Object.entries(preferences)) {
    const input = ui(id);
    if (input.type === "checkbox") input.checked = s[key];
    else input.value = s[key] ?? "";
    input.disabled = false;
  }
  state.theme = s.theme;
  state.uiScale = s.ui_scale;
  applyThemeAndScale();
  state.smartSwitch?.settings();
}
async function refreshSettings() {
  refreshStorage();
  const revision = prefRevision;
  ui("settings-feedback").textContent = "";
  api("/api/updates/status").then(renderUpdateInfo).catch(() => toast("[[js:ui.update_status_failed]]"));
  await settingsWrites;
  try {
    const settings = await api("/api/settings");
    if (revision === prefRevision) displaySettings(settings);
  } catch {
    ui("settings-feedback").textContent = "[[js:ui.settings_read_failed]]";
  }
}
function savePreference(change) {
  const revision = ++prefRevision;
  const feedback = ui("settings-feedback");
  feedback.textContent = "[[js:ui.saving]]";
  settingsWrites = settingsWrites.then(async () => {
    try {
      savedSettings = await api("/api/settings", {method: "PUT", body: change});
      if (revision === prefRevision) feedback.textContent = "[[js:ui.saved]]";
    } catch {
      if (revision === prefRevision && savedSettings) displaySettings(savedSettings);
      feedback.textContent = "[[js:ui.settings_write_failed]]";
      toast(feedback.textContent);
    }
  });
  return settingsWrites;
}
for (const [id, key] of Object.entries(preferences)) {
  const input = ui(id);
  input.addEventListener("change", async () => {
    if (!input.reportValidity()) {
      ui("settings-feedback").textContent = "[[js:ui.invalid_speed]]";
      return;
    }
    const value = input.type === "checkbox" ? input.checked : id === "set-conc" && input.value === "auto"
      ? "auto" : id === "set-speed" || id === "set-conc"
      ? (input.value === "" ? null : Number(input.value)) : input.value;
    const affectsPlan = id === "set-live" || id === "up-check-remote";
    const recheck = affectsPlan && state.lastDryRunJobId;
    if (affectsPlan) resetPlan();
    if (key === "language") input.disabled = true;
    await savePreference({[key]: value});
    if (affectsPlan) state.smartSwitch?.settings();
    if (key === "language") {
      input.disabled = false;
      if (savedSettings?.language === value && value !== document.documentElement.lang) {
        // Only reload the view. The transfer engine and queue stay running.
        await settingsWrites;
        history.replaceState(null, "", "#settings");
        location.reload();
      }
      return;
    }
    if (id === "set-warm-cloud") refreshStorage();
    if (id === "set-live" && !ui("new-download").hidden) resetRemoteFilter();
    if (recheck && pickedPaths.length && !copyBusy) {
      toast("[[js:ui.plan_invalidated]]");
    }
  });
}
