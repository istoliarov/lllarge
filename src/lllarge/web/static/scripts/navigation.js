// Capture the old segment before the click changes the active button.
document.querySelectorAll("#dir-seg, #set-theme-seg, #library-view").forEach(group => {
  group.addEventListener("click", event => {
    const next = event.target.closest("button");
    const old = group.querySelector("button.active");
    if (!next || !old || old === next || reduceMotion.matches || !next.clientWidth) return;
    old.classList.remove("sliding");
    next.style.setProperty("--from-x", (old.offsetLeft - next.offsetLeft) + "px");
    next.style.setProperty("--from-width", old.clientWidth / next.clientWidth);
    next.classList.add("sliding");
  }, true);
  group.addEventListener("animationend", event => {
    if (event.animationName === "segment-slide") event.target.classList.remove("sliding");
  });
});

function toast(msg) {
  const el = document.getElementById("toast");
  el.classList.remove("leaving");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => {
    if (reduceMotion.matches) { el.style.display = "none"; return; }
    el.classList.add("leaving");
    window.__toastTimer = setTimeout(() => { el.style.display = "none"; }, 160);
  }, 3400);
}

async function api(path, opts = {}) {
  const headers = { "X-LLLarge-Token": TOKEN, ...(opts.headers || {}) };
  if (opts.body && typeof opts.body !== "string") {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  const r = await fetch(path, { ...opts, headers });
  if (!r.ok) {
    let msg = `HTTP ${r.status}`;
    try { const d = await r.json(); msg = d.detail || msg; } catch {}
    throw Object.assign(new Error(typeof msg === "string" ? msg : "[[js:ui.invalid_input]]"), {status: r.status});
  }
  return r.json();
}

function openPage(name) {
  const previous = document.querySelector(".page.active");
  const navPage = name === "journal" ? "settings" : name;
  document.querySelectorAll(".m3-nav-btn").forEach(b => b.classList.toggle("active", b.dataset.page === navPage));
  document.querySelector(".m3-scroll-area").scrollTop = 0;
  document.querySelectorAll(".page").forEach(p => p.classList.toggle("active", p.dataset.panel === name));
  document.getElementById("topbar-title").textContent = PAGE_TITLES[name] || "lllarge";
  renderInstallation();
  if (name === "jobs") refreshJobs();
  if (name === "account") refreshAuth();
  if (name === "settings") refreshSettings();
  if (name === "journal") refreshJournal();
  const current = document.querySelector(".page.active");
  gallery.onPage();
  if (current !== previous) animatePage(current);
}
document.querySelectorAll(".m3-nav-btn").forEach(b => b.addEventListener("click", () => openPage(b.dataset.page)));
document.querySelectorAll("[data-jump]").forEach(b => b.addEventListener("click", () => openPage(b.dataset.jump)));

function persistDisplayPrefs() {
  applyThemeAndScale();
  savePreference({theme: state.theme, ui_scale: state.uiScale});
}
document.getElementById("scale-dec").addEventListener("click", () => { state.uiScale = Math.max(90, state.uiScale - 10); persistDisplayPrefs(); });
document.getElementById("scale-cur").addEventListener("click", () => { state.uiScale = 100; persistDisplayPrefs(); });
document.getElementById("scale-inc").addEventListener("click", () => { state.uiScale = Math.min(150, state.uiScale + 10); persistDisplayPrefs(); });
document.getElementById("btn-theme-toggle").addEventListener("click", () => {
  const order = ["system", "light", "dark"];
  state.theme = order[(order.indexOf(state.theme) + 1) % order.length];
  persistDisplayPrefs();
  toast(`[[js:ui.theme_prefix]] ${THEME_LABELS[state.theme]}`);
});
document.querySelectorAll("#set-theme-seg button").forEach(btn => {
  btn.addEventListener("click", () => {
    state.theme = btn.dataset.themeOpt;
    persistDisplayPrefs();
    toast(`[[js:ui.theme_prefix]] ${THEME_LABELS[state.theme]}`);
  });
});
