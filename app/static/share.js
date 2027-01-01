"use strict";

// Page d'un parcours partagé : ce parcours seulement, sans accès au reste de la carte.
(async () => {
  const fr = (navigator.language || "").toLowerCase().startsWith("fr"), base = location.pathname.replace(/\/$/, ""), $ = (id) => document.getElementById(id);
  const S = fr
    ? { climb: (m) => `${m} m D+`, trail: (p) => `${p} % de chemins`, gpx: "Télécharger le GPX", caution: "Vérifie le tracé avant de partir : certains passages peuvent être fermés." }
    : { climb: (m) => `${m} m climb`, trail: (p) => `${p}% trails`, gpx: "Download the GPX", caution: "Check the route before you go: some passages may be closed." };
  document.documentElement.lang = fr ? "fr" : "en";
  document.documentElement.classList.toggle("dark", matchMedia("(prefers-color-scheme: dark)").matches);
  $("gpx").textContent = S.gpx;
  $("gpx").href = `${base}/route.gpx`;
  $("caution").textContent = S.caution;
  const answer = await fetch(`${base}/route.json`);
  if (!answer.ok) throw new Error(answer.status);
  const r = await answer.json();
  $("name").textContent = document.title = r.name;
  $("about").textContent = [`${r.km.toLocaleString(fr ? "fr" : "en", { maximumFractionDigits: 1 })} km`, r.climb === undefined ? "" : S.climb(r.climb), r.trail === undefined ? "" : S.trail(Math.round(100 * r.trail))].filter(Boolean).join(" · ");
  drawProfile($("profile"), r.profile, r.name);
  const map = L.map("map");
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19, className: "basemap", attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>, <a href="https://openfreemap.org">OpenFreeMap</a> <a href="https://www.openmaptiles.org/">&copy; OpenMapTiles</a>' }).addTo(map);
  L.polyline(r.path, { color: "#fff", weight: 8, opacity: 0.85 }).addTo(map);
  L.polyline(r.path, { color: "#ff2e63", weight: 5 }).addTo(map);
  L.marker(r.path[0], { icon: L.divIcon({ className: "route-start", iconSize: [26, 26] }) }).addTo(map);
  map.fitBounds(r.path, { paddingTopLeft: [24, 24], paddingBottomRight: [24, document.querySelector(".route").offsetHeight + 24] });
})().catch(() => { document.getElementById("name").textContent = (navigator.language || "").startsWith("fr") ? "Parcours indisponible." : "Route unavailable."; });
