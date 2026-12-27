"use strict";

// Parcours en forme de dessin : départ sur la carte, forme (modèle ou main levée), distance ;
// le serveur cherche les boucles réelles qui la dessinent le mieux (voir gpsart.py).

const ROUTE_COLOR = "#ff2e63";

function createRoutes(map, { base, T, config, message, changed }) {
  const el = (id) => document.getElementById(id);
  const routes = { active: false };
  if (!config) return routes;
  const R = T.routes;
  let shape = Object.keys(config.shapes)[0], strokes = [], job = null, poll = 0, result = null;
  let marker = null, line = null, outline = null;

  // ---------- formulaire ----------

  el("route-open").textContent = R.open;
  el("route-open").hidden = false;
  for (const node of document.querySelectorAll("[data-t]")) node.textContent = R[node.dataset.t];
  el("route-close").setAttribute("aria-label", R.close);
  el("route-km").min = config.km[0];
  el("route-km").max = config.km[1];
  el("route-km").value = 10;
  config.prefer.forEach((p) => el("route-prefer").append(new Option(R.prefer[p], p)));

  const icon = (points) => `<svg viewBox="-1.2 -1.2 2.4 2.4" aria-hidden="true"><path d="M${points.map(([x, y]) => `${x} ${-y}`).join("L")}Z"/></svg>`;
  const pencil = [[-1, -1], [-.85, -.45], [.55, .95], [.95, .55], [-.45, -.85]];
  for (const [id, points] of [...Object.entries(config.shapes), ["draw", pencil]]) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "shape";
    b.dataset.shape = id;
    b.innerHTML = icon(points);
    b.append(R.shapes[id]);
    b.addEventListener("click", () => { shape = id; render(); });
    el("route-shapes").append(b);
  }

  function render() {
    const running = !!job && job.status === "running";
    el("route-setup").hidden = running || !!result;
    el("route-busy").hidden = !running;
    el("route-results").hidden = running || !result;
    for (const b of el("route-shapes").children) b.setAttribute("aria-pressed", b.dataset.shape === shape);
    el("route-pad-box").hidden = shape !== "draw";
    if (shape === "draw") drawPad();
    el("route-km-value").textContent = `${el("route-km").value} km`;
    el("route-search").disabled = shape === "draw" && strokes.length < 8;
  }

  // ---------- main levée ----------

  const pad = el("route-pad"), ctx = pad.getContext("2d");
  let drawing = false;
  function drawPad() {
    const size = pad.clientWidth || 220, dpr = Math.min(window.devicePixelRatio || 1, 2);
    pad.width = pad.height = size * dpr;
    ctx.setTransform(size * dpr, 0, 0, size * dpr, 0, 0);  // coordonnées de 0 à 1
    ctx.lineJoin = ctx.lineCap = "round";
    ctx.strokeStyle = ROUTE_COLOR;
    if (!strokes.length) return;
    ctx.lineWidth = 0.018;
    ctx.beginPath();
    strokes.forEach(([x, y]) => ctx.lineTo(x, y));
    ctx.stroke();
    if (drawing) return;
    ctx.setLineDash([0.02, 0.03]);  // la boucle se referme toute seule
    ctx.beginPath();
    ctx.moveTo(...strokes[strokes.length - 1]);
    ctx.lineTo(...strokes[0]);
    ctx.stroke();
    ctx.setLineDash([]);
  }
  function add(e) {
    const box = pad.getBoundingClientRect(), last = strokes[strokes.length - 1];
    const clamp = (v) => Math.min(1, Math.max(0, v));
    const p = [clamp((e.clientX - box.left) / box.width), clamp((e.clientY - box.top) / box.height)];
    if (strokes.length < 1500 && (!last || Math.hypot(p[0] - last[0], p[1] - last[1]) > 0.008)) strokes.push(p);
    drawPad();
  }
  pad.addEventListener("pointerdown", (e) => { drawing = true; strokes = []; pad.setPointerCapture(e.pointerId); add(e); });
  pad.addEventListener("pointermove", (e) => { if (drawing) add(e); });
  for (const type of ["pointerup", "pointercancel"]) pad.addEventListener(type, () => { drawing = false; render(); });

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
    const body = { lat: at.lat, lon: at.lng, km: Number(el("route-km").value), prefer: el("route-prefer").value, name: R.shapes[shape === "draw" ? "drawing" : shape] };
    if (shape === "draw") body.drawing = strokes.map(([x, y]) => [x, -y]);
    else body.shape = shape;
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
      b.textContent = `${number(r.km, 1)} km`;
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
    outline = L.polyline(r.outline, { color: "#7b8aa0", weight: 2, dashArray: "4 6", interactive: false }).addTo(map);
    line = L.layerGroup([
      L.polyline(r.path, { color: "#fff", weight: 8, opacity: 0.85, interactive: false }),
      L.polyline(r.path, { color: ROUTE_COLOR, weight: 5, interactive: false }),
    ]).addTo(map);
    el("route-detail").textContent = R.gap(r.gap) + (result.prefer === "unseen" ? ` · ${R.liked.unseen(Math.round(r.liked * 100))}` : "");
    el("route-gpx").href = `${base}/map/routes/${result.id}/${i + 1}.gpx`;
    map.fitBounds(L.latLngBounds(r.path).extend(L.latLngBounds(r.outline)), { paddingTopLeft: [24, 24], paddingBottomRight: [24, el("route").offsetHeight + 36] });
  }

  function clearLines() {
    for (const layer of [line, outline]) if (layer) map.removeLayer(layer);
    line = outline = null;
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
  el("route-km").addEventListener("input", render);
  el("route-search").addEventListener("click", start);
  el("route-cancel").addEventListener("click", () => { stop(); render(); });
  el("route-back").addEventListener("click", () => { job = null; clearRoute(); render(); });
  return routes;
}
