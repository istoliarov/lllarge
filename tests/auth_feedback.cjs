// No browser, network, or third-party packages. Run only the account handlers.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const html = fs.readFileSync(process.argv[2], "utf8");
const path = require("node:path");
const component = name => fs.readFileSync(path.join(path.dirname(process.argv[2]), name + ".js"), "utf8");
const handlers = component("account");
const controls = new Map();
let now = 0, tick, elapsed, focus, request, posts = 0, cleared = 0;
function element(id) {
  if (!controls.has(id)) controls.set(id, {
    style: {}, value: "", firstElementChild: {},
    addEventListener(event, fn) { this[event] = fn; },
    setAttribute(key, value) { this[key] = value; },
    removeAttribute(key) { delete this[key]; },
    querySelector() { return {textContent: id}; },
    closest() { return {append(node) { elapsed = node; }}; },
    remove() { elapsed = undefined; },
    focus() { focus = id; },
  });
  return controls.get(id);
}
const buttons = Array.from(html.matchAll(/auth-action" id="([^"]+)"/g), m => element(m[1]));
const pending = {requires_2fa: true, two_factor_delivery: "mock"};
const context = vm.createContext({
  document: {getElementById: element, querySelectorAll: () => buttons, createElement: element},
  performance: {now: () => now},
  setInterval(fn) { tick = fn; return 1; },
  clearInterval() { tick = undefined; },
  clearTimeout() {},
  toast() {},
  refreshStorage() {},
  gallery: {onAccount() {}},
  clearCopySelection() { cleared++; },
  api(path) {
    if (path === "/api/auth/status") return Promise.resolve(pending);
    posts++;
    return new Promise((resolve, reject) => { request = {path, resolve, reject}; });
  },
});
vm.runInContext(handlers, context);

async function test() {
  const password = element("in-pass"), code = element("in-2fa");
  const login = element("btn-login"), verify = element("btn-2fa");
  password.value = "synthetic";
  const signingIn = login.click();
  assert.equal(request.path, "/api/auth/login");
  assert.equal(login["aria-busy"], "true");
  assert.ok(password.disabled && buttons.every(button => button.disabled));
  password.keydown({key: "Enter"});
  context.refreshAuth();
  await Promise.resolve();
  assert.equal(posts, 1);
  assert.notEqual(element("acc-2fa").style.display, "flex");
  now = 4000;
  tick();
  assert.equal(elapsed, undefined);
  now = 6000;
  tick();
  assert.match(elapsed.textContent, /6 с$/);
  request.resolve(pending);
  await signingIn;
  assert.equal(password.value, "");
  assert.equal(elapsed, undefined);
  assert.equal(tick, undefined);
  assert.equal(login["aria-busy"], undefined);
  assert.equal(focus, "in-2fa");

  code.value = "12";
  await verify.click();
  assert.equal(posts, 1);
  assert.equal(tick, undefined);
  code.value = "123456";
  const checking = verify.click();
  assert.equal(request.path, "/api/auth/2fa");
  assert.equal(verify["aria-busy"], "true");
  assert.ok(code.disabled);
  code.keydown({key: "Enter"});
  assert.equal(posts, 2);
  focus = undefined;
  request.reject(new Error("Код не принят"));
  await checking;
  assert.equal(element("error-2fa").textContent, "Код не принят");
  assert.equal(verify["aria-busy"], undefined);
  assert.equal(tick, undefined);
  assert.ok(!code.disabled && !verify.disabled);
  assert.equal(focus, "in-2fa");
  code.value = "654321";
  const retry = verify.click();
  request.resolve({auth: {authenticated: true, backend_name: "mock"}, resumed_jobs: []});
  await retry;
  assert.equal(element("acc-connected").style.display, "grid");
  assert.equal(cleared, 1);
  assert.equal(element("copy-signin").hidden, true);
  assert.equal(element("error-2fa").textContent, "");
  assert.equal(code.value, "");
  assert.equal(tick, undefined);
}
test().catch(error => { console.error(error); process.exitCode = 1; });
