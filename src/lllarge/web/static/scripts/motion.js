const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
const pageEntrance = [];
function finishEntrance() {
  for (const animation of pageEntrance.splice(0)) animation.cancel();
}
reduceMotion.addEventListener("change", finishEntrance);
document.addEventListener("visibilitychange", finishEntrance);

function animatePage(panel) {
  finishEntrance();
  if (!panel?.animate || reduceMotion.matches || document.hidden) return;
  const groups = Array.from(panel.children).filter(el => el.getClientRects().length).slice(0, 5);
  function enter(node, offset, opacity, duration, delay) {
    pageEntrance.push(node.animate([
      {transform: `translateY(${offset}px)`, opacity},
      {transform: "translateY(0)", opacity: 1},
    ], {duration, delay, easing: "cubic-bezier(.22,.61,.36,1)", fill: "backwards"}));
  }
  enter(document.getElementById("topbar-title"), 4, .45, 170, 0);
  groups.forEach((group, i) => enter(group, 9, .35, 230, 18 + i * 26));
}
