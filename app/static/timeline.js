"use strict";

// Animation d'une année : les traces apparaissent jour après jour sur un canevas posé sur la
// carte. Celles des derniers jours sont vives, puis rejoignent la heatmap, où les passages
// répétés s'additionnent.

const YEAR_MS = 24000;  // durée d'une année à vitesse 1
const TRAIL_DAYS = 10;  // pendant lesquels une trace reste mise en avant
const SPEEDS = [1, 2, 4, 0.5];

function createPlayer(map, { base, T, lang, years, layer, sports, dark, message, changed }) {
  const el = (id) => document.getElementById(id);
  const cache = new Map();  // année -> données déjà téléchargées
  const player = { active: false, refresh };
  if (!years.length) return player;

  let data = null, tracks = [], day = 0, drawn = 0, playing = false, last = 0, speed = 0, request = 0, frame = 0;
  const canvas = document.createElement("canvas");
  canvas.className = "leaflet-zoom-hide";  // masqué pendant l'animation de zoom, redessiné ensuite
  canvas.style.pointerEvents = "none";
  const past = document.createElement("canvas");  // cumul des traces devenues anciennes
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  let origin = null, view = null;

  el("animate").textContent = T.animate;
  el("animate").hidden = false;
  years.forEach((y) => el("year").append(new Option(y, y)));
  for (const [id, text] of [["stop", T.stop], ["speed", T.speed], ["year", T.year], ["seek", T.seek]]) el(id).setAttribute("aria-label", text);
  el("speed").textContent = "×1";
  setPlaying(false);

  // ---------- données ----------

  function decode(track) {
    // projetées une fois au zoom 0 : une vue n'est plus qu'une échelle et un décalage
    const p = track.p, n = p.length / 2, xy = new Float64Array(p.length);
    let lat = 0, lon = 0, x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (let i = 0; i < n; i++) {
      lat += p[2 * i];
      lon += p[2 * i + 1];
      const s = Math.sin((lat / 1e5) * Math.PI / 180);
      const x = 256 * (0.5 + lon / 1e5 / 360), y = 256 * (0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI));
      xy[2 * i] = x;
      xy[2 * i + 1] = y;
      x0 = Math.min(x0, x); x1 = Math.max(x1, x); y0 = Math.min(y0, y); y1 = Math.max(y1, y);
    }
    return { d: track.d, s: track.s, xy, box: [x0, y0, x1, y1] };
  }

  async function load(year) {
    if (!cache.has(year)) {
      message(T.loading);
      const r = await fetch(`${base}/map/timeline/${year}.json`);
      if (!r.ok) throw new Error(r.status);
      const json = await r.json();
      cache.set(year, { ...json, tracks: json.tracks.map(decode) });
    }
    return cache.get(year);
  }

  async function open(year, autoplay) {
    const id = ++request;
    try {
      const loaded = await load(year);
      if (id !== request || !player.active) return;  // fermé ou autre année entre-temps
      data = loaded;
    } catch (e) {
      if (id === request) { close(); message(T.error); }
      return;
    }
    el("year").value = year;
    el("seek").max = data.days;
    filter();
    seek(1);
    setPlaying(autoplay && tracks.length > 0);
  }

  function filter() {
    const l = layer();
    const wanted = l && l.kind === "sport" ? sports(l.key) : null;
    tracks = wanted ? data.tracks.filter((t) => wanted.includes(t.s)) : data.tracks;
    message(tracks.length ? "" : T.noTracks);
  }

  // ---------- dessin ----------

  function colors() {
    return dark() ? { past: "rgba(70,150,255,.6)", recent: "255,190,70", blend: "lighter" }
      : { past: "rgba(20,80,200,.5)", recent: "225,60,10", blend: "source-over" };
  }

  function stroke(ctx, list, style, width) {
    ctx.strokeStyle = style;
    ctx.lineWidth = width;
    for (const t of list) {
      const [x0, y0, x1, y1] = t.box;
      if (x1 < view.x0 || x0 > view.x1 || y1 < view.y0 || y0 > view.y1) continue;
      ctx.beginPath();
      let px = NaN, py = NaN;
      for (let i = 0; i < t.xy.length; i += 2) {
        const x = (t.xy[i] - view.x0) * view.scale, y = (t.xy[i + 1] - view.y0) * view.scale;
        if (Math.abs(x - px) < 0.7 && Math.abs(y - py) < 0.7 && i < t.xy.length - 2) continue;
        if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y);
        px = x; py = y;
      }
      ctx.stroke();
    }
  }

  function prepare(c) {
    const { x, y } = map.getSize();
    c.width = Math.round(x * dpr);  // efface aussi
    c.height = Math.round(y * dpr);
    const ctx = c.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.lineJoin = ctx.lineCap = "round";
    return ctx;
  }

  // la carte a bougé (ou retour en arrière) : tout est à redessiner pour la nouvelle vue
  function reset() {
    if (!player.active) return;
    const size = map.getSize(), scale = 2 ** map.getZoom();
    origin = map.containerPointToLayerPoint([0, 0]);
    const corner = map.getPixelBounds().min;
    view = { scale, x0: corner.x / scale, y0: corner.y / scale, x1: (corner.x + size.x) / scale, y1: (corner.y + size.y) / scale };
    L.DomUtil.setPosition(canvas, origin);
    canvas.style.width = `${size.x}px`;
    canvas.style.height = `${size.y}px`;
    prepare(past);
    drawn = 0;
    draw();
  }

  function draw() {
    if (!data || !view) return;
    const c = colors(), width = Math.max(1.6, Math.min(3.5, map.getZoom() / 4.5));
    let n = drawn;
    while (n < tracks.length && tracks[n].d <= day - TRAIL_DAYS) n++;
    if (n > drawn) {
      const ctx = past.getContext("2d");
      ctx.globalCompositeOperation = c.blend;
      stroke(ctx, tracks.slice(drawn, n), c.past, width);
      drawn = n;
    }
    const ctx = prepare(canvas);
    ctx.save();
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.drawImage(past, 0, 0);
    ctx.restore();
    for (let i = drawn; i < tracks.length && tracks[i].d <= day; i++) {
      const age = Math.max(0, day - tracks[i].d) / TRAIL_DAYS;
      stroke(ctx, [tracks[i]], c.past, width);
      stroke(ctx, [tracks[i]], `rgba(${c.recent},${(0.95 * (1 - age)).toFixed(3)})`, width * (1.7 - 0.7 * age));
    }
  }

  // ---------- lecture ----------

  function seek(d) {
    const back = d < day;
    day = Math.min(d, data.days + TRAIL_DAYS);  // dépasse un peu : les dernières traces ont le temps de s'éteindre
    const shown = Math.max(1, Math.min(data.days, Math.floor(day)));
    el("seek").value = shown;
    const text = new Date(Date.UTC(data.year, 0, shown)).toLocaleDateString(lang === "fr" ? "fr-FR" : "en-GB",
      { day: "numeric", month: "long", timeZone: "UTC" });
    el("day").textContent = text;
    el("seek").setAttribute("aria-valuetext", text);
    if (back) reset(); else draw();
  }

  function setPlaying(on) {
    playing = on;
    el("play").textContent = on ? "❚❚" : "▶\uFE0E";
    el("play").setAttribute("aria-label", on ? T.pause : T.play);
    cancelAnimationFrame(frame);
    if (on) { last = performance.now(); frame = requestAnimationFrame(tick); }
  }

  function tick(now) {
    if (!playing) return;
    const elapsed = Math.min(now - last, 100);  // onglet resté en arrière-plan : pas de saut
    last = now;
    seek(day + elapsed * SPEEDS[speed] * data.days / YEAR_MS);
    if (day >= data.days + TRAIL_DAYS) return setPlaying(false);
    frame = requestAnimationFrame(tick);
  }

  // ---------- commandes ----------

  function start() {
    player.active = true;
    data = null;
    day = 0;
    el("animate").hidden = true;
    el("player").hidden = false;
    map.getPanes().overlayPane.append(canvas);
    map.on("moveend resize", reset);
    changed();
    reset();
    const l = layer();
    open(l && years.includes(l.key) ? l.key : years[0], true);
  }

  function close() {
    request++;
    setPlaying(false);
    player.active = false;
    canvas.remove();
    map.off("moveend resize", reset);
    el("player").hidden = true;
    el("animate").hidden = false;
    changed();
  }

  // la couche ou le fond ont changé dans le panneau
  function refresh(layerChanged) {
    if (!player.active || !data) return;
    const l = layer();
    if (layerChanged && l && years.includes(l.key) && l.key !== data.year) return open(l.key, playing);
    filter();
    reset();
  }

  el("animate").addEventListener("click", start);
  el("stop").addEventListener("click", close);
  el("year").addEventListener("change", (e) => open(Number(e.target.value), true));
  el("play").addEventListener("click", () => {
    if (!data) return;
    if (!playing && day >= data.days) seek(1);
    setPlaying(!playing);
  });
  el("speed").addEventListener("click", () => {
    speed = (speed + 1) % SPEEDS.length;
    el("speed").textContent = `×${SPEEDS[speed].toLocaleString(lang)}`;
  });
  el("seek").addEventListener("input", (e) => {
    if (!data) return;
    setPlaying(false);
    seek(Number(e.target.value));
  });
  return player;
}
