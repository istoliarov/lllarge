const gallery = (() => {
  const panel = ui("gallery"), scroller = ui("gallery-scroll"), picker = ui("gallery-month");
  const note = ui("gallery-note"), reload = ui("gallery-reload"), refresh = ui("gallery-refresh");
  const locale = "[[js:locale]]";
  const date = options => new Intl.DateTimeFormat(locale, {...options, timeZone: "UTC"});
  const dayFormat = date({day: "numeric", month: "long"});
  const monthFormat = date({month: "long"}), yearFormat = date({year: "numeric"});
  const monthOf = asset => asset?.created_at?.slice(0, 7) || "undated";
  const media = galleryMedia(handleError);
  const tiles = new Map(), visible = new Set(), mounted = new Map();
  const limit = 72;
  let items = [], revision = "", verified = "", account, hasBefore = false, hasAfter = false;
  let grid = localStorage.getItem("lllarge_library_view") === "grid";
  let pending, debounce, lifetime = new AbortController(), changed = false, loading = false;

  function active() {
    return !panel.hidden && panel.closest(".page").classList.contains("active") &&
      !document.hidden && !!account;
  }

  function message(text = "", button = "") {
    note.hidden = !text;
    note.firstElementChild.textContent = text;
    reload.hidden = !button;
    reload.textContent = button;
  }

  function status(s = storageData) {
    if (panel.hidden) return;
    const busy = manualRefresh || s?.refreshing;
    refresh.disabled = !!busy || !account;
    const stamp = verified ? new Date(verified) : null;
    const today = stamp?.toDateString() === new Date().toDateString();
    ui("gallery-stamp").textContent = busy
      ? "[[js:ui.index_progress]] " + (s?.processed || 0).toLocaleString(locale)
      : stamp ? "[[js:ui.gallery_checked]] " + stamp.toLocaleString(locale, {
        dateStyle: today ? undefined : "short", timeStyle: "short",
      }) : "";
    if (loading || changed || items.length) return;
    message(!account ? "" : revision ? "[[js:ui.gallery_empty]]" : busy
      ? "[[js:ui.refreshing_icloud_catalog]]" : "[[js:ui.refresh_prompt]]");
  }

  function handleError(error) {
    if (error.status === 401 && account) {
      expire();
      refreshAuth();
    } else if (error.status === 409) {
      changed = true;
      message("[[js:ui.gallery_changed]]", "[[js:ui.gallery_show]]");
    }
  }

  function expire() {
    // Status can still report a trusted login after a CDN rejection. Do not
    // restart the same requests in a loop while the user signs in again.
    const wasOpen = active();
    reset();
    if (wasOpen) {
      ui("dir-seg").querySelector('[data-dir="upload"]').click();
      copyError({status: 401});
    }
  }

  function release(tile) {
    mounted.get(tile)?.abort();
    mounted.delete(tile);
  }

  function suspend() {
    clearTimeout(debounce);
    debounce = null;
    for (const tile of mounted.keys()) release(tile);
  }

  function display() {
    if (!active() || viewer.active) return;
    for (const tile of visible) {
      if (mounted.has(tile)) continue;
      const controller = new AbortController();
      mounted.set(tile, controller);
      const fallback = tile.firstElementChild;
      fallback.hidden = true;
      media.thumbnail(tile.asset, tile.querySelector("img"), controller.signal).then(ok => {
        if (!controller.signal.aborted) fallback.hidden = ok;
      });
    }
  }

  const observer = new IntersectionObserver(entries => {
    for (const {target, isIntersecting} of entries) {
      if (isIntersecting && target.isConnected) visible.add(target);
      else {
        visible.delete(target);
        release(target);
      }
    }
    if (!debounce && active() && !viewer.active) {
      selectMonth();
      display();
    }
  }, {root: scroller});

  function clearTiles() {
    suspend();
    observer.disconnect();
    visible.clear();
    tiles.clear();
    scroller.replaceChildren();
  }

  function reset() {
    account = null;
    lifetime.abort();
    lifetime = new AbortController();
    revision = verified = "";
    items = [];
    changed = loading = false;
    pending = null;
    viewer.close();
    clearTiles();
    media.reset();
    picker.disabled = true;
    picker.replaceChildren(new Option("[[js:ui.gallery]]", ""));
    message();
    status();
  }

  function duration(seconds) {
    if (!seconds) return "";
    const hours = Math.floor(seconds / 3600);
    const mins = Math.floor(seconds % 3600 / 60);
    return (hours ? hours + ":" + String(mins).padStart(2, "0") : mins) + ":" +
      String(seconds % 60).padStart(2, "0");
  }

  function makeTile(asset) {
    const tile = document.createElement("button");
    tile.type = "button";
    tile.className = "gallery-tile";
    tile.asset = asset;
    tile.title = asset.filename;
    const fallback = document.createElement("span");
    fallback.className = "gallery-fallback";
    fallback.hidden = true;
    fallback.textContent = asset.filename;
    const image = new Image();
    image.alt = "";
    image.decoding = "async";
    tile.append(fallback, image);
    let label = asset.filename;
    if (asset.media_type === "video") {
      const time = duration(asset.duration_seconds);
      const tag = document.createElement("span");
      tag.className = "gallery-tag";
      tag.innerHTML = '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4v16l14-8z"/></svg>';
      tag.append(time);
      label += ", [[js:ui.viewer_video]] " + time;
      tile.append(tag);
    } else if (asset.is_live_photo) {
      label += ", Live Photo";
      tile.insertAdjacentHTML("beforeend", '<span class="gallery-tag gallery-live"><svg class="line-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="10" stroke-dasharray="1 2.14"/><circle cx="12" cy="12" r="7"/><circle cx="12" cy="12" r="3" fill="currentColor"/></svg></span>');
    }
    tile.setAttribute("aria-label", label);
    tile.addEventListener("click", () => {
      suspend();
      viewer.open(asset);
    });
    tiles.set(asset, tile);
    observer.observe(tile);
    return tile;
  }

  // Keep a sliding window of three pages. Reuse nodes in the overlap and
  // compensate for changes above the first visible tile when prepending.
  function firstVisible() {
    return items.find(item => visible.has(tiles.get(item))) || items[0];
  }

  function draw(anchor) {
    const focus = document.activeElement;
    const oldTop = tiles.get(anchor)?.getBoundingClientRect().top;
    const fragment = document.createDocumentFragment(), keep = new Set(items);
    for (const [item, tile] of tiles) {
      if (keep.has(item)) continue;
      observer.unobserve(tile);
      release(tile);
      visible.delete(tile);
      tiles.delete(item);
    }
    let day, group;
    for (const item of items) {
      const key = item.created_at?.slice(0, 10) || "";
      if (day !== key) {
        const title = document.createElement("h2");
        title.textContent = key && Number.isFinite(Date.parse(key))
          ? dayFormat.format(new Date(key)) : "[[js:ui.gallery_undated]]";
        group = document.createElement("div");
        group.className = "gallery-day";
        fragment.append(title, group);
        day = key;
      }
      group.append(tiles.get(item) || makeTile(item));
    }
    scroller.replaceChildren(fragment);
    if (anchor && tiles.has(anchor) && oldTop !== undefined)
      scroller.scrollTop += tiles.get(anchor).getBoundingClientRect().top - oldTop;
    else scroller.scrollTop = 0;
    if (scroller.contains(focus)) focus.focus({preventScroll: true});
  }

  async function read(params, signal) {
    const query = new URLSearchParams({limit, ...params});
    const result = await api("/api/gallery/page?" + query, {signal, cache: "no-store"});
    signal.throwIfAborted();
    return result;
  }

  async function extend(back) {
    if (pending || loading || !active() || changed || !(back ? hasBefore : hasAfter)) return pending;
    const {signal} = lifetime;
    const cursor = back ? {before: items[0].remote_asset_id} : {after: items.at(-1).remote_asset_id};
    pending = read({...cursor, revision}, signal).then(page => {
      if (signal.aborted) return;
      const anchor = firstVisible();
      if (back) {
        items = page.items.concat(items);
        hasBefore = page.has_before;
        if (items.length > 3 * limit) { items = items.slice(0, 3 * limit); hasAfter = true; }
      } else {
        items = items.concat(page.items);
        hasAfter = page.has_after;
        if (items.length > 3 * limit) { items = items.slice(-3 * limit); hasBefore = true; }
      }
      draw(anchor);
    }).catch(error => {
      if (signal.aborted) return;
      handleError(error);
      if (!changed && account) message("[[js:ui.gallery_error]]", "[[js:ui.retry]]");
    }).finally(() => { if (!signal.aborted) pending = null; });
    return pending;
  }

  async function move(asset, delta) {
    let index = items.indexOf(asset);
    if (index < 0) return null;
    if (!items[index + delta]) {
      await extend(delta < 0);
      index = items.indexOf(asset);
    }
    return index < 0 ? null : items[index + delta] || null;
  }

  function returnFocus(asset) {
    if (!active()) return;
    const tile = tiles.get(asset);
    tile?.focus({preventScroll: true});
    tile?.scrollIntoView({block: "nearest"});
    display();
  }

  function selectMonth() {
    if (items.length && !picker.disabled) picker.value = monthOf(firstVisible());
  }

  async function load(month = "", keepId = "") {
    if (!active()) return;
    lifetime.abort();
    lifetime = new AbortController();
    const {signal} = lifetime;
    pending = null;
    changed = false;
    loading = true;
    picker.disabled = true;
    message("[[js:ui.loading]]");
    try {
      const page = await read({month, anchor: keepId}, signal);
      if (signal.aborted) return;
      clearTiles();
      if (revision !== page.revision) media.reset(page.revision);
      revision = page.revision;
      verified = page.verified_at;
      items = page.items;
      hasBefore = page.has_before;
      hasAfter = page.has_after;
      draw();
      loading = false;
      message();
      status();
      if (!items.length) {
        picker.replaceChildren(new Option("[[js:ui.gallery]]", ""));
        return;
      }
      const anchor = items.find(item => item.remote_asset_id === keepId);
      if (anchor) tiles.get(anchor).scrollIntoView({block: "nearest"});
      if (hasBefore) extend(true);
      const months = await api("/api/gallery/months?" + new URLSearchParams({revision}), {signal});
      if (signal.aborted) return;
      picker.replaceChildren(...months.map(value => {
        if (value === "undated") return new Option("[[js:ui.gallery_undated]]", value);
        const d = new Date(value + "-01");
        const name = monthFormat.format(d);
        return new Option(name[0].toLocaleUpperCase(locale) + name.slice(1) + " " + yearFormat.format(d), value);
      }));
      picker.disabled = false;
      picker.value = monthOf(anchor || page.items[0]);
    } catch (error) {
      if (signal.aborted) return;
      loading = false;
      handleError(error);
      if (!changed && account) message("[[js:ui.gallery_error]]", "[[js:ui.retry]]");
    }
  }

  function onPage() {
    if (!active()) {
      suspend();
      if (!document.hidden) viewer.close();
    } else if (!revision && !loading) load();
    else display();
  }

  function syncView(upload) {
    ui("library-view").hidden = upload;
    ui("copy-settings").hidden = !upload && grid;
    ui("new-download").hidden = upload || grid;
    panel.hidden = upload || !grid;
    for (const button of ui("library-view").children) {
      const selected = button.dataset.view === (grid ? "grid" : "list");
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", String(selected));
    }
    onPage();
  }

  function synced(stamp) {
    if (revision && revision === stamp) return;
    if (!revision) {
      if (active()) load();
    } else {
      changed = true;
      message("[[js:ui.gallery_changed]]", "[[js:ui.gallery_show]]");
    }
  }

  function reloadPage() {
    const current = firstVisible();
    load(current ? monthOf(current) : "", current?.remote_asset_id);
  }

  async function showAsset(id) {
    const owner = account;
    if (!owner || !id) return;
    openPage("new");
    ui("dir-seg").querySelector('[data-dir="download"]').click();
    if (!grid) ui("library-view").querySelector('[data-view="grid"]').click();
    await load("", id);
    if (owner !== account || !active() || changed) return;
    const target = items.find(item => item.remote_asset_id === id);
    if (!target) return toast("[[js:ui.gallery_changed]]");
    suspend();
    viewer.open(target);
  }

  ui("library-view").addEventListener("click", event => {
    const choice = event.target.closest("button");
    if (!choice || choice.classList.contains("active")) return;
    grid = choice.dataset.view === "grid";
    localStorage.setItem("lllarge_library_view", choice.dataset.view);
    copyError(null);
    syncView(false);
    if (!grid) refreshRemoteBrowser();
  });
  picker.addEventListener("change", () => load(picker.value));
  reload.addEventListener("click", reloadPage);
  refresh.addEventListener("click", () => {
    if (refresh.disabled) return;
    ui("storage-refresh").click();
  });
  scroller.addEventListener("scroll", () => {
    clearTimeout(debounce);
    debounce = setTimeout(() => {
      debounce = null;
      if (!active() || viewer.active) return;
      selectMonth();
      display();
      if (scroller.scrollTop < scroller.clientHeight / 2 && hasBefore) extend(true);
      else if (scroller.scrollHeight - scroller.scrollTop < scroller.clientHeight * 1.5) extend(false);
    }, 90);
  }, {passive: true});
  scroller.addEventListener("keydown", async event => {
    const tile = event.target.closest(".gallery-tile");
    if (!tile || !event.key.startsWith("Arrow")) return;
    const columns = getComputedStyle(tile.parentElement).gridTemplateColumns.split(" ").length;
    const step = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -columns, ArrowDown: columns}[event.key];
    if (!step) return;
    event.preventDefault();
    const item = await move(tile.asset, step);
    if (item && active() && !viewer.active) returnFocus(item);
  });
  document.addEventListener("visibilitychange", onPage);
  window.addEventListener("pagehide", reset);

  return {
    ...media, get items() { return items; }, get revision() { return revision; },
    get visible() { return !panel.hidden; },
    syncView, reset, expire, move, returnFocus, onPage, status, synced, showAsset,
    onAccount(next) {
      if (next !== account) { reset(); account = next; onPage(); }
    },
  };
})();
