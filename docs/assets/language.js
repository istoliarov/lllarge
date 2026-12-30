(() => {
  "use strict";
  const key = "lllarge.site.language";
  const root = new URL("../", document.currentScript.src);
  const requested = new URL(location.href);

  // Keep shared links to either guide and the Russian homepage explicit.
  if (requested.pathname === root.pathname && !document.referrer.startsWith(root.href)) {
    let preferred;
    try { preferred = localStorage.getItem(key); } catch { /* Storage can be disabled. */ }
    const russian = preferred ? preferred === "ru" : /^ru(-|$)/i.test(navigator.language);
    if (russian && requested.searchParams.get("lang") !== "en") {
      requested.pathname += "ru/";
      location.replace(requested.href);
      return;
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const bar = document.querySelector("header");
    const anchors = [...document.querySelectorAll(".guide a[id]:not([href])")];

    function section() {
      const edge = bar.getBoundingClientRect().bottom + 40;
      let active = "";
      for (const anchor of anchors) {
        const y = anchor.getBoundingClientRect().top;
        if (y <= edge) active = anchor.id;
        // At the bottom of the page the last target may not reach the top.
        if ("#" + anchor.id === location.hash && y > edge && y < innerHeight &&
            innerHeight + scrollY >= document.documentElement.scrollHeight - 2) return anchor.id;
      }
      return active;
    }

    for (const link of document.querySelectorAll(".languages a")) {
      link.addEventListener("click", event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const url = new URL(link.href);
        try {
          localStorage.setItem(key, link.lang);
        } catch {
          if (url.pathname === root.pathname) url.searchParams.set("lang", "en");
        }
        if (link.hasAttribute("aria-current")) {
          event.preventDefault();
          return;
        }
        url.hash = section();
        link.href = url.href;
      });
    }
  });
})();
