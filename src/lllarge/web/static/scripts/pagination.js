function renderPages(id, {offset, limit, total}, go) {
  const el = document.getElementById(id);
  el.replaceChildren();
  if (total <= limit && !offset) return;
  function button(label, next, disabled) {
    const b = document.createElement("button");
    b.className = "m3-btn tonal sm";
    b.textContent = label;
    b.disabled = disabled;
    b.addEventListener("click", () => go(next));
    el.append(b);
  }
  button("[[js:ui.back]]", Math.max(0, offset - limit), !offset);
  el.append(`${Math.min(offset + 1, total)}–${Math.min(total, offset + limit)} [[js:ui.of]] ${total}`);
  button("[[js:ui.next]]", offset + limit, offset + limit >= total);
}
