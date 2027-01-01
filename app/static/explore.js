"use strict";

// Exploration : part des rues d'une commune déjà prises, carrés parcourus, affiche d'une année
// (voir explore.py).

function createExplore(map, { base, T, lang, streets, years, changed }) {
  const el = (id) => document.getElementById(id), X = T.explore, explore = { active: false };
  let view = streets ? "streets" : "squares", layer = null, job = null, timer = 0, turn = 0, town = null, squares = null, picture = "";
  const number = (v, digits = 0) => v.toLocaleString(lang, { minimumFractionDigits: digits, maximumFractionDigits: digits });
  const node = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    n.textContent = text || "";
    return n;
  };

  el("explore-open").textContent = X.open;
  el("explore-open").hidden = !years.length;
  el("explore-title").textContent = X.title;
  el("explore-close").setAttribute("aria-label", X.close);
  for (const b of el("explore-modes").children) {
    b.textContent = X[b.dataset.view];
    b.hidden = b.dataset.view === "streets" && !streets;
    b.addEventListener("click", () => { view = b.dataset.view; reset(); render(); });
  }
  years.forEach((y) => el("poster-year").append(new Option(y, y)));
  el("poster-year").setAttribute("aria-label", X.year);
  document.querySelector(".poster-dark span").textContent = X.dark;
  el("poster-file").textContent = X.posterFile;

  function note(text) {
    el("explore-note").textContent = text;
    el("explore-note").hidden = !text;
  }
  async function call(path, options) {
    const limit = new AbortController(), wait = setTimeout(() => limit.abort(), 15000);
    try {
      const r = await fetch(`${base}/map/${path}`, { cache: "no-store", signal: limit.signal, ...options });
      if (r.ok) return await r.json();
      const error = new Error(r.status === 409 ? X.errors.busy : X.errors.error);
      error.status = r.status;
      throw error;
    } finally { clearTimeout(wait); }
  }
  function clear() {
    if (layer) map.removeLayer(layer);
    layer = null;
  }
  // abandonne ce qui est en cours : toute réponse d'un tour précédent sera ignorée
  function reset() {
    turn++;
    clearTimeout(timer);
    if (job) call(`routes/${job}`, { method: "DELETE" }).catch(() => {});
    job = null;
    town = null;
    clear();
    note("");
    el("explore-progress").hidden = true;
    el("explore-result").replaceChildren();
    el("poster-image").hidden = el("poster-file").hidden = true;
  }

  function render() {
    for (const b of el("explore-modes").children) b.setAttribute("aria-pressed", b.dataset.view === view);
    el("explore-text").textContent = X[`${view}Text`];
    el("explore-text").hidden = !!town;
    el("explore-poster").hidden = view !== "poster";
    el("explore-go").hidden = view === "squares";
    el("explore-go").disabled = !!job;
    el("explore-go").textContent = view === "poster" ? X.posterGo : town ? X.again : X.streetsGo;
    if (view === "squares") showSquares();
  }

  // ---------- rues d'une commune ----------

  function center() {
    const size = map.getSize();
    return map.containerPointToLatLng([size.x / 2, Math.max(60, (size.y - el("explore").offsetHeight) / 2)]).wrap();
  }

  async function startStreets() {
    const at = center();
    reset();
    const mine = turn;
    el("explore-progress").hidden = false;
    el("explore-progress").value = 0;
    el("explore-text").hidden = false;
    el("explore-text").textContent = X.steps.town;
    el("explore-go").disabled = true;
    try {
      const started = await call("coverage", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ lat: at.lat, lon: at.lng }) });
      if (mine !== turn) return call(`routes/${started.id}`, { method: "DELETE" }).catch(() => {});
      job = started.id;
      follow(mine, 0);
    } catch (e) { fail(mine, e.status ? e.message : X.errors.error); }
  }
  function fail(mine, text) {
    if (mine !== turn) return;
    job = null;
    el("explore-progress").hidden = true;
    note(text);
    render();
  }
  function follow(mine, misses) {
    timer = setTimeout(async () => {
      let d;
      try { d = await call(`routes/${job}`); } catch (e) {
        if (mine !== turn) return;
        return e.status !== 404 && misses < 8 ? follow(mine, misses + 1) : fail(mine, X.errors.error);
      }
      if (mine !== turn) return;
      if (d.status === "running") {
        el("explore-text").textContent = X.steps[d.step] || X.running;
        el("explore-progress").value = d.progress;
        return follow(mine, 0);
      }
      if (d.status !== "done") return fail(mine, X.errors[d.error] || X.errors.error);
      job = null;
      el("explore-progress").hidden = true;
      town = d;
      showTown();
      render();
    }, 700);
  }

  function showTown() {
    const box = el("explore-result"), s = town.streets;
    box.append(node("p", "big", s ? `${number(s.percent, 1)} %` : "–"), node("p", "", X.streetsOf(town.town)));
    if (s) box.append(node("p", "hint", X.of(number(s.km, 1), number(s.total_km, 1))));
    if (town.trails) box.append(node("p", "hint", X.trails(number(town.trails.percent, 1), number(town.trails.km, 1), number(town.trails.total_km, 1))));
    if (town.years.length > 1) {
      const chart = node("div", "passes-years"), top = Math.max(1, ...town.years.map(([, p]) => p));
      chart.title = X.byYear;
      for (const [year, percent] of town.years.slice(-9)) {
        const bar = node("span"), fill = document.createElement("i");
        fill.style.height = `${Math.round((34 * percent) / top)}px`;
        bar.append(number(percent), fill, String(year).slice(2));
        chart.append(bar);
      }
      box.append(chart);
    }
    box.append(node("p", "hint", X.missing));
    clear();
    const lines = town.missing.map(([a, b, c, d]) => [[a / 1e5, b / 1e5], [c / 1e5, d / 1e5]]);
    layer = L.polyline(lines, { renderer: L.canvas({ padding: 0.3 }), attribution: '<a href="https://openfreemap.org">OpenFreeMap</a> <a href="https://www.openmaptiles.org/">&copy; OpenMapTiles</a>, <a href="https://geo.api.gouv.fr">API Géo</a>', color: "#ff9f1c", weight: 2, lineCap: "butt", opacity: 0.95, interactive: false }).addTo(map);
    const [south, west, north, east] = town.bounds;
    map.fitBounds([[south, west], [north, east]], { paddingTopLeft: [20, 20], paddingBottomRight: [20, el("explore").offsetHeight + 20] });
  }

  // ---------- carrés ----------

  async function showSquares() {
    const mine = turn;
    try {
      squares = await call("squares.json");
    } catch (e) { return fail(mine, X.errors.error); }
    if (mine !== turn || view !== "squares") return;
    const have = new Set(squares.tiles.map(([x, y]) => `${x}/${y}`)), best = squares.square;
    const grid = L.gridLayer({ tileSize: 256, zIndex: 300 });
    grid.createTile = ({ x, y, z }) => {
      const tile = document.createElement("canvas"), ctx = tile.getContext("2d");
      tile.width = tile.height = 256;
      const n = 2 ** (squares.zoom - z), step = 256 / n;  // carrés par tuile (moins d'un de près)
      const x0 = Math.floor(x * n), y0 = Math.floor(y * n), count = Math.max(1, Math.ceil(n));
      if (count > 64) return tile;
      for (let i = x0; i < x0 + count; i++) for (let j = y0; j < y0 + count; j++) {
        if (!have.has(`${i}/${j}`)) continue;
        const inBest = best && i >= best[0] && i < best[0] + best[2] && j >= best[1] && j < best[1] + best[2];
        const left = (i - x * n) * step, top = (j - y * n) * step;
        ctx.fillStyle = inBest ? "rgba(255, 46, 99, .32)" : "rgba(90, 162, 255, .28)";
        ctx.fillRect(left, top, step, step);
        if (step >= 12) { ctx.strokeStyle = "rgba(255, 255, 255, .35)"; ctx.strokeRect(left, top, step, step); }
      }
      return tile;
    };
    clear();
    layer = grid.addTo(map);
    const box = node("div", "figures");
    for (const [value, label] of [[number(squares.count), X.count], [best ? `${best[2]} × ${best[2]}` : "–", X.side], [number(squares.cluster), X.cluster]]) {
      const figure = node("div");
      figure.append(node("strong", "", value), node("span", "hint", label));
      box.append(figure);
    }
    el("explore-result").replaceChildren(box);
  }

  // ---------- affiche ----------

  function makePoster() {
    const size = map.getSize(), high = Math.max(120, size.y - el("explore").offsetHeight);
    const a = map.containerPointToLatLng([0, high]), b = map.containerPointToLatLng([size.x, 0]);
    const query = new URLSearchParams({ south: a.lat, west: Math.max(-180, a.lng), north: b.lat, east: Math.min(180, b.lng), dark: el("poster-dark").checked, lang });
    const address = `${base}/map/poster/${el("poster-year").value}.png?${query}`, image = el("poster-image"), mine = turn;
    note("");
    el("explore-go").disabled = true;
    picture = address;
    image.onload = () => {
      if (mine !== turn) return;
      image.hidden = el("poster-file").hidden = false;
      el("explore-go").disabled = false;
      el("poster-file").scrollIntoView({ block: "end", behavior: "smooth" });
    };
    image.onerror = () => { el("explore-go").disabled = false; if (mine === turn) note(X.errors.error); };
    image.src = `${address}&width=620`;
    el("poster-file").href = picture;
    el("poster-file").download = `heatmap-${el("poster-year").value}.png`;
  }

  el("explore-go").addEventListener("click", () => (view === "poster" ? makePoster() : startStreets()));
  el("explore-open").addEventListener("click", () => {
    explore.active = true;
    el("explore").hidden = false;
    map.closePopup();
    changed();
    render();
  });
  el("explore-close").addEventListener("click", () => {
    reset();
    explore.active = false;
    el("explore").hidden = true;
    changed();
  });
  return explore;
}
