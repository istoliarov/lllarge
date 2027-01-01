// No browser, timers or network: exercise actual app handlers with synthetic media.
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const assert = require("node:assert/strict");
const html = fs.readFileSync(process.argv[2], "utf8");
const component = name => fs.readFileSync(path.join(path.dirname(process.argv[2]), name + ".js"), "utf8");
const controls = new Map();
class Element extends EventTarget {
  style = {setProperty(k, v) { this[k] = v; }};
  dataset = {};
  children = [];
  buffered = {length: 0};
  duration = NaN;
  currentTime = 0;
  paused = true;
  hidden = false;
  append(el) { this.children.push(el); }
  replaceChildren() { this.children = []; }
  hasAttribute(k) { return this[k] !== undefined; }
  removeAttribute(k) { delete this[k]; }
  setAttribute(k, v) { this[k] = v; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  focus() {}
  async decode() {}
  async play() {
    if (!Number.isFinite(this.duration)) {
      this.duration = 240;
      this.dispatchEvent(new Event("loadedmetadata"));
    }
    this.paused = false;
    this.dispatchEvent(new Event("play"));
    this.dispatchEvent(new Event("playing"));
  }
  pause() { this.paused = true; this.dispatchEvent(new Event("pause")); }
  load() { this.currentTime = 0; this.duration = NaN; }
}
function byId(id) {
  assert.ok(html.includes('id="' + id + '"'), "Missing " + id);
  if (!controls.has(id)) controls.set(id, new Element());
  return controls.get(id);
}
const el = name => byId("viewer-" + name);
const document = Object.assign(new Element(), {getElementById: byId, createElement: () => new Element()});
const photo = {media_type: "photo", filename: "<shot>.heic", is_live_photo: true, size_bytes: 17000};
const movie = {media_type: "video", filename: "clip.mov", duration_seconds: 240, size_bytes: 1073741824};
const original = {quality: "original", size: movie.size_bytes};
let variants = [original, {quality: "small"}, {quality: "medium"}];
const streams = [], revoked = [];
let focus;
const gallery = {
  items: [photo, movie, ...Array.from({length: 200}, (_, i) => ({...photo, filename: i + ".jpg"}))],
  async thumbnail(item, img) { img.src = "thumb:" + item.filename; return true; },
  async large(item) { assert.equal(item.media_type, "photo"); return item.filename; },
  async move(item, delta) { return this.items[this.items.indexOf(item) + delta]; },
  async videoOptions(item) { assert.equal(item, movie); return variants; },
  async videoSource(item, option, signal) {
    streams.push({item, option, signal});
    return "local:" + option.quality;
  },
  returnFocus(item) { focus = item; },
};
const ctx = vm.createContext({
  gallery, document, AbortController, Image: Element,
  URL: {createObjectURL: name => "large:" + name, revokeObjectURL: url => revoked.push(url)},
});
vm.runInContext(component("format"), ctx);
vm.runInContext(component("viewer"), ctx);
const viewer = vm.runInContext("viewer", ctx);
const flush = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  viewer.open(photo);
  await flush();
  assert.equal(el("name").textContent, photo.filename);
  assert.equal(el("live").hidden, false);
  assert.equal(el("strip").children.length, 12);
  assert.equal(el("preview").src, "large:" + photo.filename);
  await el("next").onclick();
  await flush();
  assert.deepEqual(revoked, ["large:" + photo.filename]);
  assert.equal(el("strip").children.length, 0);
  assert.equal(el("preview").src, "thumb:" + movie.filename);
  assert.equal(el("choice").textContent, "Среднее");
  assert.equal(streams.length, 0);
  assert.equal(el("video").src, undefined);

  await el("start").onclick();
  assert.equal(el("video").src, "local:medium");
  el("seek").value = "212.5";
  el("seek").oninput();
  assert.equal(el("video").currentTime, 0);
  el("seek").onchange();
  assert.equal(el("video").currentTime, 212.5);
  el("options").children[0].onclick();
  await flush();
  assert.equal(streams[0].signal.aborted, true);
  assert.equal(el("video").src, "local:small");
  assert.equal(el("video").currentTime, 212.5);
  assert.equal(el("video").paused, false);
  el("mute").onclick();
  assert.equal(el("video").muted, true);
  document.hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  assert.equal(streams[1].signal.aborted, true);
  assert.equal(el("video").src, undefined);
  assert.equal(el("preview").src, undefined);
  document.hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  await flush();
  assert.equal(el("choice").textContent, "Экономия");
  assert.equal(streams.length, 2);
  await el("play").onclick();
  assert.equal(el("video").currentTime, 212.5);
  byId("viewer").dispatchEvent(new Event("cancel"));
  assert.equal(streams[2].signal.aborted, true);
  assert.equal(focus, movie);
  assert.equal(el("video").src, undefined);
  assert.equal(viewer.active, false);

  variants = [original];
  viewer.open(movie);
  await flush();
  assert.match(el("status").textContent, /только оригинал.*ГБ/);
  assert.equal(streams.length, 3);
  assert.equal(el("quality").disabled, true);
  const pending = el("play").onclick();
  viewer.close();
  await pending;
  assert.equal(el("video").src, undefined);
  assert.equal(streams[3].signal.aborted, true);

  let resolveLater;
  gallery.large = () => new Promise(resolve => { resolveLater = resolve; });
  viewer.open(photo);
  viewer.open(movie);
  resolveLater("late");
  await flush();
  assert.equal(el("preview").src, "thumb:" + movie.filename);
  viewer.close();
})().catch(error => { console.error(error); process.exitCode = 1; });
