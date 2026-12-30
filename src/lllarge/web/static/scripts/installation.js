// Windows installation. The server chooses the source and target paths.
const installCard = document.getElementById("windows-install");
const installHome = installCard.parentElement;
const installButton = document.getElementById("btn-install-app");
const portableButton = document.getElementById("btn-portable");
const installError = document.getElementById("install-error");
let installation, showInstallOffer = false, installBusy = false, installedNow = false;

function renderInstallation() {
  const page = document.querySelector(".page.active")?.dataset.panel;
  const settings = page === "settings";
  ui("install-settings").hidden = !installation?.available;
  if (settings) {
    ui("install-slot").append(installCard);
    ui("windows-label").lastElementChild.textContent = installation?.running_installed
      ? "[[js:ui.windows_shortcuts]]" : "[[js:ui.windows_installation]]";
  } else if (installCard.parentElement !== installHome) {
    installHome.insertBefore(installCard, document.querySelector('[data-panel="jobs"]'));
  }
  const offer = page === "jobs" && (installedNow || (showInstallOffer && !installation?.installed));
  const visible = installation?.available && (settings || offer);
  installCard.style.display = visible ? "flex" : "none";
  if (!visible) return;
  const installed = installation.installed;
  const restarting = installation.will_restart;
  const busy = Boolean(installBusy || restarting);
  document.getElementById("install-title").textContent = installed
    ? "[[js:ui.lllarge_installed]]" : "[[js:ui.install_lllarge_for_windows]]";
  const description = document.getElementById("install-description");
  if (restarting) {
    description.textContent = "[[js:ui.shortcuts_done]]";
  } else if (installBusy) {
    description.textContent = "[[js:ui.creating_shortcuts]]";
  } else {
    if (!installed) {
      description.textContent = "[[js:ui.install_description]]";
    } else if (installation.running_installed) {
      description.textContent = "[[js:ui.installed_mode]]";
    } else {
      description.textContent = "[[js:ui.portable_mode]]";
    }
    if (!installation.running_installed && !rememberLogin.checked) {
      description.textContent += " [[js:ui.session_restart_hint]]";
    }
  }
  const path = document.getElementById("install-path");
  path.style.display = settings && installation.path ? "block" : "none";
  path.textContent = installation.path || "";
  portableButton.style.display = settings || restarting ? "none" : "inline-flex";
  portableButton.textContent = installed ? "[[js:ui.done]]" : "[[js:ui.skip_installation]]";
  installButton.style.display = !settings && installed && !restarting ? "none" : "inline-flex";
  installButton.textContent = restarting ? "[[js:ui.restarting]]" : installBusy ? "[[js:ui.installing]]"
    : !installed ? "[[js:ui.install]]" : installation.running_installed ? "[[js:ui.restore_shortcuts]]" : "[[js:ui.open_installed_app]]";
  installButton.setAttribute("aria-busy", String(busy));
  installButton.disabled = portableButton.disabled = busy;
}

installButton.addEventListener("click", async () => {
  if (installBusy || installation.will_restart) return;
  if (!installation.running_installed && (authBusy || document.getElementById("acc-2fa").style.display === "flex")) {
    installError.textContent = "[[js:ui.finish_auth]]";
    return;
  }
  installBusy = true;
  installError.textContent = "";
  renderInstallation();
  try {
    const repair = installation.installed;
    installation = await api("/api/installation/install", { method: "POST" });
    installedNow = !repair && document.querySelector(".page.active")?.dataset.panel === "jobs";
    if (installation.will_restart) toast("[[js:ui.opening_the_installed_app]]");
    else toast(repair ? "[[js:ui.shortcuts_restored]]" : "[[js:ui.app_installed_and_shortcuts_created]]");
  } catch (e) {
    installError.textContent = e.message;
  } finally {
    installBusy = false;
    renderInstallation();
  }
});

portableButton.addEventListener("click", async () => {
  if (!installation.installed) {
    try {
      await api("/api/settings", { method: "PUT", body: { show_install_offer: false } });
    } catch (e) {
      installError.textContent = e.message;
      return;
    }
    showInstallOffer = false;
    toast("[[js:ui.install_later]]");
  }
  installedNow = false;
  renderInstallation();
});
