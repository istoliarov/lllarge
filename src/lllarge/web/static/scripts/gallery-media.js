// Cache compressed thumbnails only. Each mounted image owns one short-lived
// object URL and releases both the URL and its decoded surface when it leaves.
function galleryMedia(onError) {
  const cache = new Map(), pending = [];
  const maxBytes = 12 * 1024 * 1024;
  let bytes = 0, reading = 0, revision = "", lifetime = new AbortController();

  function reset(next = "") {
    lifetime.abort();
    lifetime = new AbortController();
    cache.clear();
    bytes = 0;
    revision = next;
  }

  function pump() {
    const cap = state.jobs.some(j => j.status === "running") ? 1 : 2;
    while (reading < cap && pending.length) {
      const work = pending.shift();
      work.signal.removeEventListener("abort", work.cancel);
      if (work.signal.aborted) { work.cancel(); continue; }
      ++reading;
      work.resolve();
    }
  }

  function reserve(signal) {
    return new Promise((resolve, reject) => {
      const work = {resolve, signal, cancel() {
        const index = pending.indexOf(work);
        if (index >= 0) pending.splice(index, 1);
        reject(signal.reason);
      }};
      signal.addEventListener("abort", work.cancel, {once: true});
      pending.push(work);
      pump();
    });
  }

  async function jpeg(asset, large, signal) {
    signal.throwIfAborted();
    const query = new URLSearchParams({revision, asset_id: asset.remote_asset_id, large});
    const response = await fetch("/api/gallery/preview?" + query, {
      signal, headers: {"X-LLLarge-Token": TOKEN}, cache: "no-store",
    });
    if (!response.ok) {
      const error = Object.assign(new Error(), {status: response.status});
      onError(error);
      throw error;
    }
    return response.blob();
  }

  async function thumbnail(asset, img, external) {
    const signal = AbortSignal.any([lifetime.signal, external]);
    const key = asset.remote_asset_id;
    try {
      signal.throwIfAborted();
      if (!cache.has(key)) {
        await reserve(signal);
        try {
          if (!cache.has(key)) {
            const blob = await jpeg(asset, false, signal);
            signal.throwIfAborted();
            if (!cache.has(key)) {
              cache.set(key, blob);
              bytes += blob.size;
            }
          }
        } finally {
          --reading;
          pump();
        }
      }
      const blob = cache.get(key);
      cache.delete(key);
      cache.set(key, blob);
      while (bytes > maxBytes || cache.size > 160) {
        const first = cache.keys().next().value;
        bytes -= cache.get(first).size;
        cache.delete(first);
      }
      const url = URL.createObjectURL(blob);
      const release = () => {
        if (img.getAttribute("src") === url) img.removeAttribute("src");
        URL.revokeObjectURL(url);
      };
      signal.addEventListener("abort", release, {once: true});
      img.src = url;
      try { await img.decode(); }
      catch { release(); return false; }
      return !signal.aborted;
    } catch { return false; }
  }

  // The worker only attaches the header to a same-origin video request.
  navigator.serviceWorker?.addEventListener("message", event => {
    if (event.source !== navigator.serviceWorker.controller ||
        event.source?.scriptURL !== location.origin + "/gallery-worker.js" ||
        event.data !== "gallery-session" || event.origin !== location.origin) return;
    event.ports[0]?.postMessage(revision && viewer.active ? TOKEN : null);
  });

  async function videoSource(asset, option, signal) {
    const sw = navigator.serviceWorker;
    if (!sw) throw new Error("Secure playback is unavailable");
    signal.throwIfAborted();
    if (!sw.controller) {
      await sw.register("/gallery-worker.js", {scope: "/", updateViaCache: "none"});
      if (!sw.controller) {
        const timeout = AbortSignal.any([signal, AbortSignal.timeout(6000)]);
        await new Promise((resolve, reject) => {
          timeout.throwIfAborted();
          sw.addEventListener("controllerchange", resolve, {once: true, signal: timeout});
          timeout.addEventListener("abort", () => reject(timeout.reason), {once: true});
        });
      }
    }
    signal.throwIfAborted();
    return "/api/gallery/stream?" + new URLSearchParams({id: option.id});
  }

  async function videoOptions(asset, signal) {
    const query = new URLSearchParams({asset_id: asset.remote_asset_id, revision});
    try { return await api("/api/gallery/video?" + query, {signal, cache: "no-store"}); }
    catch (error) { onError(error); throw error; }
  }

  return {
    reset, thumbnail, videoOptions, videoSource,
    large: (asset, signal) => jpeg(asset, true, AbortSignal.any([signal, lifetime.signal])),
  };
}
