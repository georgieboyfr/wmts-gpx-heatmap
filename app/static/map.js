"use strict";

// Page publique de la carte. Les adresses sont relatives à celle de la page : /map comme
// /t/<jeton>/map chargent donc leurs tuiles avec le bon préfixe.
const base = location.pathname.replace(/\/map\/?$/, "");
const $ = (id) => document.getElementById(id);

function lang() {
  try {
    const saved = localStorage.getItem("admin-lang");
    if (saved === "fr" || saved === "en") return saved;
  } catch (e) { /* stockage indisponible */ }
  return (navigator.language || "").toLowerCase().startsWith("fr") ? "fr" : "en";
}
const LANG = lang();
const T = {
  fr: { layer: "Couche", dark: "Fond sombre", all: "Toutes les années", current: "Année en cours", new: "Nouveaux chemins",
    overlay: "Nouveaux chemins de l'année", stravaOverlay: "Heatmap Strava", stravaOff: "Masquée", strava: "Tout Strava", "strava-unseen": "Jamais parcouru", "strava-unseen-all": "Jamais parcouru + rues calmes",
    locate: "Centrer sur ma position", locateDenied: "Position refusée : autorise-la pour ce site dans le navigateur.", locateFailed: "Position introuvable pour l'instant.",
    forgotten: "Chemins oubliés",
    passes: { ago: (n) => (n > 1 ? `il y a ${n} ans` : "il y a 1 an"), count: (n) => (n > 1 ? `${n} sorties ici` : "1 sortie ici"), never: "Aucune de tes sorties ici", first: (d) => `Première : ${d}`, last: (d) => `Dernière : ${d}`, only: (d) => `Le ${d}` },
    filters: "Affichage", showFilters: "Afficher les réglages", hideFilters: "Masquer les réglages",
    stravaLoading: (done, total) => `Chargement de Strava… ${done}/${total}`,
    stravaError: "Heatmap Strava indisponible : vérifier son adresse dans l'admin.", years: "Par année", sports: "Par sport",
    foot: "À pied", animate: "▶\uFE0E Animer l'année", play: "Lire", pause: "Pause", stop: "Fermer l'animation", speed: "Vitesse", year: "Année", seek: "Jour",
    loading: "Chargement des traces…", noTracks: "Aucune trace de cette couche cette année-là.",
    run: "Course", trail: "Trail", ride: "Vélo", hike: "Marche et randonnée", snow: "Sports de neige", water: "Sports nautiques",
    zoom: (a, b) => `Pas de traces à ce zoom : affichées du zoom ${a} au zoom ${b}`,
    noLeaflet: "La carte n'a pas pu être chargée (accès internet nécessaire).", error: "Carte indisponible.", empty: "Aucune trace pour l'instant.",
    routes: { open: "✎ Créer un parcours", title: "Créer un parcours", sinceLabel: "À découvrir", never: "Jamais parcouru", since: (n) => (n > 1 ? `Pas repris depuis ${n} ans` : "Pas repris depuis 1 an"), discover: "Découverte", draw: "Dessin", discoverName: "Découverte",
      discoverHint: "Une boucle qui passe par le plus de rues et de chemins où tu n'es jamais passé.", fresh: (km, p) => `${km} km nouveaux pour toi (${p} %)`, legendNew: "nouveau", legendKnown: "déjà parcouru", legendForgotten: "nouveau ou oublié", legendRecent: "parcouru récemment",
      freshSince: (km, p) => `${km} km nouveaux ou oubliés (${p} %)`, close: "Fermer", start: "Départ", startHint: "Touche la carte pour placer le départ", here: "Ma position",
      locating: "Recherche de ta position…", noPosition: "Position indisponible : place le départ sur la carte.",
      padHint: "Lève le doigt et reprends quand tu veux : les traits s'enchaînent. Un simple toucher ajoute un point.", undo: "Annuler le trait", clear: "Effacer", smooth: "Lissage",
      loop: "Boucle", oneWay: "Aller simple", arrival: "Arrivée", finish: (km) => `Arrivée à ${km} km du départ`,
      textPlaceholder: "LOVE, 2027, J♥M", textHint: (km) => `4 caractères maximum : lettres, chiffres et ♥. Pour bien lire, compte au moins ${km} km.`, distance: "Distance", preferLabel: "Préférer", search: "Chercher les parcours",
      cancel: "Annuler", back: "Modifier", gpx: "Télécharger le GPX", caution: "Vérifie le tracé avant de partir : certains passages peuvent être fermés. Le dénivelé n'est pas pris en compte.",
      prefer: { popular: "Les rues fréquentées (Strava)", unseen: "Là où je ne suis jamais passé", none: "Peu importe" },
      shapes: { heart: "Cœur", star: "Étoile", cat: "Chat", rabbit: "Lapin", duck: "Canard", fish: "Poisson", whale: "Baleine", butterfly: "Papillon", dino: "Dinosaure",
        flower: "Fleur", clover: "Trèfle", mushroom: "Champignon", tree: "Sapin", snowman: "Bonhomme", moon: "Lune", bolt: "Éclair", house: "Maison", boat: "Bateau",
        rocket: "Fusée", crown: "Couronne", infinity: "Infini", text: "Texte", draw: "À la main", drawing: "Mon dessin" },
      steps: { paths: "Récupération des rues et chemins… (jusqu'à 2 minutes la première fois)", strava: "Lecture de la fréquentation Strava…", search: "Essai de plus de 2 000 variantes…", loops: "Recherche des meilleures boucles…" },
      gap: (m) => `Écart moyen au dessin : ${m} m`, liked: { unseen: (p) => `${p} % de chemins nouveaux pour toi` },
      errors: { busy: "Une recherche est déjà en cours, réessaie dans une minute.", paths: "Le serveur OpenStreetMap est saturé. Réessaie dans quelques minutes.",
        large: "Zone trop étendue : réduis la distance.",
        start: "Aucun chemin près du départ : déplace-le.", nothing: "Aucun parcours trouvé ici. Essaie un autre départ, une autre distance ou une forme plus simple.",
        error: "La recherche a échoué." } }, },
  en: { layer: "Layer", dark: "Dark basemap", all: "All years", current: "Current year", new: "New paths",
    overlay: "New paths this year", stravaOverlay: "Strava heatmap", stravaOff: "Hidden", strava: "All of Strava", "strava-unseen": "Never been there", "strava-unseen-all": "Never been there + quiet streets",
    locate: "Center on my position", locateDenied: "Position denied: allow it for this site in the browser.", locateFailed: "Position not found for now.",
    forgotten: "Forgotten paths",
    passes: { ago: (n) => (n > 1 ? `${n} years ago` : "1 year ago"), count: (n) => (n > 1 ? `${n} activities here` : "1 activity here"), never: "None of your activities here", first: (d) => `First: ${d}`, last: (d) => `Last: ${d}`, only: (d) => `On ${d}` },
    filters: "Display", showFilters: "Show settings", hideFilters: "Hide settings",
    stravaLoading: (done, total) => `Loading Strava… ${done}/${total}`,
    stravaError: "Strava heatmap unavailable: check its address in the admin.", years: "By year", sports: "By sport",
    foot: "On foot", animate: "▶\uFE0E Animate the year", play: "Play", pause: "Pause", stop: "Close the animation", speed: "Speed", year: "Year", seek: "Day",
    loading: "Loading tracks…", noTracks: "No track of this layer that year.",
    run: "Running", trail: "Trail running", ride: "Cycling", hike: "Walking and hiking", snow: "Snow sports", water: "Water sports",
    zoom: (a, b) => `No tracks at this zoom: shown from zoom ${a} to ${b}`,
    noLeaflet: "The map could not be loaded (internet access needed).", error: "Map unavailable.", empty: "No tracks yet.",
    routes: { open: "✎ Create a route", title: "Create a route", sinceLabel: "To discover", never: "Never taken", since: (n) => (n > 1 ? `Not taken for ${n} years` : "Not taken for 1 year"), discover: "Discovery", draw: "Drawing", discoverName: "Discovery",
      discoverHint: "A loop through as many streets and paths you have never taken as possible.", fresh: (km, p) => `${km} km new to you (${p}%)`, legendNew: "new", legendKnown: "already taken", legendForgotten: "new or forgotten", legendRecent: "taken recently",
      freshSince: (km, p) => `${km} km new or forgotten (${p}%)`, close: "Close", start: "Start", startHint: "Tap the map to place the start", here: "My position",
      locating: "Finding your position…", noPosition: "Position unavailable: place the start on the map.",
      padHint: "Lift your finger and carry on whenever you like: strokes are joined. A tap adds a point.", undo: "Undo stroke", clear: "Clear", smooth: "Smoothing",
      loop: "Loop", oneWay: "One way", arrival: "Finish", finish: (km) => `Finish ${km} km from the start`,
      textPlaceholder: "LOVE, 2027, J♥M", textHint: (km) => `Up to 4 characters: letters, digits and ♥. To read well, allow at least ${km} km.`, distance: "Distance", preferLabel: "Prefer", search: "Find routes",
      cancel: "Cancel", back: "Change", gpx: "Download the GPX", caution: "Check the route before you go: some passages may be closed. Elevation is not taken into account.",
      prefer: { popular: "Popular streets (Strava)", unseen: "Where I have never been", none: "No preference" },
      shapes: { heart: "Heart", star: "Star", cat: "Cat", rabbit: "Rabbit", duck: "Duck", fish: "Fish", whale: "Whale", butterfly: "Butterfly", dino: "Dinosaur",
        flower: "Flower", clover: "Clover", mushroom: "Mushroom", tree: "Tree", snowman: "Snowman", moon: "Moon", bolt: "Lightning", house: "House", boat: "Boat",
        rocket: "Rocket", crown: "Crown", infinity: "Infinity", text: "Text", draw: "Freehand", drawing: "My drawing" },
      steps: { paths: "Fetching streets and paths… (up to 2 minutes the first time)", strava: "Reading Strava popularity…", search: "Trying over 2,000 variants…", loops: "Looking for the best loops…" },
      gap: (m) => `Average distance to the drawing: ${m} m`, liked: { unseen: (p) => `${p}% of paths new to you` },
      errors: { busy: "A search is already running, try again in a minute.", paths: "The OpenStreetMap server is overloaded. Try again in a few minutes.",
        large: "Area too large: reduce the distance.",
        start: "No path near the start: move it.", nothing: "No route found here. Try another start, another distance or a simpler shape.",
        error: "The search failed." } }, },
}[LANG];

const STRAVA_FLAGS = { strava: "s", "strava-unseen": "u", "strava-unseen-all": "q" };  // dans l'adresse de la page

function message(text) {
  $("message").textContent = text || "";
  $("message").hidden = !text;
}

function option(layer, text) {
  const el = document.createElement("option");
  el.value = layer.id;
  el.textContent = text;
  return el;
}

function fillLayers(select, layers) {
  const of = (kind) => layers.filter((l) => l.kind === kind);
  of("all").forEach((l) => select.append(option(l, T.all)));
  of("current").forEach((l) => select.append(option(l, `${T.current} (${l.key})`)));
  of("new").forEach((l) => select.append(option(l, T.new)));
  for (const [kind, title, name] of [["year", T.years, (l) => l.key], ["sport", T.sports, (l) => T[l.key]], ["forgotten", T.forgotten, (l) => T.routes.since(l.key)]]) {
    if (!of(kind).length) continue;
    const group = document.createElement("optgroup");
    group.label = title;
    of(kind).forEach((l) => group.append(option(l, name(l))));
    select.append(group);
  }
}

// replié d'office sur un petit écran, puis comme on l'a laissé
function setupPanel() {
  const panel = $("panel"), toggle = $("panel-toggle");
  let folded = matchMedia("(max-width: 600px)").matches;
  try {
    const saved = localStorage.getItem("map-panel");
    if (saved) folded = saved === "folded";
  } catch (e) { /* stockage indisponible */ }
  const show = () => {
    panel.classList.toggle("folded", folded);
    toggle.setAttribute("aria-expanded", !folded);
    toggle.setAttribute("aria-label", folded ? T.showFilters : T.hideFilters);
  };
  toggle.addEventListener("click", () => {
    folded = !folded;
    try { localStorage.setItem("map-panel", folded ? "folded" : "open"); } catch (e) { /* stockage indisponible */ }
    show();
  });
  $("panel-title").textContent = T.filters;
  show();
}

// la position reste dans le navigateur : rien n'est envoyé au serveur
function addLocate(map) {
  if (!navigator.geolocation || !window.isSecureContext) return;
  const control = L.control({ position: "topleft" });
  let button, here = null, errorTimer = 0;
  const done = () => { button.classList.remove("busy"); button.disabled = false; };
  function found({ coords }) {
    done();
    const at = [coords.latitude, coords.longitude];
    if (here) map.removeLayer(here);
    here = L.layerGroup([
      L.circle(at, { radius: coords.accuracy, color: "#1a73e8", weight: 1, opacity: 0.5, fillOpacity: 0.12, interactive: false }),
      L.circleMarker(at, { radius: 8, color: "#fff", weight: 3, fillColor: "#1a73e8", fillOpacity: 1, interactive: false }),
    ]).addTo(map);
    map.setView(at, Math.max(map.getZoom(), 15));
  }
  function failed(error) {
    done();
    message(error.code === error.PERMISSION_DENIED ? T.locateDenied : T.locateFailed);
    clearTimeout(errorTimer);
    errorTimer = setTimeout(() => message(""), 6000);
  }
  control.onAdd = () => {
    const box = L.DomUtil.create("div", "leaflet-bar locate");
    button = L.DomUtil.create("button", "", box);
    button.type = "button";
    button.title = T.locate;
    button.setAttribute("aria-label", T.locate);
    button.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="6.5"/><circle cx="12" cy="12" r="2.2" class="dot"/><path d="M12 1.8v3.7M12 18.5v3.7M1.8 12h3.7M18.5 12h3.7"/></svg>';
    L.DomEvent.disableClickPropagation(box);
    button.addEventListener("click", () => {
      button.classList.add("busy");
      button.disabled = true;
      navigator.geolocation.getCurrentPosition(found, failed, { enableHighAccuracy: true, timeout: 15000, maximumAge: 10000 });
    });
    return box;
  };
  control.addTo(map);
}

async function main() {
  document.documentElement.lang = LANG;
  $("layer-label").textContent = T.layer;
  $("dark-label").textContent = T.dark;
  setupPanel();
  $("new-label").textContent = T.overlay;
  $("strava-label").textContent = T.stravaOverlay;
  if (typeof L === "undefined") return message(T.noLeaflet);
  const r = await fetch(`${base}/map.json`);
  if (!r.ok) throw new Error(r.status);
  const info = await r.json();
  document.title = info.title;
  info.layers.push(...info.forgotten.map((n) => ({ id: `forgotten-${n}`, kind: "forgotten", key: n })));
  fillLayers($("layer"), info.layers);

  // #zoom/lat/lon/couche/options : l'adresse garde ce qui est affiché, pour la partager
  const [z, lat, lon, layerId, flags = ""] = location.hash.slice(1).split("/");
  const wanted = decodeURIComponent(layerId || "");
  if (info.layers.some((l) => l.id === wanted)) $("layer").value = wanted;
  const fresh = info.layers.find((l) => l.kind === "new");
  $("new-row").hidden = !fresh;
  $("overlay-new").checked = !!fresh && flags.includes("n");
  $("strava-row").hidden = !info.strava.length;
  $("strava").append(option({ id: "" }, T.stravaOff), ...info.strava.map((l) => option(l, T[l.id])));
  if (info.strava.length) $("strava").value = (Object.entries(STRAVA_FLAGS).find(([, f]) => flags.includes(f)) || [""])[0];
  $("dark").checked = layerId ? flags.includes("d") : matchMedia("(prefers-color-scheme: dark)").matches;

  const map = L.map("map", { minZoom: 2, maxZoom: 19 });
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>', maxZoom: 19, className: "basemap",
  }).addTo(map);
  if (layerId && [z, lat, lon].every((v) => v !== "" && Number.isFinite(Number(v)))) map.setView([Number(lat), Number(lon)], Number(z));
  else if (info.bounds) {
    const all = L.latLngBounds([[info.bounds[1], info.bounds[0]], [info.bounds[3], info.bounds[2]]]);
    // traces trop dispersées pour tenir à un zoom où elles sont dessinées : on ouvre sur la
    // région la plus fréquentée plutôt que sur une carte vide
    if (map.getBoundsZoom(all) >= info.zoom[0]) map.fitBounds(all);
    else map.setView(info.home, info.zoom[0]);
  }
  else map.setView([46.6, 2.4], 6);

  addLocate(map);
  const [minZoom, maxZoom] = info.zoom;
  let shown = [];
  const tiles = (id) => L.tileLayer(`${base}/tiles/${encodeURIComponent(id)}/{z}/{x}/{y}{r}.png`, { minZoom, maxZoom: 19, maxNativeZoom: maxZoom });

  // sous les traces perso ; un message si aucune tuile n'arrive (proxy arrêté, session expirée)
  let stravaDown = false;
  let loadingTimer = 0;
  // rien avant une demi-seconde : des tuiles déjà en mémoire arrivent sans qu'on ait à attendre
  function stravaProgress(done, total) {
    const box = $("loading");
    if (done >= total) {
      clearTimeout(loadingTimer);
      loadingTimer = 0;
      box.hidden = true;
      return;
    }
    box.textContent = T.stravaLoading(done, total);
    if (!loadingTimer) loadingTimer = setTimeout(() => { box.hidden = false; message(""); }, 500);
  }

  function stravaTiles() {
    const source = info.strava.find((l) => l.id === $("strava").value);
    if (!source) return [];
    const [lo, hi] = source.zoom;
    let ok = 0, failed = 0, asked = 0;
    const layer = L.tileLayer(`${base}/tiles/${source.id}/{z}/{x}/{y}.png`, {
      minZoom: lo, maxZoom: 19, maxNativeZoom: hi, opacity: source.id === "strava" ? 0.65 : 0.9, attribution: '&copy; <a href="https://www.strava.com/maps/global-heatmap">Strava</a>',
    });
    const progress = () => { if (shown.includes(layer)) stravaProgress(ok + failed, asked); };
    layer.on("loading", () => { ok = failed = asked = 0; });
    layer.on("tileloadstart", () => { asked++; progress(); });
    layer.on("tileabort", () => { asked--; progress(); });
    layer.on("tileload", () => { ok++; progress(); });
    layer.on("tileerror", () => { failed++; progress(); });
    layer.on("load", () => {
      stravaProgress(0, 0);
      if (!ok && !failed) return;
      stravaDown = !ok;
      remember();
    });
    return [layer];
  }

  function remember() {
    const c = map.getCenter();
    const opts = ($("dark").checked ? "d" : "") + ($("overlay-new").checked ? "n" : "") + (STRAVA_FLAGS[$("strava").value] || "") || "-";
    history.replaceState(null, "", `#${map.getZoom()}/${c.lat.toFixed(5)}/${c.lng.toFixed(5)}/${encodeURIComponent($("layer").value)}/${opts}`);
    if (!player.active && !routes.active) message(!info.bounds ? T.empty : map.getZoom() < minZoom ? T.zoom(minZoom, 19) : stravaDown ? T.stravaError : "");
  }
  function update() {
    $("actions").hidden = player.active || routes.active;
    $("panel").hidden = routes.active;
    document.documentElement.classList.toggle("dark", $("dark").checked);
    shown.forEach((l) => map.removeLayer(l));
    const ids = [$("layer").value];
    if (player.active) ids.length = 0;  // l'animation dessine elle-même les traces
    else if ($("overlay-new").checked && fresh.id !== ids[0]) ids.push(fresh.id);
    stravaDown = false;
    stravaProgress(0, 0);
    const under = player.active ? [] : stravaTiles();
    shown = [...under, ...ids.map(tiles)];
    shown.forEach((l) => l.addTo(map));
    remember();
  }
  // l'animation suit la couche choisie : son année, ou son sport dans l'année du lecteur
  const player = createPlayer(map, {
    base, T, lang: LANG,
    years: info.layers.filter((l) => l.kind === "year").map((l) => l.key),
    layer: () => info.layers.find((l) => l.id === $("layer").value),
    sports: (key) => info.groups[key] || [key],
    dark: () => $("dark").checked, message, changed: () => update(),
  });
  const routes = createRoutes(map, { base, T, config: info.routes, forgotten: info.forgotten, message, changed: () => update() });
  createPasses(map, { base, T, lang: LANG, busy: () => routes.active || player.active });
  $("panel").addEventListener("change", (e) => {
    update();
    player.refresh(e.target.id === "layer");
  });
  $("panel").addEventListener("submit", (e) => e.preventDefault());
  map.on("moveend", remember);
  update();
}

main().catch(() => message(T.error));
