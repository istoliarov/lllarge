// Exercise the published script without a browser or network access.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const script = new vm.Script(fs.readFileSync(require.resolve("../docs/assets/language.js"), "utf8"));
const root = "https://example.org/lllarge/";

function visit(path, { saved, blocked, locale = "en-US", scroll = 0 } = {}) {
  const location = new URL(path, root);
  const result = {};
  location.replace = url => { result.redirect = url; };
  const guide = path.startsWith("guide/");
  const links = ["ru", "en"].map(lang => ({
    lang,
    href: new URL(guide ? "guide/" + lang + "/" : lang === "ru" ? "ru/" : "", root).href,
    hasAttribute(name) {
      return name === "aria-current" && new URL(this.href).pathname === location.pathname;
    },
    addEventListener(event, callback) { this[event] = callback; },
  }));
  const anchors = guide ? ["start", "upload", "download"].map((id, i) => ({
    id, getBoundingClientRect: () => ({ top: 300 + i * 600 - scroll }),
  })) : [];
  script.runInNewContext({
    URL, location, navigator: { language: locale }, scrollY: scroll, innerHeight: 700,
    localStorage: {
      getItem() { if (blocked) throw Error(); return saved; },
      setItem(key, value) { if (blocked) throw Error(); result.preference = value; },
    },
    document: {
      referrer: "", currentScript: { src: root + "assets/language.js" },
      documentElement: { scrollHeight: 1900 },
      addEventListener(event, callback) { if (event === "DOMContentLoaded") callback(); },
      querySelector: () => ({ getBoundingClientRect: () => ({ bottom: 80 }) }),
      querySelectorAll: selector => selector === ".languages a" ? links : anchors,
    },
  });
  result.click = lang => {
    const link = links.find(item => item.lang === lang);
    let prevented = false;
    link.click({ preventDefault() { prevented = true; } });
    return prevented ? null : link.href;
  };
  return result;
}

assert.equal(visit("", { locale: "ru-RU" }).redirect, root + "ru/");
assert.equal(visit("", { locale: "ru-RU", saved: "en" }).redirect, undefined);
assert.equal(visit("", { saved: "ru" }).redirect, root + "ru/");
assert.equal(visit("guide/en/#upload", { saved: "ru" }).redirect, undefined);
assert.equal(visit("ru/", { blocked: true }).click("en"), root + "?lang=en");
assert.equal(visit("?lang=en", { blocked: true, locale: "ru" }).redirect, undefined);
const guide = visit("guide/en/#start", { scroll: 840 });
assert.equal(guide.click("en"), null);
assert.equal(guide.click("ru"), root + "guide/ru/#upload");
assert.equal(guide.preference, "ru");
assert.equal(visit("guide/ru/#download", { scroll: 1200 }).click("en"), root + "guide/en/#download");
assert.equal(visit("guide/ru/").click("en"), root + "guide/en/");
