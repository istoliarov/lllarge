// Exercise the real thumbnail queue, URL lifetime and request headers offline.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const source = fs.readFileSync(path.join(path.dirname(process.argv[2]), "gallery-media.js"), "utf8");
const state = {jobs: []}, calls = [], urls = new Set();
let sequence = 0, active = 0, peak = 0;
const ctx = vm.createContext({
  state, navigator: {}, AbortSignal, AbortController, URLSearchParams, TOKEN: "synthetic",
  URL: {
    createObjectURL() {
      const key = "blob:" + ++sequence;
      urls.add(key);
      return key;
    },
    revokeObjectURL(key) { urls.delete(key); },
  },
  async fetch(url, options) {
    const query = new URL(url, "http://127.0.0.1").searchParams;
    assert.equal(options.headers["X-LLLarge-Token"], "synthetic");
    assert.equal(options.cache, "no-store");
    assert(!query.has("token"));
    calls.push(query);
    peak = Math.max(peak, ++active);
    await new Promise(resolve => setImmediate(resolve));
    --active;
    options.signal.throwIfAborted();
    return {ok: true, blob: async () => ({size: 512 * 1024})};
  },
});
vm.runInContext(source, ctx);
const media = ctx.galleryMedia(e => { throw e; });
function thumb(id, controller = new AbortController()) {
  const img = {
    getAttribute() { return this.src; },
    removeAttribute() { delete this.src; },
    async decode() { assert(urls.has(this.src)); },
  };
  const done = media.thumbnail({remote_asset_id: String(id)}, img, controller.signal);
  return {controller, img, done};
}

async function test() {
  media.reset("one");
  const first = [thumb(1), thumb(2), thumb(3)];
  first[2].controller.abort();
  assert.deepEqual(await Promise.all(first.map(t => t.done)), [true, true, false]);
  assert.equal(peak, 2);
  assert.equal(calls.length, 2);
  first[0].controller.abort();
  assert(!first[0].img.src);
  assert.equal(urls.size, 1);
  assert(await thumb(1).done);
  assert.equal(calls.length, 2);
  state.jobs = [{status:"running"}];
  peak = 0;
  const others = Array.from({length:24}, (_, i) => thumb(4 + i));
  assert((await Promise.all(others.map(t => t.done))).every(Boolean));
  assert.equal(peak, 1);
  assert(await thumb(1).done);
  assert.equal(calls.length, 27); // oldest JPEG was evicted at the 12 MiB limit
  const late = thumb(88);
  await Promise.resolve();
  media.reset("two");
  assert.equal(await late.done, false);
  assert.equal(urls.size, 0);
  assert(await thumb(1).done);
  assert.equal(calls.at(-1).get("revision"), "two");
  assert.equal(calls.at(-1).get("large"), "false");
  const lifetime = new AbortController();
  await media.large({remote_asset_id:"1"}, lifetime.signal);
  assert.equal(calls.at(-1).get("large"), "true");
  media.reset();
  assert.equal(urls.size, 0);
}
test().catch(error => {console.error(error); process.exitCode = 1;});
