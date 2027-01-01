"use strict";

// Toucher la carte : combien de sorties sont passées là, et quand (voir HeatmapEngine.passes).

function createPasses(map, { base, T, lang, busy }) {
  const P = T.passes;
  const MIN_ZOOM = 12;  // de plus loin, un doigt couvre tout un quartier
  let asked = 0;
  const day = (iso) => new Date(`${iso}T12:00:00Z`).toLocaleDateString(lang, { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
  // « il y a 3 ans » : années pleines depuis le dernier passage
  const ago = (iso) => {
    const n = Math.floor((Date.now() - new Date(iso)) / (365.25 * 86400000));
    return n >= 1 ? ` (${P.ago(n)})` : "";
  };
  const line = (cls, text) => {
    const el = document.createElement("div");
    el.className = cls;
    el.textContent = text;
    return el;
  };

  let shown = null;
  function clear() { if (shown) map.removeLayer(shown); shown = null; }
  map.on("popupclose", clear);

  // liste des sorties passées ici ; en toucher une affiche son tracé
  function list(d, popup, back) {
    const box = document.createElement("div"), rows = document.createElement("div"), home = document.createElement("button");
    home.type = "button";
    home.textContent = `‹ ${P.back}`;
    home.addEventListener("click", (e) => { e.stopPropagation(); clear(); popup.setContent(back); });
    rows.className = "passes-list";
    for (const item of d.items) {
      const b = document.createElement("button");
      b.type = "button";
      b.append(line("", item.date ? day(item.date) : "?"), line("passes-muted", [T[item.sport] || "", item.km ? `${item.km.toLocaleString(lang)} km` : ""].filter(Boolean).join(" · ")));
      b.addEventListener("click", async (e) => {
        e.stopPropagation();
        try {
          const r = await fetch(`${base}/map/track/${item.id}.json`);
          if (!r.ok || !popup.isOpen()) return;
          const { lines } = await r.json();
          clear();
          shown = L.layerGroup([L.polyline(lines, { color: "#fff", weight: 7, opacity: 0.85, interactive: false }), L.polyline(lines, { color: "#ff2e63", weight: 4, interactive: false })]).addTo(map);
          for (const other of rows.children) other.setAttribute("aria-pressed", other === b);
        } catch (err) { /* réseau coupé : toucher à nouveau */ }
      });
      rows.append(b);
    }
    box.append(home, rows);
    return box;
  }

  function content(d, popup) {
    const box = document.createElement("div");
    box.append(line("passes-count", d.count ? P.count(d.count) : P.never));
    if (!d.count) return box;
    if (d.first && d.first !== d.last) box.append(line("", P.first(day(d.first))), line("", P.last(day(d.last)) + ago(d.last)));
    else if (d.first) box.append(line("", P.only(day(d.first)) + ago(d.first)));
    const sports = Object.entries(d.sports);
    if (sports.length) box.append(line("passes-muted", sports.map(([s, n]) => `${T[s] || s} ${n}`).join(" · ")));
    if (d.years.length > 1) {
      const chart = document.createElement("div"), most = Math.max(...d.years.map(([, n]) => n)), by = new Map(d.years);
      chart.className = "passes-years";
      for (let y = d.years[0][0]; y <= d.years[d.years.length - 1][0]; y++) {
        const n = by.get(y) || 0, bar = document.createElement("span"), fill = document.createElement("i");
        bar.title = `${y} : ${n}`;
        fill.style.height = `${Math.round((34 * n) / most)}px`;
        bar.append(n || "", fill, String(y).slice(2));
        chart.append(bar);
      }
      box.append(chart);
    }
    if (d.items.length) {
      const all = document.createElement("button");
      all.type = "button";
      all.className = "passes-all";
      all.textContent = P.all;
      all.addEventListener("click", (e) => { e.stopPropagation(); popup.setContent(list(d, popup, box)); });
      box.append(all);
    }
    return box;
  }

  map.on("click", async (e) => {
    if (busy() || map.getZoom() < MIN_ZOOM) return;
    const at = e.latlng.wrap(), id = ++asked;
    // la largeur d'un doigt, sans confondre deux rues voisines
    const meters = (40075016.7 * Math.cos((at.lat * Math.PI) / 180)) / 2 ** (map.getZoom() + 8);
    const radius = Math.min(60, Math.max(15, 12 * meters));
    try {
      const r = await fetch(`${base}/map/passes?lat=${at.lat.toFixed(6)}&lon=${at.lng.toFixed(6)}&radius=${radius.toFixed(0)}`);
      if (!r.ok || id !== asked || busy()) return;
      const popup = L.popup({ className: "passes", maxWidth: 260, autoPanPadding: [20, 70] }).setLatLng(e.latlng);
      popup.setContent(content(await r.json(), popup)).openOn(map);
    } catch (err) { /* réseau coupé : toucher à nouveau */ }
  });
}
