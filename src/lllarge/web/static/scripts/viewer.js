const viewer = (() => {
  const dialog = document.getElementById("viewer");
  const el = name => document.getElementById("viewer-" + name);
  const frame = el("frame"), preview = el("preview"), strip = el("strip");
  const video = el("video"), seek = el("seek"), quality = el("quality");
  const labels = {
    small: "[[js:ui.viewer_small]]", medium: "[[js:ui.viewer_medium]]", original: "[[js:ui.viewer_original]]",
  };
  const dateFormat = new Intl.DateTimeFormat("[[js:locale]]", {
    dateStyle: "long", timeStyle: "short", timeZone: "UTC",
  });
  let asset = null, request, photoURL, navigating = false;
  let variants = [], choice, stream, position = 0, seeking = false, suspendedQuality;

  function label(button, text) {
    button.title = text;
    button.setAttribute("aria-label", text);
  }

  function status(text = "", retry = false) {
    el("status").textContent = text;
    el("retry").hidden = !retry;
  }

  function popup(trigger, panel, open) {
    el(trigger).setAttribute("aria-expanded", String(open));
    el(panel).hidden = !open;
  }
  for (const [trigger, panel] of [["info", "details"], ["quality", "options"]]) {
    el(trigger).onclick = () => {
      popup(trigger, panel, el(panel).hidden);
      if (!el(panel).hidden) el(panel).querySelector('[aria-pressed="true"]')?.focus();
    };
    dialog.addEventListener("click", event => {
      if (!el(trigger).contains(event.target) && !el(panel).contains(event.target)) {
        popup(trigger, panel, false);
      }
    });
  }

  function stopStream() {
    stream?.abort();
    stream = null;
    seeking = false;
    if (video.hasAttribute("src")) {
      video.pause();
      video.removeAttribute("src");
      video.load();
    }
    video.hidden = true;
    preview.hidden = !preview.hasAttribute("src");
    el("start").hidden = !choice;
    label(el("play"), "[[js:ui.viewer_play]]");
    el("play-icon").setAttribute("d", "M6 3v18l15-9z");
  }

  function release() {
    request?.abort();
    request = null;
    navigating = false;
    popup("info", "details", false);
    popup("quality", "options", false);
    strip.replaceChildren();
    el("options").replaceChildren();
    variants = [];
    choice = null;
    preview.removeAttribute("src");
    if (photoURL) URL.revokeObjectURL(photoURL);
    photoURL = null;
    stopStream();
    status();
  }

  function close() {
    if (!asset) return;
    const last = asset;
    asset = null;
    release();
    if (document.fullscreenElement === frame) document.exitFullscreen().catch(() => {});
    dialog.close();
    for (const name of ["name", "meta", "details"]) el(name).textContent = "";
    preview.alt = "";
    gallery.returnFocus(last);
  }

  async function move(delta) {
    if (navigating || !request) return;
    const {signal} = request;
    navigating = true;
    try {
      const next = await gallery.move(asset, delta);
      if (next && !signal.aborted) open(next);
    } catch {
      if (!signal.aborted) status("[[js:ui.files_failed]]");
    } finally {
      if (!signal.aborted) navigating = false;
    }
  }

  function filmstrip(signal, thumb, thumbnail) {
    const items = gallery.items;
    const index = items.indexOf(asset);
    const count = Math.min(frame.clientWidth && frame.clientWidth < 540 ? 5 : 12, items.length);
    const start = Math.min(items.length - count, Math.max(0, index - Math.floor(count / 2)));
    for (const item of items.slice(start, start + count)) {
      const button = document.createElement("button");
      label(button, item.filename);
      if (item === asset) button.setAttribute("aria-current", "true");
      if (item.media_type === "video") button.dataset.video = "";
      button.onclick = () => open(item);
      // The selected thumbnail doubles as the immediate preview. Reuse its
      // request and decoded image, including when the grid had a cache miss.
      const image = item === asset ? thumb : new Image();
      image.alt = "";
      image.decoding = "async";
      button.append(image);
      strip.append(button);
      const ready = item === asset ? thumbnail : gallery.thumbnail(item, image, signal);
      ready.then(ok => {
        if (!ok && !signal.aborted) button.textContent = item.filename;
      }).catch(() => {
        if (!signal.aborted) button.textContent = item.filename;
      });
    }
  }

  async function showPreview(item, signal) {
    // Never let a late thumbnail overwrite the larger image or another item's preview.
    const thumb = new Image();
    const thumbnail = gallery.thumbnail(item, thumb, signal);
    const small = thumbnail.then(ok => {
      if (!ok || signal.aborted || (photoURL && preview.src === photoURL)) return;
      preview.src = thumb.src;
      preview.hidden = !video.hidden;
      if (item.media_type !== "video") status();
    }).catch(() => {});
    if (item.media_type === "video") return;
    filmstrip(signal, thumb, thumbnail);
    try {
      const blob = await gallery.large(item, signal);
      if (signal.aborted || !blob) return;
      photoURL = URL.createObjectURL(blob);
      const image = new Image();
      image.src = photoURL;
      await image.decode();
      if (signal.aborted) return;
      preview.src = photoURL;
      preview.hidden = false;
      status();
    } catch {
      if (signal.aborted) return;
      if (photoURL) URL.revokeObjectURL(photoURL);
      photoURL = null;
    } finally {
      await small;
      if (!signal.aborted && preview.hidden) status("[[js:ui.viewer_no_image]]", true);
    }
  }

  function clock(seconds) {
    const n = Math.floor(seconds);
    const units = [Math.floor(n / 60) % 60, n % 60];
    if (n >= 3600) units.unshift(Math.floor(n / 3600));
    return units.map(v => String(v).padStart(2, "0")).join(":");
  }

  function timeline() {
    const loaded = stream && Number.isFinite(video.duration);
    const duration = loaded ? video.duration : asset?.duration_seconds || 0;
    if (loaded && !seeking) position = video.currentTime;
    seek.disabled = !loaded || !duration;
    seek.max = duration || 1;
    if (!seeking) seek.value = position;
    const text = clock(+seek.value) + " / " + (duration ? clock(duration) : "–:––");
    el("time").textContent = text;
    seek.setAttribute("aria-valuetext", text);
    const ranges = video.buffered;
    let buffered = +seek.value;
    for (let i = 0; loaded && i < ranges.length; i++) {
      if (ranges.start(i) <= buffered) buffered = Math.max(buffered, ranges.end(i));
    }
    seek.style.setProperty("--played", 100 * +seek.value / seek.max + "%");
    seek.style.setProperty("--buffer", 100 * buffered / seek.max + "%");
  }

  function failure() {
    stopStream();
    el("start").hidden = true;
    status("[[js:ui.viewer_no_video]]", true);
  }

  async function play() {
    if (!choice || document.hidden) return;
    if (stream) {
      if (!video.paused) video.pause();
      else if (video.hasAttribute("src")) {
        const {signal} = stream;
        video.play().catch(error => {
          if (error.name !== "AbortError" && !signal.aborted) failure();
        });
      }
      return;
    }
    stream = new AbortController();
    const {signal} = stream;
    el("start").hidden = true;
    status("[[js:ui.loading]]");
    try {
      const source = await gallery.videoSource(asset, choice, signal);
      if (signal.aborted) return;
      const resumeAt = position;
      video.addEventListener("loadedmetadata", () => {
        if (resumeAt > 0) video.currentTime = Math.min(resumeAt, video.duration);
        timeline();
      }, {once: true, signal});
      video.addEventListener("error", failure, {signal});
      video.addEventListener("waiting", () => status("[[js:ui.loading]]"), {signal});
      video.addEventListener("seeked", () => { if (video.paused) status(); }, {signal});
      video.addEventListener("playing", () => {
        preview.hidden = true;
        video.hidden = false;
        status();
      }, {signal});
      for (const event of ["progress", "timeupdate"]) {
        video.addEventListener(event, timeline, {signal});
      }
      for (const event of ["play", "pause"]) {
        video.addEventListener(event, () => {
          label(el("play"), video.paused ? "[[js:ui.viewer_play]]" : "[[js:ui.pause]]");
          el("play-icon").setAttribute("d", video.paused ? "M6 3v18l15-9z" : "M5 3h5v18H5zM14 3h5v18h-5z");
        }, {signal});
      }
      video.src = source;
      await video.play();
    } catch (error) {
      if (!signal.aborted && error.name !== "AbortError") failure();
    }
  }

  function select(option) {
    const resume = stream && !video.paused;
    if (stream) position = video.currentTime;
    choice = option;
    stopStream();
    timeline();
    el("choice").textContent = labels[choice.quality];
    label(quality, "[[js:ui.viewer_quality]] · " + labels[choice.quality]);
    quality.disabled = variants.length < 2;
    el("play").disabled = false;
    const onlyOriginal = quality.disabled && choice.quality === "original";
    status(onlyOriginal ? "[[js:ui.viewer_only_original]] · " + fmtBytes(choice.size) : "");
    el("options").replaceChildren();
    for (const variant of variants) {
      const button = document.createElement("button");
      button.textContent = labels[variant.quality];
      button.setAttribute("aria-pressed", String(variant === choice));
      if (variant.quality === "original") {
        const size = document.createElement("small");
        size.textContent = fmtBytes(variant.size);
        button.append(size);
      }
      button.onclick = () => {
        popup("quality", "options", false);
        quality.focus();
        if (variant !== choice) select(variant);
      };
      el("options").append(button);
    }
    if (resume) play();
  }

  async function prepareVideo(signal, preferred) {
    el("play").disabled = true;
    quality.disabled = true;
    el("choice").textContent = "[[js:ui.viewer_quality]]";
    timeline();
    try {
      // Only metadata here. No media URL or video bytes until explicit playback.
      const available = await gallery.videoOptions(asset, signal);
      if (signal.aborted) return;
      const order = ["small", "medium", "original"];
      variants = order.map(key => available.find(v => v.quality === key)).filter(Boolean);
      if (!variants.length) return failure();
      select(variants.find(v => v.quality === preferred) ||
        variants.find(v => v.quality === "medium") || variants[0]);
    } catch {
      if (!signal.aborted) failure();
    }
  }

  function open(item, resumeAt = 0, preferred = null) {
    release();
    asset = item;
    position = resumeAt;
    const movie = item.media_type === "video";
    if (!movie && document.fullscreenElement === frame) document.exitFullscreen().catch(() => {});
    const when = item.created_at ? new Date(item.created_at) : null;
    const date = when && Number.isFinite(when.getTime()) ? dateFormat.format(when) : "";
    const type = movie ? "[[js:ui.viewer_video]]" : item.is_live_photo ? "Live Photo" : "[[js:ui.photo]]";
    el("name").textContent = item.filename;
    el("meta").textContent = [date, fmtBytes(item.size_bytes)].filter(Boolean).join("  ·  ");
    el("details").textContent = [item.filename, type, date, fmtBytes(item.size_bytes)].filter(Boolean).join("\n");
    el("live").hidden = !item.is_live_photo;
    el("controls").hidden = !movie;
    strip.hidden = movie;
    preview.alt = item.filename;
    if (!dialog.open) dialog.showModal();
    if (document.hidden) return;
    request = new AbortController();
    status("[[js:ui.loading]]");
    showPreview(item, request.signal);
    if (movie) prepareVideo(request.signal, preferred);
  }

  el("back").onclick = close;
  el("retry").onclick = () => open(asset, position, choice?.quality);
  el("previous").onclick = () => move(-1);
  el("next").onclick = () => move(1);
  el("play").onclick = el("start").onclick = video.onclick = play;
  el("mute").onclick = () => {
    video.muted = !video.muted;
    label(el("mute"), video.muted ? "[[js:ui.viewer_unmute]]" : "[[js:ui.viewer_mute]]");
    el("sound").setAttribute("d", video.muted ? "m16 9 6 6m0-6-6 6" : "M16 8q4 4 0 8m3-11q7 7 0 14");
  };
  seek.oninput = () => { seeking = true; timeline(); };
  seek.onchange = () => {
    seeking = false;
    if (!seek.disabled) video.currentTime = +seek.value;
  };
  el("full").hidden = !document.fullscreenEnabled;
  el("full").onclick = () => {
    const action = document.fullscreenElement ? document.exitFullscreen() : frame.requestFullscreen();
    action.catch(() => {});
  };
  document.addEventListener("fullscreenchange", () => {
    label(el("full"), document.fullscreenElement ? "[[js:ui.viewer_exit_fullscreen]]" : "[[js:ui.viewer_fullscreen]]");
  });
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    if (!el("options").hidden) {
      popup("quality", "options", false);
      quality.focus();
    } else if (!el("details").hidden) {
      popup("info", "details", false);
    } else close();
  });
  dialog.addEventListener("keydown", event => {
    if (event.target === seek || event.altKey || event.ctrlKey || event.metaKey) return;
    if (!el("options").hidden && event.key.startsWith("Arrow")) {
      const buttons = Array.from(el("options").children);
      const step = ["ArrowUp", "ArrowLeft"].includes(event.key) ? -1 : 1;
      event.preventDefault();
      buttons[(buttons.indexOf(event.target) + step + buttons.length) % buttons.length].focus();
      return;
    }
    if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      event.preventDefault();
      move(event.key === "ArrowLeft" ? -1 : 1);
    } else if (event.key === " " && choice && !event.repeat &&
        (event.target === el("back") || event.target === dialog || event.target === video)) {
      event.preventDefault();
      play();
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (!asset) return;
    if (document.hidden) {
      if (stream) position = video.currentTime;
      suspendedQuality = choice?.quality;
      release();
    } else open(asset, position, suspendedQuality);
  });
  return {open, close, get active() { return !!asset; }};
})();
