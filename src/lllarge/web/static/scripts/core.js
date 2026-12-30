const TOKEN = "__LLLARGE_SESSION_TOKEN__";
const PAGE_TITLES = {
  jobs: "[[js:ui.tasks]]",
  new: "[[js:ui.copy]]",
  account: "[[js:ui.account]]",
  settings: "[[js:ui.settings]]",
  journal: "[[js:ui.journal]]",
};
const state = {
  jobs: [],
  selectedJobId: null,
  subtab: "queue",
  lastDryRunJobId: null,
  dlFilter: { album: null, year: null, media_type: null },
  dlOffset: 0,
  itemOffset: 0,
  selectedRemoteIds: new Map(),
  theme: localStorage.getItem("lllarge_theme") || "system",
  uiScale: parseInt(localStorage.getItem("lllarge_scale") || "100", 10),
};

const THEME_ICONS = {
  system: '<path d="M12 22c5.52 0 10-4.48 10-10S17.52 2 12 2 2 6.48 2 12s4.48 10 10 10Zm0-18c4.41 0 8 3.59 8 8s-3.59 8-8 8V4Z"/>',
  light: '<path d="M12 7a5 5 0 1 0 0 10 5 5 0 0 0 0-10Zm0-5a1 1 0 0 1 1 1v2a1 1 0 1 1-2 0V3a1 1 0 0 1 1-1Zm0 16a1 1 0 0 1 1 1v2a1 1 0 1 1-2 0v-2a1 1 0 0 1 1-1Zm9-7a1 1 0 1 1 0 2h-2a1 1 0 1 1 0-2h2ZM5 11a1 1 0 1 1 0 2H3a1 1 0 1 1 0-2h2Zm13.36-5.36a1 1 0 0 1 0 1.41l-1.41 1.42a1 1 0 0 1-1.42-1.42l1.42-1.41a1 1 0 0 1 1.41 0ZM8.47 15.53a1 1 0 0 1 0 1.42l-1.42 1.41a1 1 0 0 1-1.41-1.41l1.41-1.42a1 1 0 0 1 1.42 0Zm9.89 2.83a1 1 0 0 1-1.41 0l-1.42-1.41a1 1 0 1 1 1.42-1.42l1.41 1.42a1 1 0 0 1 0 1.41ZM8.47 8.47a1 1 0 0 1-1.42 0L5.64 7.05a1 1 0 0 1 1.41-1.41l1.42 1.41a1 1 0 0 1 0 1.42Z"/>',
  dark: '<path d="M12 3a9 9 0 1 0 9 9c0-.46-.04-.92-.1-1.36a5.389 5.389 0 0 1-4.4 2.26 5.403 5.403 0 0 1-3.14-9.8c-.44-.06-.9-.1-1.36-.1Z"/>',
};
const THEME_LABELS = { system: "[[js:ui.system_default]]", light: "[[js:ui.light]]", dark: "[[js:ui.dark]]" };
const osDarkMedia = window.matchMedia("(prefers-color-scheme: dark)");

function applyThemeAndScale() {
  if (!["system", "light", "dark"].includes(state.theme)) state.theme = "system";
  document.documentElement.setAttribute("data-theme", state.theme);
  const clamped = Math.max(90, Math.min(150, state.uiScale || 100));
  state.uiScale = clamped;
  document.documentElement.style.setProperty("--ll-scale", String(clamped / 100));
  document.getElementById("scale-cur").textContent = `${clamped}%`;

  // Sync top-bar theme icon & tooltip
  const iconSvg = document.getElementById("theme-icon-svg");
  if (iconSvg) iconSvg.innerHTML = THEME_ICONS[state.theme];
  const toggleBtn = document.getElementById("btn-theme-toggle");
  if (toggleBtn) toggleBtn.title = `[[js:ui.theme_prefix]] ${THEME_LABELS[state.theme]} [[js:ui.click_to_change]]`;

  // Sync Settings segmented control
  document.querySelectorAll("#set-theme-seg button").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.themeOpt === state.theme);
    btn.setAttribute("aria-pressed", String(btn.dataset.themeOpt === state.theme));
  });

  localStorage.setItem("lllarge_theme", state.theme);
  localStorage.setItem("lllarge_scale", String(clamped));
}
applyThemeAndScale();
osDarkMedia.addEventListener("change", () => {
  if (state.theme === "system") applyThemeAndScale();
});
