function fmtBytes(b, units = ["[[js:ui.b]]", "[[js:ui.kb]]", "[[js:ui.mb]]", "[[js:ui.gb]]", "[[js:ui.tb]]"]) {
  if (!b) return "[[js:ui.zero_bytes]]";
  let i = 0, v = b;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return v.toFixed(i >= 3 ? 2 : 1).replace(".", "[[js:ui.decimal]]") + " " + units[i];
}

function fmtRate(bps) {
  return fmtBytes(bps, ["[[js:ui.b]]", "[[js:ui.kib]]", "[[js:ui.mib]]", "[[js:ui.gib]]", "[[js:ui.tib]]"]) + "[[js:ui.per_second]]";
}

function escapeHtml(value) {
  return String(value).replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

const jdPlurals = new Intl.PluralRules("[[js:locale]]");
function jdPlural(n) {
  const form = jdPlurals.select(n);
  return form === "other" ? "many" : form;
}
function jdFiles(n, genitive = false, grouped = false) {
  const plural = jdPlural(n);
  const word = genitive ? (plural === "one" ? "[[js:ui.file_gen_one]]" : "[[js:ui.file_many]]")
    : {one: "[[js:ui.file_one]]", few: "[[js:ui.file_few]]", many: "[[js:ui.file_many]]"}[plural];
  return `${grouped ? n.toLocaleString("[[js:locale]]") : n} ${word}`;
}

function formatTimeLeft(seconds) {
  if (seconds < 60) return "[[js:ui.less_than_a_minute]]";
  const totalMinutes = Math.round(seconds / 60);
  const hours = Math.floor(totalMinutes / 60), minutes = totalMinutes % 60;
  const parts = [];
  if (hours) {
    const unit = {one:"[[js:ui.hour_one]]", few:"[[js:ui.hour_few]]", many:"[[js:ui.hour_many]]"}[jdPlural(hours)];
    parts.push(`${hours} ${unit}`);
  }
  if (minutes) {
    const unit = {one:"[[js:ui.minute_one]]", few:"[[js:ui.minute_few]]", many:"[[js:ui.minute_many]]"}[jdPlural(minutes)];
    parts.push(`${minutes} ${unit}`);
  }
  return "[[js:ui.about]] " + parts.join(" ");
}
