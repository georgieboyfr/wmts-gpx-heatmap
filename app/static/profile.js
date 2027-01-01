"use strict";

// Profil d'altitude d'un parcours : [[km, m]…] en SVG. Les montées raides ressortent.
function drawProfile(box, points, label) {
  box.replaceChildren();
  if (!points || points.length < 2) return;
  const W = 340, H = 64, km = points[points.length - 1][0] || 1, heights = points.map((p) => p[1]);
  const low = Math.min(...heights), high = Math.max(...heights), span = Math.max(high - low, 40);  // un terrain plat reste plat
  const x = (v) => ((v / km) * W).toFixed(1), y = (v) => (H - 4 - ((v - low) / span) * (H - 12)).toFixed(1);
  const line = points.map(([a, b]) => `${x(a)} ${y(b)}`).join("L");
  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img"><path class="area" d="M0 ${H}L${line}L${W} ${H}Z"/><path class="line" d="M${line}"/></svg><div><span></span><span></span></div>`;
  box.querySelector("svg").setAttribute("aria-label", label);
  const [a, b] = box.querySelectorAll("span");
  a.textContent = `min ${low} m`;
  b.textContent = `max ${high} m`;
}
