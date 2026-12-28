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
    overlay: "Nouveaux chemins de l'année", stravaOverlay: "Heatmap Strava", stravaOff: "Masquée", strava: "Tout Strava", "strava-unseen": "Jamais parcouru",
    stravaError: "Heatmap Strava indisponible : vérifier son adresse dans l'admin.", years: "Par année", sports: "Par sport",
    foot: "À pied", animate: "▶\uFE0E Animer l'année", play: "Lire", pause: "Pause", stop: "Fermer l'animation", speed: "Vitesse", year: "Année", seek: "Jour",
    loading: "Chargement des traces…", noTracks: "Aucune trace de cette couche cette année-là.",
    run: "Course", trail: "Trail", ride: "Vélo", hike: "Marche et randonnée", snow: "Sports de neige", water: "Sports nautiques",
    zoom: (a, b) => `Pas de traces à ce zoom : affichées du zoom ${a} au zoom ${b}`,
    noLeaflet: "La carte n'a pas pu être chargée (accès internet nécessaire).", error: "Carte indisponible.", empty: "Aucune trace pour l'instant.",
    routes: { open: "✎ Dessiner un parcours", title: "Dessiner un parcours", close: "Fermer", start: "Départ", startHint: "Touche la carte pour placer le départ", here: "Ma position",
      locating: "Recherche de ta position…", noPosition: "Position indisponible : place le départ sur la carte.",
      padHint: "Lève le doigt et reprends quand tu veux : les traits s'enchaînent. Un simple toucher ajoute un point.", undo: "Annuler le trait", clear: "Effacer", smooth: "Lissage",
      loop: "Boucle", oneWay: "Aller simple", arrival: "Arrivée", finish: (km) => `Arrivée à ${km} km du départ`,
      textPlaceholder: "LOVE, 2027, J♥M", textHint: (km) => `4 caractères maximum : lettres, chiffres et ♥. Pour bien lire, compte au moins ${km} km.`, distance: "Distance", preferLabel: "Préférer", search: "Chercher les parcours",
      cancel: "Annuler", back: "Modifier", gpx: "Télécharger le GPX", caution: "Vérifie le tracé avant de partir : certains passages peuvent être fermés. Le dénivelé n'est pas pris en compte.",
      prefer: { popular: "Les rues fréquentées (Strava)", unseen: "Là où je ne suis jamais passé", none: "Peu importe" },
      shapes: { heart: "Cœur", star: "Étoile", cat: "Chat", rabbit: "Lapin", duck: "Canard", fish: "Poisson", whale: "Baleine", butterfly: "Papillon", dino: "Dinosaure",
        flower: "Fleur", clover: "Trèfle", mushroom: "Champignon", tree: "Sapin", snowman: "Bonhomme", moon: "Lune", bolt: "Éclair", house: "Maison", boat: "Bateau",
        rocket: "Fusée", crown: "Couronne", infinity: "Infini", text: "Texte", draw: "À la main", drawing: "Mon dessin" },
      steps: { paths: "Récupération des rues et chemins… (jusqu'à 2 minutes la première fois)", strava: "Lecture de la fréquentation Strava…", search: "Essai de plus de 2 000 variantes…" },
      gap: (m) => `Écart moyen au dessin : ${m} m`, liked: { unseen: (p) => `${p} % de chemins nouveaux pour toi` },
      errors: { busy: "Une recherche est déjà en cours, réessaie dans une minute.", paths: "Le serveur OpenStreetMap est saturé. Réessaie dans quelques minutes.",
        large: "Zone trop étendue : réduis la distance.",
        start: "Aucun chemin près du départ : déplace-le.", nothing: "Aucun parcours ne dessine cette forme ici. Essaie un autre départ, une autre distance ou une forme plus simple.",
        error: "La recherche a échoué." } }, },
  en: { layer: "Layer", dark: "Dark basemap", all: "All years", current: "Current year", new: "New paths",
    overlay: "New paths this year", stravaOverlay: "Strava heatmap", stravaOff: "Hidden", strava: "All of Strava", "strava-unseen": "Never been there",
    stravaError: "Strava heatmap unavailable: check its address in the admin.", years: "By year", sports: "By sport",
    foot: "On foot", animate: "▶\uFE0E Animate the year", play: "Play", pause: "Pause", stop: "Close the animation", speed: "Speed", year: "Year", seek: "Day",
    loading: "Loading tracks…", noTracks: "No track of this layer that year.",
    run: "Running", trail: "Trail running", ride: "Cycling", hike: "Walking and hiking", snow: "Snow sports", water: "Water sports",
    zoom: (a, b) => `No tracks at this zoom: shown from zoom ${a} to ${b}`,
    noLeaflet: "The map could not be loaded (internet access needed).", error: "Map unavailable.", empty: "No tracks yet.",
    routes: { open: "✎ Draw a route", title: "Draw a route", close: "Close", start: "Start", startHint: "Tap the map to place the start", here: "My position",
      locating: "Finding your position…", noPosition: "Position unavailable: place the start on the map.",
      padHint: "Lift your finger and carry on whenever you like: strokes are joined. A tap adds a point.", undo: "Undo stroke", clear: "Clear", smooth: "Smoothing",
      loop: "Loop", oneWay: "One way", arrival: "Finish", finish: (km) => `Finish ${km} km from the start`,
      textPlaceholder: "LOVE, 2027, J♥M", textHint: (km) => `Up to 4 characters: letters, digits and ♥. To read well, allow at least ${km} km.`, distance: "Distance", preferLabel: "Prefer", search: "Find routes",
      cancel: "Cancel", back: "Change", gpx: "Download the GPX", caution: "Check the route before you go: some passages may be closed. Elevation is not taken into account.",
      prefer: { popular: "Popular streets (Strava)", unseen: "Where I have never been", none: "No preference" },
      shapes: { heart: "Heart", star: "Star", cat: "Cat", rabbit: "Rabbit", duck: "Duck", fish: "Fish", whale: "Whale", butterfly: "Butterfly", dino: "Dinosaur",
        flower: "Flower", clover: "Clover", mushroom: "Mushroom", tree: "Tree", snowman: "Snowman", moon: "Moon", bolt: "Lightning", house: "House", boat: "Boat",
        rocket: "Rocket", crown: "Crown", infinity: "Infinity", text: "Text", draw: "Freehand", drawing: "My drawing" },
      steps: { paths: "Fetching streets and paths… (up to 2 minutes the first time)", strava: "Reading Strava popularity…", search: "Trying over 2,000 variants…" },
      gap: (m) => `Average distance to the drawing: ${m} m`, liked: { unseen: (p) => `${p}% of paths new to you` },
      errors: { busy: "A search is already running, try again in a minute.", paths: "The OpenStreetMap server is overloaded. Try again in a few minutes.",
        large: "Area too large: reduce the distance.",
        start: "No path near the start: move it.", nothing: "No route draws this shape here. Try another start, another distance or a simpler shape.",
        error: "The search failed." } }, },
}[LANG];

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
  for (const [kind, title, name] of [["year", T.years, (l) => l.key], ["sport", T.sports, (l) => T[l.key]]]) {
    if (!of(kind).length) continue;
    const group = document.createElement("optgroup");
    group.label = title;
    of(kind).forEach((l) => group.append(option(l, name(l))));
    select.append(group);
  }
}

async function main() {
  document.documentElement.lang = LANG;
  $("layer-label").textContent = T.layer;
  $("dark-label").textContent = T.dark;
  $("new-label").textContent = T.overlay;
  $("strava-label").textContent = T.stravaOverlay;
  if (typeof L === "undefined") return message(T.noLeaflet);
  const r = await fetch(`${base}/map.json`);
  if (!r.ok) throw new Error(r.status);
  const info = await r.json();
  document.title = info.title;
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
  if (info.strava.length) $("strava").value = flags.includes("s") ? info.strava[0].id : flags.includes("u") ? info.strava[1].id : "";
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

  const [minZoom, maxZoom] = info.zoom;
  let shown = [];
  const tiles = (id) => L.tileLayer(`${base}/tiles/${encodeURIComponent(id)}/{z}/{x}/{y}{r}.png`, { minZoom, maxZoom: 19, maxNativeZoom: maxZoom });

  // sous les traces perso ; un message si aucune tuile n'arrive (proxy arrêté, session expirée)
  let stravaDown = false;
  function stravaTiles() {
    const source = info.strava.find((l) => l.id === $("strava").value);
    if (!source) return [];
    const [lo, hi] = source.zoom;
    let ok = 0, failed = 0;
    const layer = L.tileLayer(`${base}/tiles/${source.id}/{z}/{x}/{y}.png`, {
      minZoom: lo, maxZoom: 19, maxNativeZoom: hi, opacity: source.id === "strava" ? 0.65 : 0.9, attribution: '&copy; <a href="https://www.strava.com/maps/global-heatmap">Strava</a>',
    });
    layer.on("loading", () => { ok = failed = 0; });
    layer.on("tileload", () => { ok++; });
    layer.on("tileerror", () => { failed++; });
    layer.on("load", () => {
      if (!ok && !failed) return;
      stravaDown = !ok;
      remember();
    });
    return [layer];
  }

  function remember() {
    const c = map.getCenter();
    const opts = ($("dark").checked ? "d" : "") + ($("overlay-new").checked ? "n" : "") + ({ strava: "s", "strava-unseen": "u" }[$("strava").value] || "") || "-";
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
  const routes = createRoutes(map, { base, T, config: info.routes, message, changed: () => update() });
  $("panel").addEventListener("change", (e) => {
    update();
    player.refresh(e.target.id === "layer");
  });
  $("panel").addEventListener("submit", (e) => e.preventDefault());
  map.on("moveend", remember);
  update();
}

main().catch(() => message(T.error));
