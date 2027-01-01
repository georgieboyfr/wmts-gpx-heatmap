"use strict";

// Parcours proposés : boucle découverte (le plus de chemins jamais pris), ou parcours en forme de
// dessin : départ sur la carte, forme (modèle ou main levée), distance ;
// le serveur cherche les boucles réelles qui la dessinent le mieux (voir gpsart.py).

const ROUTE_COLOR = "#ff2e63", KNOWN_COLOR = "#8a94a6";
const STREETS = '<a href="https://openfreemap.org">OpenFreeMap</a> <a href="https://www.openmaptiles.org/">&copy; OpenMapTiles</a>';

function createRoutes(map, { base, T, config, forgotten, message, changed }) {
  const el = (id) => document.getElementById(id);
  const routes = { active: false };
  if (!config) return routes;
  const R = T.routes;
  let mode = "discover", since = 0, shape = Object.keys(config.shapes)[0], strokes = [], closed = { draw: true, text: false }, job = null, poll = 0, result = null;
  let marker = null, arrival = null, line = null, outline = null;

  // ---------- formulaire ----------

  el("route-open").textContent = R.open;
  el("route-open").hidden = false;
  for (const node of document.querySelectorAll("[data-t]")) node.textContent = R[node.dataset.t];
  el("route-close").setAttribute("aria-label", R.close);
  el("route-km").min = config.km[0];
  el("route-km").max = config.km[1];
  el("route-km").value = 10;
  config.prefer.forEach((p) => el("route-prefer").append(new Option(R.prefer[p], p)));

  el("route-since").append(new Option(R.never, ""), ...forgotten.map((n) => new Option(R.since(n), n)));

  const icon = (points) => `<svg viewBox="-1.2 -1.2 2.4 2.4" aria-hidden="true"><path d="M${points.map(([x, y]) => `${x} ${-y}`).join("L")}Z"/></svg>`;
  const pencil = [[-1, -1], [-.85, -.45], [.55, .95], [.95, .55], [-.45, -.85]];
  const letters = [[-1, -.8], [-.45, .8], [.1, -.8], [-.17, 0], [-.73, 0], [-.17, 0], [.1, -.8], [.4, -.8], [.4, .8], [.9, .55], [.9, .2], [.4, .05], [1, -.2], [1, -.6], [.4, -.8], [.1, -.8], [-.45, .8]];
  for (const [id, points] of [["text", letters], ["draw", pencil], ...Object.entries(config.shapes)]) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "shape";
    b.dataset.shape = id;
    b.innerHTML = icon(points);
    b.append(R.shapes[id]);
    b.addEventListener("click", () => { shape = id; render(); });
    el("route-shapes").append(b);
  }

  // texte et main levée : la forme n'est pas forcément une boucle
  const discover = () => mode === "discover";
  const free = () => shape === "draw" || shape === "text";
  const loop = () => !free() || closed[shape];
  const typed = () => [...el("route-text").value.replace(/<3/g, "♥").replace(/\s|\ufe0f/g, "")];

  function ready() {
    if (discover()) return true;
    if (shape === "text") return typed().length >= 1 && typed().length <= config.chars;
    return shape !== "draw" || strokes.flat().length > 2;
  }

  function render() {
    const running = !!job && job.status === "running";
    el("route-setup").hidden = running || !!result;
    el("route-busy").hidden = !running;
    el("route-results").hidden = running || !result;
    for (const b of el("route-modes").children) b.setAttribute("aria-pressed", b.dataset.mode === mode);
    el("route-intro").hidden = !discover();
    el("route-since-row").hidden = !discover() || !forgotten.length;
    el("route-shapes").hidden = el("route-prefer-row").hidden = discover();
    for (const b of el("route-shapes").children) b.setAttribute("aria-pressed", b.dataset.shape === shape);
    el("route-pad-box").hidden = discover() || shape !== "draw";
    el("route-text-box").hidden = discover() || shape !== "text";
    el("route-ends").hidden = discover() || !free();
    for (const b of el("route-ends").children) b.setAttribute("aria-pressed", (b.dataset.closed === "1") === loop());
    el("route-text-hint").textContent = R.textHint(3 * Math.max(1, Math.min(config.chars, typed().length)));
    el("route-undo").disabled = el("route-clear").disabled = !strokes.length;
    if (!discover() && shape === "draw") drawPad();
    el("route-km-value").textContent = `${el("route-km").value} km`;
    el("route-search").disabled = !ready();
  }

  // ---------- main levée ----------

  // Plusieurs traits s'enchaînent, et un simple toucher ajoute un point : lever le doigt ne perd
  // rien. Le lissage s'applique à l'ensemble et se règle après coup.
  const pad = el("route-pad"), ctx = pad.getContext("2d");
  let drawing = false;

  function smoothed() {
    let p = strokes.flat();
    if (p.length < 3) return p;
    const loops = closed.draw;
    if (loops) p = [...p, p[0]];
    const at = [0];
    for (let i = 1; i < p.length; i++) at.push(at[i - 1] + Math.hypot(p[i][0] - p[i - 1][0], p[i][1] - p[i - 1][1]));
    const total = at[at.length - 1], level = Number(el("route-smooth").value), n = 180;
    if (!level || !total) return strokes.flat();
    const even = [];
    for (let k = 0, i = 1; k < n; k++) {
      const d = (total * k) / (loops ? n : n - 1);
      while (i < p.length - 1 && at[i] < d) i++;
      const f = (d - at[i - 1]) / (at[i] - at[i - 1] || 1);
      even.push([p[i - 1][0] + f * (p[i][0] - p[i - 1][0]), p[i - 1][1] + f * (p[i][1] - p[i - 1][1])]);
    }
    const reach = Math.ceil(level * 2.5);
    return even.map((_, k) => {
      // aller simple : la fenêtre rétrécit aux deux bouts, qui restent à leur place
      const r = loops ? reach : Math.min(reach, k, n - 1 - k);
      let x = 0, y = 0, sum = 0;
      for (let j = -r; j <= r; j++) {
        const w = Math.exp((-j * j) / (2 * level * level)), q = even[(k + j + n) % n];
        x += w * q[0]; y += w * q[1]; sum += w;
      }
      return [x / sum, y / sum];
    });
  }

  function trace(points, color, width) {
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.beginPath();
    points.forEach(([x, y]) => ctx.lineTo(x, y));
    if (points.length === 1) ctx.lineTo(points[0][0], points[0][1]);
    ctx.stroke();
  }
  function drawPad() {
    const size = pad.clientWidth || 280, dpr = Math.min(window.devicePixelRatio || 1, 2);
    pad.width = pad.height = size * dpr;
    ctx.setTransform(size * dpr, 0, 0, size * dpr, 0, 0);  // coordonnées de 0 à 1
    ctx.lineJoin = ctx.lineCap = "round";
    const raw = strokes.flat();
    if (!raw.length) return;
    trace(raw, "rgba(128, 140, 160, .55)", 0.008);
    const p = drawing ? raw : smoothed();
    if (!drawing && closed.draw && p.length > 2) {
      ctx.setLineDash(Number(el("route-smooth").value) ? [] : [0.02, 0.03]);  // la boucle se referme toute seule
      trace([p[p.length - 1], p[0]], ROUTE_COLOR, 0.014);
      ctx.setLineDash([]);
    }
    trace(p, ROUTE_COLOR, 0.014);
    if (!closed.draw) for (const [x, y] of [p[0], p[p.length - 1]]) trace([[x, y]], ROUTE_COLOR, 0.04);
  }
  function add(e) {
    const box = pad.getBoundingClientRect(), stroke = strokes[strokes.length - 1], last = stroke[stroke.length - 1];
    const clamp = (v) => Math.min(1, Math.max(0, v));
    const p = [clamp((e.clientX - box.left) / box.width), clamp((e.clientY - box.top) / box.height)];
    if (strokes.flat().length < 1500 && (!last || Math.hypot(p[0] - last[0], p[1] - last[1]) > 0.008)) stroke.push(p);
    drawPad();
  }
  function endStroke() {
    if (!drawing) return;
    drawing = false;
    render();
  }
  pad.addEventListener("pointerdown", (e) => { if (!e.isPrimary) return; drawing = true; strokes.push([]); pad.setPointerCapture(e.pointerId); add(e); });
  pad.addEventListener("pointermove", (e) => { if (drawing && e.isPrimary) add(e); });
  for (const type of ["pointerup", "pointercancel"]) pad.addEventListener(type, endStroke);
  el("route-undo").addEventListener("click", () => { strokes.pop(); render(); });
  el("route-clear").addEventListener("click", () => { strokes = []; render(); });
  el("route-smooth").addEventListener("input", drawPad);

  // ---------- texte ----------

  el("route-text").placeholder = R.textPlaceholder;
  el("route-text").addEventListener("input", render);
  el("route-heart").addEventListener("click", () => {
    const input = el("route-text");
    if (typed().length < config.chars) input.setRangeText("♥", input.selectionStart, input.selectionEnd, "end");
    input.focus();
    render();
  });
  for (const b of el("route-ends").children) b.addEventListener("click", () => { closed[shape] = b.dataset.closed === "1"; render(); });

  // ---------- départ ----------

  function visibleCenter() {
    const size = map.getSize();
    return map.containerPointToLatLng([size.x / 2, Math.max(60, (size.y - el("route").offsetHeight) / 2)]);
  }
  function setStart(latlng) {
    if (!marker) {
      marker = L.marker(latlng, { draggable: true, title: R.start, icon: L.divIcon({ className: "route-start", iconSize: [26, 26] }) }).addTo(map);
    } else marker.setLatLng(latlng);
  }
  map.on("click", (e) => { if (routes.active && !el("route-setup").hidden) setStart(e.latlng.wrap()); });
  el("route-here").hidden = !navigator.geolocation || !window.isSecureContext;
  el("route-here").addEventListener("click", () => {
    note(R.locating);
    navigator.geolocation.getCurrentPosition(({ coords }) => {
      note("");
      if (!routes.active) return;
      const here = L.latLng(coords.latitude, coords.longitude);
      setStart(here);
      const z = Math.max(map.getZoom(), 14);
      map.setView(map.unproject(map.project(here, z).add([0, el("route").offsetHeight / 2]), z), z);
    }, () => note(R.noPosition), { enableHighAccuracy: true, timeout: 12000 });
  });

  // ---------- recherche ----------

  function note(text) {
    el("route-note").textContent = text;
    el("route-note").hidden = !text;
  }

  async function call(path, options) {
    const r = await fetch(`${base}/map/routes${path}`, { cache: "no-store", ...options });
    const data = await r.json().catch(() => ({}));
    if (r.ok) return data;
    const error = new Error(r.status === 409 ? R.errors.busy : r.status === 400 && data.detail ? data.detail : R.errors.error);
    error.status = r.status;
    throw error;
  }

  async function start() {
    const at = marker.getLatLng();
    const body = { lat: at.lat, lon: at.lng, km: Number(el("route-km").value), prefer: el("route-prefer").value, name: shape === "text" ? typed().join("").toUpperCase() : R.shapes[shape === "draw" ? "drawing" : shape], closed: loop() };
    if (discover()) Object.assign(body, { discover: true, name: R.discoverName, since: Number(el("route-since").value) || null });
    else if (shape === "draw") body.drawing = smoothed().map(([x, y]) => [x, -y]);
    else if (shape === "text") body.text = typed().join("");
    else body.shape = shape;
    since = discover() ? Number(el("route-since").value) : 0;
    note("");
    clearRoute();
    try {
      job = { status: "running", step: "paths", progress: 0 };
      showProgress();
      render();
      job = await call("", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      if (!routes.active) return stop();
      follow(job.id, 0);
    } catch (e) {
      job = null;
      note(e.message);
      render();
    }
  }

  function follow(id, misses) {
    clearTimeout(poll);
    poll = setTimeout(async () => {
      let next;
      try {
        next = await call(`/${id}`);
      } catch (e) {
        if (!job || job.id !== id) return;
        if (e.status !== 404 && misses < 8) return follow(id, misses + 1);  // coupure passagère du réseau
        job = null;
        note(R.errors.error);
        return render();
      }
      if (!job || job.id !== id) return;  // fermée ou annulée entre-temps
      job = next;
      if (job.status === "running") { showProgress(); return follow(id, 0); }
      if (job.status === "done") show(job);
      else { note(job.status === "failed" ? R.errors[job.error] || R.errors.error : ""); job = null; }
      render();
    }, 700);
  }

  function showProgress() {
    el("route-step").textContent = R.steps[job.step] || "";
    el("route-progress").value = job.progress;
  }

  function stop() {
    clearTimeout(poll);
    if (job && job.status === "running" && job.id) call(`/${job.id}`, { method: "DELETE" }).catch(() => {});
    job = null;
  }

  // ---------- résultats ----------

  const number = (v, digits) => v.toLocaleString(document.documentElement.lang, { minimumFractionDigits: digits, maximumFractionDigits: digits });

  function show(done) {
    result = done;
    el("route-list").replaceChildren(...done.routes.map((r, i) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "choice";
      b.textContent = `${number(r.km, 1)} km${done.kind === "discover" ? ` · ${Math.round((100 * r.fresh_km) / r.km)} %` : ""}`;
      b.setAttribute("aria-label", `${i + 1} : ${b.textContent}`);
      b.addEventListener("click", () => pick(i));
      return b;
    }));
    render();
    pick(0);
  }

  function pick(i) {
    const r = result.routes[i];
    [...el("route-list").children].forEach((b, k) => b.setAttribute("aria-pressed", k === i));
    clearLines();
    const found = result.kind === "discover";
    if (!found) outline = L.polyline(r.outline, { color: "#7b8aa0", weight: 2, dashArray: "4 6", interactive: false }).addTo(map);
    line = L.layerGroup([
      L.polyline(r.path, { color: "#fff", weight: 8, opacity: 0.85, interactive: false, attribution: STREETS }),
      ...(found ? r.parts.map(([fresh, a, b]) => L.polyline(r.path.slice(a, b + 1), { color: fresh ? ROUTE_COLOR : KNOWN_COLOR, weight: 5, interactive: false }))
        : [L.polyline(r.path, { color: ROUTE_COLOR, weight: 5, interactive: false })]),
    ]).addTo(map);
    if (!result.closed) arrival = L.marker(r.path[r.path.length - 1], { title: R.arrival, interactive: false, icon: L.divIcon({ className: "route-arrival", iconSize: [22, 22] }) }).addTo(map);
    el("route-legend").hidden = !found;
    el("route-legend").querySelector("[data-t=legendNew]").textContent = since ? R.legendForgotten : R.legendNew;
    el("route-legend").querySelector("[data-t=legendKnown]").textContent = since ? R.legendRecent : R.legendKnown;
    el("route-detail").textContent = found ? (since ? R.freshSince : R.fresh)(number(r.fresh_km, 1), Math.round((100 * r.fresh_km) / r.km)) : R.gap(r.gap) + (result.closed ? "" : ` · ${R.finish(number(r.back / 1000, 1))}`) + (result.prefer === "unseen" ? ` · ${R.liked.unseen(Math.round(r.liked * 100))}` : "");
    el("route-gpx").href = `${base}/map/routes/${result.id}/${i + 1}.gpx`;
    map.fitBounds(L.latLngBounds(r.path).extend(L.latLngBounds(r.outline || r.path)), { paddingTopLeft: [24, 24], paddingBottomRight: [24, el("route").offsetHeight + 36] });
  }

  function clearLines() {
    for (const layer of [line, outline, arrival]) if (layer) map.removeLayer(layer);
    line = outline = arrival = null;
  }
  function clearRoute() { clearLines(); result = null; }

  // ---------- ouverture ----------

  function open() {
    routes.active = true;
    el("route").hidden = false;
    note("");
    render();
    if (!marker) setStart(visibleCenter());
    else marker.addTo(map);
    message("");
    map.closePopup();
    changed();
  }
  function close() {
    routes.active = false;
    stop();
    clearRoute();
    if (marker) map.removeLayer(marker);
    marker = null;
    el("route").hidden = true;
    changed();
  }
  el("route-open").addEventListener("click", open);
  el("route-close").addEventListener("click", close);
  for (const b of el("route-modes").children) b.addEventListener("click", () => { mode = b.dataset.mode; note(""); render(); });
  el("route-km").addEventListener("input", render);
  el("route-search").addEventListener("click", start);
  el("route-cancel").addEventListener("click", () => { stop(); render(); });
  el("route-back").addEventListener("click", () => { job = null; clearRoute(); render(); });
  return routes;
}
