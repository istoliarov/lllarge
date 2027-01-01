const codeInput = document.getElementById("in-2fa");
const emailInput = document.getElementById("in-email");
const passwordInput = document.getElementById("in-pass");
const rememberLogin = document.getElementById("remember-login");
function updateRememberHint() {
  document.getElementById("remember-hint").textContent = rememberLogin.checked
    ? "[[js:ui.remember_hint]]"
    : "[[js:ui.session_only_hint]]";
}
rememberLogin.addEventListener("change", updateRememberHint);
const codeError = document.getElementById("error-2fa");
const loginError = document.getElementById("login-error");
const resendButton = document.getElementById("btn-resend-2fa");
const authAnnouncement = document.getElementById("auth-announcement");
const authButtons = document.querySelectorAll(".auth-action");
let authRequest = 0, authBusy = false, canVerify = false, retryAt = 0, retryTimer, copyAccount;

function updateAuthControls() {
  clearTimeout(retryTimer);
  const seconds = Math.max(0, Math.ceil((retryAt - performance.now()) / 1000));
  authButtons.forEach(button => { button.disabled = authBusy; });
  resendButton.firstElementChild.textContent = seconds ? `[[js:ui.try_again_in]] ${seconds} [[js:ui.seconds_short]]` : "[[js:ui.request_a_new_code]]";
  resendButton.disabled = authBusy || seconds > 0;
  codeInput.disabled = authBusy || !canVerify;
  document.getElementById("btn-2fa").disabled = codeInput.disabled;
  emailInput.disabled = passwordInput.disabled = rememberLogin.disabled = authBusy;
  if (seconds) retryTimer = setTimeout(updateAuthControls, 1000);
}

async function loadAuthStatus() {
  const request = ++authRequest;
  const a = await api("/api/auth/status");
  if (request === authRequest) renderAuth(a);
}

function refreshAuth() {
  // An auth_updated event can arrive before the corresponding POST response.
  if (!authBusy) loadAuthStatus().catch(() => toast("[[js:ui.auth_status_failed]]"));
}

function renderAuth(a) {
  ++authRequest;
  const account = a.authenticated ? a.account_hint || a.backend_name : null;
  if (copyAccount !== undefined && account !== copyAccount) clearCopySelection();
  copyAccount = account;
  gallery.onAccount(account);
  refreshStorage();
  document.getElementById("copy-signin").hidden = a.authenticated;
  canVerify = a.requires_2fa && !!a.two_factor_delivery;
  retryAt = performance.now() + (a.two_factor_retry_after || 0) * 1000;
  if (!canVerify) codeInput.value = "";
  updateAuthControls();
  const dot = document.getElementById("top-dot");
  const ddot = document.getElementById("drawer-dot");
  const txt = document.getElementById("top-status");
  const dtxt = document.getElementById("drawer-quota-text");
  const dbar = document.getElementById("drawer-quota-bar");

  if (a.authenticated) {
    dot.className = "status-dot";
    ddot.className = "status-dot";
    txt.textContent = a.backend_name === "mock" ? "[[js:ui.demo_mode]]" : "iCloud";
    document.getElementById("acc-connected").style.display = "grid";
    document.getElementById("acc-login").style.display = "none";
    document.getElementById("acc-2fa").style.display = "none";
    document.getElementById("acc-email").textContent = a.account_hint || "Apple ID";
    document.getElementById("acc-warning").hidden = a.web_access_ok !== false;
    document.getElementById("acc-remember").textContent = a.backend_name === "mock"
      ? "[[js:ui.demo_mode]]" : a.remember ? "[[js:ui.automatically]]" : "[[js:ui.until_the_app_closes]]";
    if (a.quota && a.quota.total_bytes > 0) {
      const pct = Math.min(100, Math.round((a.quota.used_bytes / a.quota.total_bytes) * 100));
      dbar.style.width = `${pct}%`;
      dtxt.textContent = `[[js:ui.available]] ${fmtBytes(a.quota.available_bytes)} [[js:ui.of]] ${fmtBytes(a.quota.total_bytes)}`;
      document.getElementById("acc-quota-block").innerHTML = `
        <div class="m3-progress" style="margin:0.45rem 0;"><div class="m3-progress-bar ok" style="width:${pct}%;"></div></div>
        <div class="muted"><strong>${fmtBytes(a.quota.available_bytes)} [[markup:ui.free]]</strong> [[markup:ui.of]] ${fmtBytes(a.quota.total_bytes)}</div>`;
    } else {
      dbar.style.width = "0%";
      dtxt.textContent = "[[js:ui.storage_not_checked]]";
      document.getElementById("acc-quota-block").textContent = "[[js:ui.quota_failed]]";
    }
  } else if (a.requires_2fa) {
    dot.className = "status-dot warn";
    ddot.className = "status-dot warn";
    txt.textContent = "[[js:ui.requires_2fa]]";
    dtxt.textContent = canVerify ? "[[js:ui.waiting_for_a_2fa_code]]" : "[[js:ui.resend_prompt]]";
    dbar.style.width = "0%";
    const tips = {
      trusted_device: "[[js:ui.trusted_device_hint]]",
      sms: "[[js:ui.sms_hint]]",
      unknown: "[[js:ui.verification_hint]]",
      mock: "[[js:ui.demo_code_hint]]",
    };
    document.getElementById("delivery-2fa").textContent = tips[a.two_factor_delivery]
      || "[[js:ui.expired_code_hint]]";
    document.getElementById("acc-connected").style.display = "none";
    document.getElementById("acc-login").style.display = "none";
    document.getElementById("acc-2fa").style.display = "flex";
  } else {
    dot.className = "status-dot err";
    ddot.className = "status-dot err";
    txt.textContent = "[[js:ui.sign_in_to_icloud]]";
    dtxt.textContent = "[[js:ui.signed_out]]";
    dbar.style.width = "0%";
    document.getElementById("acc-connected").style.display = "none";
    document.getElementById("acc-login").style.display = "flex";
    document.getElementById("acc-2fa").style.display = "none";
  }
}

function showAuthWait(button) {
  button.setAttribute("aria-busy", "true");
  authAnnouncement.textContent = button.querySelector(".auth-wait").textContent;
  const started = performance.now();
  const elapsed = document.createElement("p");
  elapsed.className = "auth-elapsed muted";
  elapsed.setAttribute("aria-hidden", "true");
  const timer = setInterval(() => {
    const seconds = Math.floor((performance.now() - started) / 1000);
    if (seconds < 5) return;
    elapsed.textContent = `[[js:ui.waiting_for_a_response]] ${seconds} [[js:ui.seconds_short]]`;
    if (!elapsed.isConnected) button.closest(".m3-card").append(elapsed);
  }, 1000);
  return () => {
    clearInterval(timer);
    elapsed.remove();
    button.removeAttribute("aria-busy");
    authAnnouncement.textContent = "";
  };
}

function onAuthAction(id, errorBox, action) {
  const button = document.getElementById(id);
  button.addEventListener("click", async () => {
    if (authBusy || button.disabled) return;
    loginError.textContent = codeError.textContent = "";
    if (id === "btn-2fa" && !/^[0-9]{6}$/.test(codeInput.value.trim())) {
      codeError.textContent = "[[js:ui.enter_the_six_digit_code]]";
      codeInput.focus();
      return;
    }
    ++authRequest; // Ignore older status reads while this action owns the form.
    authBusy = true;
    const stopWait = showAuthWait(button);
    updateAuthControls();
    try {
      await action();
    } catch (e) {
      const message = e instanceof TypeError ? "[[js:ui.app_unavailable]]" : e.message;
      if (errorBox) errorBox.textContent = message;
      else toast(message);
      // A failed verification or resend may have invalidated the current code.
      if (errorBox === codeError) await loadAuthStatus().catch(() => {});
    } finally {
      stopWait();
      authBusy = false;
      updateAuthControls();
      if (canVerify) codeInput.focus();
      else if (loginError.textContent) passwordInput.focus();
    }
  });
}

onAuthAction("btn-login", loginError, async () => {
  try {
    const result = await api("/api/auth/login", { method: "POST", body: {
      apple_id: emailInput.value.trim(),
      password: passwordInput.value,
      remember: rememberLogin.checked,
    }});
    renderAuth(result);
  } finally {
    passwordInput.value = "";
  }
});

onAuthAction("btn-resend-2fa", codeError, async () => {
  codeInput.value = "";
  const a = await api("/api/auth/2fa/resend", { method: "POST" });
  renderAuth(a);
  if (a.backend_name !== "mock") toast("[[js:ui.new_code_requested]]");
});

async function endSession() {
  await api("/api/auth/logout", { method: "POST" });
  await loadAuthStatus();
}

onAuthAction("btn-cancel-2fa", codeError, endSession);
onAuthAction("btn-2fa", codeError, async () => {
  const code = codeInput.value.trim();
  codeInput.value = "";
  const res = await api("/api/auth/2fa", { method: "POST", body: { code }});
  renderAuth(res.auth);
  if (res.auth.authenticated) toast(res.resumed_jobs.length ? "[[js:ui.2fa_verified_tasks_resumed]]" : "[[js:ui.signed_in]]");
});
onAuthAction("btn-logout", null, async () => {
  await endSession();
  toast("[[js:ui.signed_out_notice]]");
});
onAuthAction("btn-refresh-auth", null, loadAuthStatus);
for (const [input, id] of [[passwordInput, "btn-login"], [codeInput, "btn-2fa"]]) {
  input.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.repeat && !event.isComposing) document.getElementById(id).click();
  });
}
