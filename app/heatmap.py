"""
Coeur du système :
- stocke les traces issues des GPX ingérés (SQLite -> tableaux numpy en mémoire),
  groupées par segment continu (une trace = une polyligne), chaque segment étant
  rattaché à son fichier d'origine (suppression / modification d'un GPX possibles)
- pour un nouveau GPX, ne recalcule que les tuiles impactées (par zoom)
- rendu = chaque segment est dessiné comme UNE ligne (donc 1 passage = 1 "unité",
  même si le tracé se recoupe lui-même), les segments s'additionnent, puis un
  flou gaussien est appliqué une fois par tuile pour l'effet "heatmap"

Toutes les opérations qui modifient la base, les tableaux en mémoire ou les tuiles
passent par un verrou unique : watcher, sync Garmin et endpoints admin peuvent
tourner en parallèle sans doublons ni identifiants de segment en collision. La
lecture des tuiles n'en a pas besoin (elles sont remplacées de façon atomique), pas
plus que l'aperçu de rendu de l'admin : les points en mémoire et les réglages de
rendu sont des objets immuables, remplacés d'un bloc à chaque modification.

Les opérations longues acceptent un objet `progress` (voir jobs.py) pour remonter
leur avancement et pouvoir être annulées.
"""
import io
import itertools
import json
import logging
import math
import multiprocessing
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import mercantile
import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

from . import gpx_utils, novelty, privacy
from .gradients import DEFAULTS as DEFAULT_GRADIENTS
from .gradients import NEW, PRESETS
from .gpx_utils import normalize_path
from .jobs import NULL_PROGRESS
from .sports import GROUPS, SPORTS, codes_of

log = logging.getLogger("heatmap")

TILE_SIZE = 256
BLUR_TRUNCATE = 4.0  # rayon du noyau gaussien, en sigmas (valeur par défaut de scipy)
MAX_LAT = 85.05
FILE_STATUS = {1: "ok", 0: "failed", 2: "legacy", 3: "duplicate"}
PREVIEW_CACHE_BYTES = 64 * 2**20  # mémoire max des sélections de points gardées pour l'aperçu
LOAD_CHUNK = 100_000  # points lus par bloc au démarrage
COORD_SCALE = 1_000_000  # coordonnées en mémoire : entiers 32 bits en microdegrés (~11 cm)
DEFAULT_SIMPLIFY_M = 1.0  # tolérance de simplification des traces à l'import (mètres)
PARALLEL_MIN_TILES = 256  # en dessous, rendu dans le processus principal (démarrage des processus évité)
MAX_AUTO_WORKERS = 4
WORKER_MEMORY_BUDGET = 200 * 2**20  # mémoire libre exigée par processus de rendu en mode automatique
YEARS_DIR = "years"  # tuiles des couches annuelles : <tiles>/years/<année>/<z>/<x>/<y>.png
SPORTS_DIR = "sports"  # <tiles>/sports/<sport>/...
NEW_DIR = "new"  # nouveaux chemins de l'année : <tiles>/new/<année>/...
HD_DIR = "hd"  # tuiles @2x calculées à la demande : <tiles>/hd/<couche>/...
LAYER_DIRS = (YEARS_DIR, SPORTS_DIR, NEW_DIR, HD_DIR)
PASSES_LISTED = 40  # sorties détaillées quand on touche un endroit
TIMELINE_TOLERANCE_M = 5.0  # simplification des traces envoyées à l'animation
TIMELINE_CACHE_SIZE = 3
HOME_CELL_DEG = 0.5  # maille servant à trouver la région la plus fréquentée
LAYER_CACHE_SIZE = 6  # sous-ensembles de points par couche gardés en mémoire
HD_SCALE = 2
FORGOTTEN_YEARS = (1, 2, 3, 5)
HD_THREADS = 2  # rendus @2x simultanés : une carte en demande une dizaine d'un coup
NEAR_MAX_PX = 60  # demi-largeur maximale du couloir autour des traces (near_tracks)
NEAR_MIN_PX = 1.5  # et minimale, en pixels de la tuile rendue : deux cartes ne tombent pas au pixel près
NEW_MARGIN_DEG = 0.002  # une trace peut changer le statut « nouveau » de ses abords (~50 m)
DUP_START_S, DUP_DISTANCE_M, DUP_LENGTH = 30, 300, 0.05  # tolérances de détection des doublons
# rendu en attente : couches concernées par une zone à recalculer, en plus de son année et son sport
IN_GLOBAL, IN_NEW = 1, 2


def current_year() -> int:
    return datetime.now().year


def _file_signature(path):
    """(mtime, taille) du fichier, ou None s'il n'existe plus."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return st.st_mtime, st.st_size


def _years_ago(years) -> int:
    """Il y a `years` ans jour pour jour, sous la forme année * 1000 + jour de l'année."""
    now = datetime.now(timezone.utc)
    return (now.year - years) * 1000 + now.timetuple().tm_yday


def _day_of_year(ts) -> int:
    """Jour de l'année (1-366) d'une activité, 0 si elle n'est pas datée."""
    return datetime.fromtimestamp(ts, timezone.utc).timetuple().tm_yday if ts is not None else 0


def _list_gpx(folder):
    return [normalize_path(p) for p in Path(folder).iterdir() if p.is_file() and gpx_utils.is_gpx(p)]


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _validate_config(render: dict, gradient) -> None:
    errors = []
    min_z, max_z = render.get("min_zoom"), render.get("max_zoom")
    if (not isinstance(min_z, int) or not isinstance(max_z, int) or isinstance(min_z, bool)
            or not 0 <= min_z <= max_z <= 24):
        errors.append("render.min_zoom / max_zoom doivent être des entiers avec 0 <= min_zoom <= max_zoom <= 24")
    lw = render.get("line_width_px", 3)
    if not _is_number(lw) or not 1 <= lw <= 64:
        errors.append("render.line_width_px doit être entre 1 et 64")
    sigma = render.get("blur_sigma_px", 4)
    if not _is_number(sigma) or not 0 <= sigma <= 64:
        errors.append("render.blur_sigma_px doit être entre 0 et 64")
    if not _is_number(render.get("color_saturation", 6.0)) or render.get("color_saturation", 6.0) <= 0:
        errors.append("render.color_saturation doit être > 0")
    boost = render.get("contrast_boost", 9.0)
    if not _is_number(boost) or boost < 0:
        errors.append("render.contrast_boost doit être >= 0 (0 = pas de compression logarithmique)")
    if not isinstance(gradient, (list, tuple)) or len(gradient) < 2:
        errors.append("color_gradient doit contenir au moins 2 paliers")
    else:
        for stop in gradient:
            try:
                ok = (len(stop) == 2 and _is_number(stop[0]) and 0 <= stop[0] <= 1 and len(stop[1]) == 4
                      and all(_is_number(c) and 0 <= c <= 255 for c in stop[1]))
            except TypeError:
                ok = False
            if not ok:
                errors.append(f"palier de color_gradient invalide : {stop} (attendu [0-1, [R,G,B,A]] en 0-255)")
                break
    if errors:
        raise ValueError("Configuration invalide : " + " ; ".join(errors))


def _to_e6(degrees):
    return np.round(np.asarray(degrees, dtype=np.float64) * COORD_SCALE).astype(np.int32)


def _indices(n):
    """0..n-1 dans le plus petit type d'index possible (4 octets au lieu de 8)."""
    return np.arange(n, dtype=np.int32 if n < 2**31 else np.int64)


def simplify_track(latlon, tolerance_m):
    """Indices des points à garder (Douglas-Peucker) : un point est retiré s'il est à
    moins de `tolerance_m` du tracé simplifié. Un GPS à 1 point/s en enregistre beaucoup
    plus qu'il n'en faut pour le dessin (un pixel au zoom 16 fait ~1,6 m à Paris).
    La distance est mesurée au SEGMENT et non à la droite : un aller-retour sur le même
    chemin garde son point de demi-tour."""
    n = len(latlon)
    if n < 3 or tolerance_m <= 0:
        return np.arange(n)
    # projection locale en mètres, suffisante à l'échelle d'une trace
    lat0 = math.radians(float(np.mean(latlon[:, 0])))
    x = latlon[:, 1] * (111_320.0 * math.cos(lat0))
    y = latlon[:, 0] * 110_574.0
    keep = np.zeros(n, dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2:
            continue
        ax, ay = x[i], y[i]
        dx, dy = x[j] - ax, y[j] - ay
        px, py = x[i + 1:j] - ax, y[i + 1:j] - ay
        length2 = dx * dx + dy * dy
        t = np.clip((px * dx + py * dy) / length2, 0, 1) if length2 > 0 else 0.0
        dist2 = (px - t * dx) ** 2 + (py - t * dy) ** 2
        k = int(np.argmax(dist2))
        if dist2[k] > tolerance_m * tolerance_m:
            k += i + 1
            keep[k] = True
            stack.append((i, k))
            stack.append((k, j))
    return np.flatnonzero(keep)


def _available_cpus():
    try:
        return len(os.sched_getaffinity(0))  # Linux : respecte les cœurs attribués au conteneur
    except AttributeError:
        return os.cpu_count() or 1


def _available_memory():
    """Mémoire physique libre en octets, ou None si inconnue (hors Linux/Unix)."""
    try:
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, ValueError, OSError):
        return None


def render_workers_from_config(value):
    """Nombre de processus de rendu : 0 = automatique (cœurs disponibles, 4 au plus, et
    pas plus que la mémoire libre n'en permet : chaque processus charge numpy, scipy et
    Pillow, ~80 Mo)."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("Configuration invalide : performance.render_workers doit être un entier >= 0 (0 = automatique)")
    if value:
        return value
    workers = min(_available_cpus(), MAX_AUTO_WORKERS)
    free = _available_memory()
    if free is not None:
        workers = min(workers, free // WORKER_MEMORY_BUDGET)
    return max(1, workers)


def _save_png(img, fp, compress_level):
    # transparence de chaque entrée de la palette (bloc tRNS du PNG)
    img.save(fp, format="PNG", compress_level=compress_level, transparency=img.info.get("transparency"))


def _make_lut(gradient_stops, n=256):
    stops = sorted(gradient_stops, key=lambda s: s[0])
    fracs = np.array([s[0] for s in stops])
    colors = np.array([s[1] for s in stops], dtype=np.float64)
    lut = np.zeros((n, 4), dtype=np.uint8)
    xs = np.linspace(0, 1, n)
    for c in range(4):
        lut[:, c] = np.clip(np.interp(xs, fracs, colors[:, c]), 0, 255).astype(np.uint8)
    return lut


def _single_pass_peak(line_width, sigma):
    """Intensité au centre d'un passage isolé (trait droit) après le flou. Le flou étale
    le trait et abaisse fortement ce pic (~0,38 pour 2 px et sigma 2) : sans en tenir
    compte, un passage unique resterait terne quel que soit le contraste choisi."""
    if sigma <= 0:
        return 1.0
    radius = int(math.ceil(BLUR_TRUNCATE * sigma)) + 1
    profile = np.zeros(line_width + 2 * radius)
    profile[radius:radius + line_width] = 1
    return float(ndimage.gaussian_filter1d(profile, sigma, truncate=BLUR_TRUNCATE).max())


@dataclass(frozen=True, eq=False)
class RenderParams:
    """Réglages de rendu validés, figés : modifiables à chaud en remplaçant l'objet."""
    min_zoom: int
    max_zoom: int
    line_width_px: int
    blur_sigma_px: float
    vmax: float  # intensité (après flou) du rouge plein : color_saturation passages
    contrast_boost: float
    lut: np.ndarray
    pad: int
    scale: int = 1  # 2 : tuiles de 512 px pour les écrans haute densité

    @classmethod
    def from_config(cls, render: dict, gradient) -> "RenderParams":
        _validate_config(render, gradient)
        line_width = int(render.get("line_width_px", 3))
        sigma = float(render.get("blur_sigma_px", 4))
        return cls(
            min_zoom=render["min_zoom"],
            max_zoom=render["max_zoom"],
            line_width_px=line_width,
            blur_sigma_px=sigma,
            vmax=float(render.get("color_saturation", 6.0)) * _single_pass_peak(line_width, sigma),
            contrast_boost=float(render.get("contrast_boost", 9.0)),
            lut=_make_lut(gradient),
            # marge (px) autour de chaque tuile : le trait et le flou débordent jusqu'à cette
            # distance, on dessine donc sur un canevas élargi pour éviter les coutures aux bords
            pad=int(math.ceil(line_width / 2 + BLUR_TRUNCATE * sigma)) + 2,
        )

    def scaled(self, scale) -> "RenderParams":
        """Les mêmes réglages sur des tuiles `scale` fois plus grandes : traits et flou suivent,
        la carte garde donc la même allure, en plus net."""
        width, sigma = self.line_width_px * scale, self.blur_sigma_px * scale
        saturation = self.vmax / _single_pass_peak(self.line_width_px, self.blur_sigma_px)
        return replace(self, line_width_px=width, blur_sigma_px=sigma, scale=scale,
                       vmax=saturation * _single_pass_peak(width, sigma),
                       pad=int(math.ceil(width / 2 + BLUR_TRUNCATE * sigma)) + 2)

    def colorize(self, intensity: np.ndarray) -> Image.Image:
        norm = np.clip(intensity / self.vmax, 0, 1)
        # compression logarithmique : booste la visibilité des faibles densités (ex: un seul
        # passage) sans changer color_saturation. Plus contrast_boost est élevé, plus un
        # passage isolé ressort par rapport à un fond quasi-transparent (0 = linéaire).
        k = self.contrast_boost
        if k > 0:
            norm = np.log1p(norm * k) / np.log1p(k)
        idx = (norm * 255).astype(np.uint8)
        # image à palette : la tuile ne contient que les 256 couleurs de la LUT, donc 1 octet
        # par pixel au lieu de 4 pour un rendu identique (encodage PNG ~10 fois plus rapide,
        # fichiers ~2 fois plus petits)
        img = Image.fromarray(idx, mode="P")
        img.putpalette(self.palette)
        img.info["transparency"] = self.alphas
        return img

    @property
    def palette(self) -> bytes:
        return self.lut[:, :3].tobytes()

    @property
    def alphas(self) -> bytes:
        return self.lut[:, 3].tobytes()


@dataclass(frozen=True, eq=False)
class Points:
    """Points en mémoire, triés par segment puis par ordre de passage (les runs d'un
    même seg_id sont contigus). Jamais modifié en place. lat / lon sont des entiers
    32 bits en microdegrés et seg un entier 32 bits, plus l'année de l'activité sur 16
    bits (0 = non datée) , son sport sur 8 bits (0 = inconnu) et son jour dans l'année sur
    16 bits (0 = non datée) : 17 octets par point (la base garde les coordonnées complètes).
    Le rendu n'a pas besoin de ces trois-là (None)."""
    seg: np.ndarray
    lat: np.ndarray
    lon: np.ndarray
    year: np.ndarray = field(default=None)
    sport: np.ndarray = field(default=None)
    day: np.ndarray = field(default=None)

    @classmethod
    def empty(cls):
        return cls(*(np.empty((0,), dtype=np.int32) for _ in range(3)),
                   np.empty((0,), dtype=np.uint16), np.empty((0,), dtype=np.uint8), np.empty((0,), dtype=np.uint16))

    @classmethod
    def concat(cls, *parts):
        return cls(*(np.concatenate([getattr(p, name) for p in parts])
                     for name in ("seg", "lat", "lon", "year", "sport", "day")))

    def subset(self, mask):
        return Points(self.seg[mask], self.lat[mask], self.lon[mask], self.year[mask], self.sport[mask],
                      self.day[mask])

    def years(self):
        """Années présentes (hors points non datés), triées."""
        return [int(y) for y in np.unique(self.year) if y]

    def sports(self):
        """Groupes puis familles de sport présents, dans l'ordre de sports.py."""
        present = set(np.unique(self.sport).tolist())
        return [g for g in GROUPS if present & set(codes_of(g))] + [name for name, code in SPORTS.items() if code in present]

    def bboxes(self):
        """Une ligne (année, sport, ouest, sud, est, nord) par segment. Les runs d'un même
        seg_id sont contigus : pas besoin de trier."""
        if not len(self):
            return []
        starts = np.concatenate([[0], np.flatnonzero(np.diff(self.seg)) + 1])
        cols = [[0] * len(starts) if col is None else col[starts].tolist() for col in (self.year, self.sport)]
        cols += [(reduce.reduceat(coord, starts) / COORD_SCALE).tolist()
                 for reduce, coord in ((np.minimum, self.lon), (np.minimum, self.lat),
                                       (np.maximum, self.lon), (np.maximum, self.lat))]
        return list(zip(*cols))

    def __len__(self):
        return len(self.lat)


class SelectionCache:
    """Points nécessaires à une tuile rendue à la demande, filtrés depuis ceux de sa tuile
    mère comme dans _render_tile_group. Les sélections sont gardées entre les requêtes : un
    déplacement de la carte ou un nouveau réglage n'ont plus à parcourir tous les points
    pour chaque tuile. Le verrou évite que les tuiles affichées en même temps recalculent
    chacune leurs ancêtres."""

    def __init__(self):
        self._lock = threading.Lock()
        self.key, self.entries = None, OrderedDict()  # {(couche, z, x, y): indices}

    def __len__(self):
        return len(self.entries)

    def get(self, base, layer, pts, params, z, x, y):
        """`pts` : points de la couche `layer`, tirés de `base` (dont dépend tout le cache)."""
        with self._lock:
            margin = params.pad / params.scale
            if self.key is None or self.key[0] is not base or self.key[1] != margin:
                self.key, self.entries = (base, margin), OrderedDict()
            cache = self.entries
            missing = []
            tile = (z, x, y)
            while (layer, *tile) not in cache and tile[0] > params.min_zoom:
                missing.append(tile)
                tile = (tile[0] - 1, tile[1] >> 1, tile[2] >> 1)
            if (layer, *tile) in cache:
                idx = cache[(layer, *tile)]
                cache.move_to_end((layer, *tile))
            else:
                missing.append(tile)
                idx = _indices(len(pts))
            for tile in reversed(missing):
                idx = cache[(layer, *tile)] = HeatmapEngine._select(
                    pts, idx, *HeatmapEngine._canvas_bounds(params, *tile))
            # limite en octets, pas en nombre : aux petits zooms une sélection peut contenir
            # presque tous les points. Un même tableau partagé par plusieurs tuiles (voir
            # _select) n'est compté qu'une fois ; la sélection demandée est toujours gardée.
            while len(cache) > 1 and sum({id(a): a.nbytes for a in cache.values()}.values()) > PREVIEW_CACHE_BYTES:
                cache.popitem(last=False)
            return idx


class PendingRerender:
    """Recalculs demandés mais pas encore menés au bout, gardés sur disque : un redémarrage
    du conteneur au milieu (ou avant) les reprend au lieu de les oublier."""

    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._layers, self._boxes = set(data["layers"]), [tuple(b) for b in data["boxes"]]
        except (OSError, ValueError, TypeError, KeyError):
            self._layers, self._boxes = set(), []

    def _save(self):
        if not self._layers and not self._boxes:
            self.path.unlink(missing_ok=True)
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"layers": sorted(self._layers), "boxes": self._boxes}), encoding="utf-8")
        os.replace(tmp, self.path)

    def add(self, layers=None):
        """layers : couches à refaire, None pour toutes."""
        with self._lock:
            self._layers |= {"*"} if layers is None else {str(k) for k in layers}
            self._save()

    def done(self, layers=None):
        with self._lock:
            self._layers = set() if layers is None else self._layers - {str(k) for k in layers}
            self._save()

    def add_boxes(self, boxes):
        """Emprises (zones de confidentialité modifiées) à refaire dans toutes les couches."""
        with self._lock:
            self._boxes += [tuple(b) for b in boxes]
            self._save()

    def boxes_done(self, boxes):
        with self._lock:
            self._boxes = [b for b in self._boxes if b not in boxes]
            self._save()

    @property
    def layers(self):
        """None si tout est à refaire, sinon la liste (éventuellement vide) des couches."""
        with self._lock:
            return None if "*" in self._layers else [layer_key(k) for k in sorted(self._layers)]

    @property
    def boxes(self):
        with self._lock:
            return list(self._boxes)


def layer_key(name):
    """Clé d'une couche : une année (int), un sport ou NEW (str)."""
    name = str(name)
    return int(name) if name.isdigit() else name


class HeatmapEngine:
    def __init__(self, config: dict):
        self.params = RenderParams.from_config(config["render"], config.get("color_gradient"))
        self.year_gradients = {}
        self.set_year_gradients(config.get("year_gradients") or {})
        self.simplify_m = float((config.get("ingest") or {}).get("simplify_tolerance_m", DEFAULT_SIMPLIFY_M))
        self.render_workers = render_workers_from_config((config.get("performance") or {}).get("render_workers", 0))
        self.tiles_dir = Path(config["paths"]["tiles"])
        self.db_path = Path(config["paths"]["db"])
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.tiles_dir.mkdir(parents=True, exist_ok=True)

        self.zones = tuple(config.get("privacy_zones") or ())
        self.skip_duplicates = bool((config.get("ingest") or {}).get("skip_duplicates", True))
        self.pending_rerender = PendingRerender(self.db_path.parent / "rerender_pending.json")

        self._lock = threading.RLock()
        self._read_lock = threading.Lock()
        self._init_db()
        self._load_points()
        self._bounds_cache = (None, None)
        self._tile_count_cache = (0.0, 0)
        self._preview_cache = SelectionCache()
        self._hd_cache = SelectionCache()
        self._near_cache = SelectionCache()
        self._past_lock = threading.Lock()
        # (points visibles, {(quoi, date limite): points}, {(date limite, z, x, y, échelle): PNG})
        self._past = (None, OrderedDict(), OrderedDict())
        self._past_selection = SelectionCache()
        self._hd_slots = threading.Semaphore(HD_THREADS)
        self._visible_lock = threading.Lock()
        self._visible_cache = (None, None, None)  # (points, zones, points visibles)
        self._layer_lock = threading.Lock()
        self._layer_cache = (None, OrderedDict())  # (points visibles, {couche: sous-ensemble})
        self._keys_cache = (None, None)
        self._timeline_lock = threading.Lock()
        self._timeline_cache = (None, OrderedDict())  # (points visibles, {année: traces})
        self._home_cache = (None, None)

    def close(self):
        with self._lock, self._read_lock:
            self.conn.close()
            self._read_conn.close()

    def set_render_params(self, render: dict, gradient) -> RenderParams:
        """Change les réglages de rendu à chaud. Les tuiles existantes ne sont pas
        recalculées : lancer rerender_all() pour les mettre à jour."""
        self.params = RenderParams.from_config(render, gradient)
        return self.params

    def set_year_gradients(self, choices: dict) -> set:
        """Dégradé (identifiant de gradients.PRESETS) de chaque couche (année, sport, nouveaux
        chemins) ; une couche absente reprend le dégradé de la couche « toutes années ».
        Retourne les couches dont le choix a changé (leurs tuiles sont à recalculer)."""
        new = {layer_key(y): p for y, p in choices.items() if p}
        unknown = [p for p in new.values() if p not in PRESETS]
        if unknown:
            raise ValueError(f"Configuration invalide : dégradé inconnu {unknown[0]} (au choix : {', '.join(PRESETS)})")
        old, self.year_gradients = self.year_gradients, new
        return {y for y in {*old, *new} if old.get(y) != new.get(y)}

    def gradient_of(self, key):
        """Identifiant du dégradé d'une couche, None si c'est celui de la couche globale."""
        return self.year_gradients.get(key) or DEFAULT_GRADIENTS.get(key)

    def layer_params(self, key=None) -> RenderParams:
        """Réglages d'une couche : ceux de la couche « toutes années », avec son dégradé
        propre s'il y en a un."""
        preset = self.gradient_of(key) if key is not None else None
        return self.params if preset is None else replace(self.params, lut=_make_lut(PRESETS[preset]))

    def layer_dir(self, key=None) -> Path:
        """Dossier des tuiles d'une couche : None (toutes années), année, sport ou NEW."""
        if key is None:
            return self.tiles_dir
        if key == NEW:
            return self.tiles_dir / NEW_DIR / str(current_year())
        if isinstance(key, str):
            return self.tiles_dir / SPORTS_DIR / key
        return self.tiles_dir / YEARS_DIR / str(int(key))

    def visible_points(self) -> Points:
        """Points à dessiner : tous, moins ce qui passe dans une zone de confidentialité.
        Toute tuile, aperçu compris, en est tirée."""
        with self._visible_lock:
            pts, zones = self.pts, self.zones
            if self._visible_cache[0] is not pts or self._visible_cache[1] is not zones:
                visible = pts
                for zone in zones:
                    cut = privacy.cut_disc(visible.seg, visible.lat, visible.lon, zone["hidden"])
                    if cut is not None:
                        seg, lat, lon, origin = cut
                        visible = Points(seg, lat, lon, visible.year[origin], visible.sport[origin],
                                         visible.day[origin])
                self._visible_cache = (pts, zones, visible)
            return self._visible_cache[2]

    def layer_keys(self):
        """Couches publiées en plus de la globale : années (la plus récente d'abord), sports
        présents, puis nouveaux chemins si l'année en cours a des activités."""
        pts, year = self.pts, current_year()
        key, keys = self._keys_cache
        if key is None or key[0] is not pts or key[1] != year:
            years = pts.years()
            keys = years[::-1] + pts.sports() + ([NEW] if year in years else [])
            self._keys_cache = ((pts, year), keys)
        return keys

    def _layer_points(self, base, key) -> Points:
        """Points d'une couche parmi `base` (points visibles) ; les derniers demandés
        restent en cache."""
        if key is None:
            return base
        with self._layer_lock:
            year = current_year()
            cached_base, cache = self._layer_cache
            if cached_base is not base:
                cache = OrderedDict()
                self._layer_cache = (base, cache)
            entry = (key, year if key == NEW else None)
            if entry in cache:
                cache.move_to_end(entry)
                return cache[entry]
            if key == NEW:
                sub = Points(*novelty.new_paths(base.seg, base.lat, base.lon, base.year == year))
            elif isinstance(key, str):
                sub = base.subset(np.isin(base.sport, codes_of(key)))
            else:
                sub = base.subset(base.year == key)
            cache[entry] = sub
            while len(cache) > LAYER_CACHE_SIZE:
                cache.popitem(last=False)
            return sub

    # raccourcis (tests, compatibilité)
    min_zoom = property(lambda self: self.params.min_zoom)
    max_zoom = property(lambda self: self.params.max_zoom)
    line_width_px = property(lambda self: self.params.line_width_px)
    blur_sigma_px = property(lambda self: self.params.blur_sigma_px)
    pad = property(lambda self: self.params.pad)
    seg = property(lambda self: self.pts.seg)
    lat = property(lambda self: self.pts.lat)
    lon = property(lambda self: self.pts.lon)

    @property
    def point_count(self) -> int:
        return len(self.pts)

    def _colorize(self, intensity):
        return self.params.colorize(intensity)

    # ---------- stockage ----------

    def _init_db(self):
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        c = self.conn
        c.execute("PRAGMA journal_mode=WAL")  # lectures de l'admin possibles pendant un import
        c.execute("CREATE TABLE IF NOT EXISTS points (seg_id INTEGER, seq INTEGER, lat REAL, lon REAL)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_points_seg ON points(seg_id, seq)")
        c.execute("CREATE TABLE IF NOT EXISTS segments (seg_id INTEGER PRIMARY KEY, path TEXT NOT NULL)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_segments_path ON segments(path)")
        # ok : 1 = importé, 0 = illisible, 2 = importé par une version précédente
        c.execute("CREATE TABLE IF NOT EXISTS ingested_files (path TEXT PRIMARY KEY, mtime REAL, size INTEGER, "
                  "ok INTEGER NOT NULL DEFAULT 1, points INTEGER, imported_at REAL, error TEXT)")

        # migration des bases créées par les versions précédentes
        cols = {row[1] for row in c.execute("PRAGMA table_info(ingested_files)")}
        if "mtime" not in cols:
            # fichiers identifiés par leur seul chemin, sans signature ni lien vers leurs segments
            c.execute("ALTER TABLE ingested_files ADD COLUMN mtime REAL")
            c.execute("ALTER TABLE ingested_files ADD COLUMN size INTEGER")
            c.execute("ALTER TABLE ingested_files ADD COLUMN ok INTEGER NOT NULL DEFAULT 2")
            legacy = [r[0] for r in c.execute("SELECT path FROM ingested_files")]
            for path in legacy:
                sig = _file_signature(path)
                if sig is not None:
                    c.execute("UPDATE ingested_files SET mtime=?, size=? WHERE path=?", (*sig, path))
            if legacy:
                log.info("Base migrée : %d fichier(s) importé(s) par une version précédente. "
                         "Une réindexation permet de gérer aussi leur suppression/modification.",
                         len(legacy))
        # year : année de l'activité (0 = fichier non daté, NULL = pas encore lue : fichiers
        # importés avant les couches annuelles, voir backfill_activities) ; sport : idem, ""
        # si inconnu ; dup_of : fichier dont celui-ci est un doublon (ok = 3, sans points)
        for col, ddl in (("points", "INTEGER"), ("imported_at", "REAL"), ("error", "TEXT"), ("year", "INTEGER"),
                         ("sport", "TEXT"), ("start_ts", "REAL"), ("length_m", "REAL"),
                         ("start_lat", "REAL"), ("start_lon", "REAL"), ("dup_of", "TEXT")):
            if col not in cols:
                c.execute(f"ALTER TABLE ingested_files ADD COLUMN {col} {ddl}")
        c.execute("CREATE INDEX IF NOT EXISTS idx_files_start ON ingested_files(start_ts)")
        # zones dont les tuiles restent à calculer, écrites dans la même transaction que les
        # points : un arrêt pendant le rendu ne laisse pas de trace importée mais invisible
        c.execute("CREATE TABLE IF NOT EXISTS pending_tiles (id INTEGER PRIMARY KEY, scope INTEGER NOT NULL, "
                  "year INTEGER, sport INTEGER, west REAL, south REAL, east REAL, north REAL)")
        c.commit()
        self._read_conn = sqlite3.connect(str(self.db_path), check_same_thread=False)

    def _load_points(self):
        # lecture par blocs dans des tableaux alloués d'avance : un fetchall() créerait un
        # tuple Python par point (~180 octets chacun, 7 fois la taille des tableaux finaux)
        n = self.conn.execute("SELECT COUNT(*) FROM points").fetchone()[0]
        seg, lat, lon = (np.empty(n, dtype=np.int32) for _ in range(3))
        cur = self.conn.execute("SELECT seg_id, lat, lon FROM points ORDER BY seg_id, seq")
        i = 0
        while i < n:
            rows = cur.fetchmany(LOAD_CHUNK)
            if not rows:
                break
            arr = np.array(rows, dtype=np.float64)
            seg[i:i + len(arr)] = arr[:, 0]
            lat[i:i + len(arr)] = _to_e6(arr[:, 1])
            lon[i:i + len(arr)] = _to_e6(arr[:, 2])
            i += len(arr)
        self.pts = Points(seg[:i], lat[:i], lon[:i], *self._labels(seg[:i]))
        max_seg = self.conn.execute(
            "SELECT MAX(m) FROM (SELECT MAX(seg_id) AS m FROM points UNION ALL SELECT MAX(seg_id) FROM segments)"
        ).fetchone()[0]
        self._next_seg_id = int(max_seg) + 1 if max_seg is not None else 0

    def _labels(self, seg):
        """(année, sport, jour) de chaque point, d'après le fichier de son segment."""
        rows = self.conn.execute(
            "SELECT s.seg_id, COALESCE(f.year, 0), COALESCE(f.sport, ''), f.start_ts "
            "FROM segments s JOIN ingested_files f ON f.path = s.path").fetchall()
        return (_values_of(seg, [(i, y) for i, y, *_ in rows], np.uint16),
                _values_of(seg, [(i, SPORTS.get(sp, 0)) for i, _, sp, _ in rows], np.uint8),
                _values_of(seg, [(i, _day_of_year(ts)) for i, *_, ts in rows], np.uint16))

    def _file_row(self, path):
        return self.conn.execute("SELECT mtime, size, ok FROM ingested_files WHERE path=?", (path,)).fetchone()

    def _is_up_to_date(self, path, sig) -> bool:
        row = self._file_row(path)
        if row is None:
            return False
        if row[0] is None:
            return True  # importé par une ancienne version, fichier introuvable lors de la migration
        return (row[0], row[1]) == tuple(sig)

    def needs_ingest(self, path) -> bool:
        """True si le fichier existe et n'a jamais été importé, ou a changé depuis."""
        path = normalize_path(path)
        sig = _file_signature(path)
        if sig is None:
            return False
        with self._lock:
            return not self._is_up_to_date(path, sig)

    # ---------- ingestion / suppression ----------

    def ingest_gpx(self, path: str) -> int:
        return self.bulk_ingest([path])

    def bulk_ingest(self, paths, render: bool = True, force: bool = False, progress=NULL_PROGRESS) -> int:
        """Importe les fichiers nouveaux ou modifiés parmi `paths` (tous avec force=True) :
        tout est inséré en base avant de calculer quoi que ce soit, puis chaque tuile impactée
        n'est rendue qu'UNE seule fois pour l'ensemble du lot. Un fichier modifié depuis son
        import voit ses anciens points remplacés. Retourne le nombre de fichiers traités."""
        with self._lock:
            todo = []
            for path in dict.fromkeys(normalize_path(p) for p in paths):
                sig = _file_signature(path)
                if sig is not None and (force or not self._is_up_to_date(path, sig)):
                    todo.append((path, sig))
            if not todo:
                self._render_pending(progress if render else None)
                return 0
            # un doublon écarté reprend sa place si le fichier qu'il doublait change
            todo += self._duplicates_of([p for p, _ in todo], skip={p for p, _ in todo})

            progress.phase("Lecture des GPX", len(todo))
            # (chemin, signature, segments ou None, erreur) ; chaque segment est converti tout de
            # suite en tableau (n, 2) : 16 octets par point au lieu de ~150 pour une liste de
            # tuples, ce qui compte pour un gros lot (premier import Garmin, réindexation)
            parsed = []
            for path, sig in todo:
                try:
                    segments, waypoints, activity = gpx_utils.parse_activity(path)
                    arrays = [np.array(s, dtype=np.float64) for s in segments + [[wp] for wp in waypoints]]
                    arrays = [a[simplify_track(a, self.simplify_m)] for a in arrays]
                    del segments, waypoints
                    parsed.append((path, sig, arrays, activity, None))
                except Exception as e:
                    log.exception("GPX illisible/invalide, ignoré : %s", path)
                    parsed.append((path, sig, None, None, str(e) or e.__class__.__name__))
                progress.advance()
            # rien n'a été modifié jusqu'ici : une annulation pendant la lecture laisse tout intact

            changed = [p for p, _ in todo if self._file_row(p) is not None]
            old = self._remove_from_store(changed)

            # seg_arrays : (seg_id, activité, tableau (n, 2))
            seg_arrays, seg_rows, file_rows = [], [], []
            now = time.time()
            for path, sig, segments, activity, error in parsed:
                if segments is None:
                    # mémorisé avec sa signature : ne sera retenté que si le fichier change
                    # (ex : copie encore en cours au moment de la lecture)
                    file_rows.append((path, *sig, 0, None, now, error[:500], *[None] * 7))
                    continue
                lat, lon = activity.start or (None, None)
                about = (activity.year, activity.sport, activity.start_ts, activity.length_m, lat, lon)
                twin = self._find_twin(activity)
                if twin:
                    log.info("%s : même activité que %s, doublon ignoré", os.path.basename(path), os.path.basename(twin))
                else:
                    for pts in segments:
                        sid = self._next_seg_id
                        self._next_seg_id += 1
                        seg_rows.append((sid, path))
                        seg_arrays.append((sid, activity, pts))
                # inscrit tout de suite : la recherche de doublon voit aussi les fichiers du lot
                self._insert_file((path, *sig, 3 if twin else 1, 0 if twin else sum(len(s) for s in segments),
                                   now, None, *about, twin))
            del parsed

            failed = sum(1 for r in file_rows if r[3] == 0)
            if failed:
                log.warning("%d fichier(s) GPX invalide(s) ignoré(s) lors de cet import", failed)

            def point_rows():
                # générées segment par segment : jamais tout le lot en tuples Python à la fois
                for sid, _, pts in seg_arrays:
                    yield from zip(itertools.repeat(sid), range(len(pts)), pts[:, 0].tolist(), pts[:, 1].tolist())

            self.conn.executemany("INSERT INTO points(seg_id, seq, lat, lon) VALUES (?,?,?,?)", point_rows())
            self.conn.executemany("INSERT INTO segments(seg_id, path) VALUES (?,?)", seg_rows)
            for row in file_rows:
                self._insert_file(row)

            if seg_arrays:
                sizes = [len(pts) for *_, pts in seg_arrays]
                new = Points(np.repeat(np.array([sid for sid, _, _ in seg_arrays], dtype=np.int32), sizes),
                             _to_e6(np.concatenate([pts[:, 0] for *_, pts in seg_arrays])),
                             _to_e6(np.concatenate([pts[:, 1] for *_, pts in seg_arrays])),
                             np.repeat(np.array([a.year for _, a, _ in seg_arrays], dtype=np.uint16), sizes),
                             np.repeat(np.array([SPORTS.get(a.sport, 0) for _, a, _ in seg_arrays],
                                                dtype=np.uint8), sizes),
                             np.repeat(np.array([_day_of_year(a.start_ts) for _, a, _ in seg_arrays],
                                                dtype=np.uint16), sizes))
                del seg_arrays
            else:
                new = Points.empty()
            # une seule passe de rendu pour les anciens points retirés ET les nouveaux
            self._queue_tiles(old, new)
            self.conn.commit()
            self.pts = Points.concat(self.pts, new)
            if render:
                self._render_pending(progress)
            return len(todo)

    def _insert_file(self, row):
        self.conn.execute(
            "INSERT OR REPLACE INTO ingested_files(path, mtime, size, ok, points, imported_at, error, year, sport, "
            "start_ts, length_m, start_lat, start_lon, dup_of) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)

    def _find_twin(self, activity):
        """Fichier déjà importé de la même activité (ex : export Garmin et export Strava de la
        même sortie), qui compterait sinon pour deux passages : même départ à quelques
        secondes et quelques mètres près, et même longueur. None s'il n'y en a pas."""
        if not self.skip_duplicates or activity.start_ts is None or not activity.length_m:
            return None
        for path, length, lat, lon in self.conn.execute(
                "SELECT path, length_m, start_lat, start_lon FROM ingested_files "
                "WHERE ok = 1 AND start_ts BETWEEN ? AND ? ORDER BY imported_at, path",
                (activity.start_ts - DUP_START_S, activity.start_ts + DUP_START_S)):
            if lat is None or not length or abs(length - activity.length_m) > DUP_LENGTH * activity.length_m:
                continue
            kx = 111_320.0 * math.cos(math.radians(lat))
            if math.hypot((activity.start[1] - lon) * kx, (activity.start[0] - lat) * 110_574.0) <= DUP_DISTANCE_M:
                return path
        return None

    def _duplicates_of(self, paths, skip=()):
        """(chemin, signature) des fichiers écartés comme doublons de `paths`, encore présents."""
        out = []
        for path in paths:
            for (dup,) in self.conn.execute("SELECT path FROM ingested_files WHERE dup_of = ? ORDER BY path", (path,)):
                sig = _file_signature(dup)
                if dup not in skip and sig is not None:
                    out.append((dup, sig))
        return out

    def remove_files(self, paths, progress=NULL_PROGRESS) -> int:
        """Retire de la heatmap les points des fichiers donnés (fichiers supprimés)."""
        with self._lock:
            paths = [p for p in dict.fromkeys(normalize_path(p) for p in paths) if self._file_row(p) is not None]
            if not paths:
                return 0
            orphans = [p for p, _ in self._duplicates_of(paths, skip=set(paths))]
            self._queue_tiles(self._remove_from_store(paths))
            self.conn.commit()
            if orphans:
                self.bulk_ingest(orphans, render=False, force=True, progress=progress)
            self._render_pending(progress)
            return len(paths)

    def _remove_from_store(self, paths) -> Points:
        """Supprime les fichiers de la base (sans commit) et leurs points de la mémoire.
        Retourne les points retirés, pour recalculer leurs tuiles."""
        seg_ids = []
        for path in paths:
            ids = [r[0] for r in self.conn.execute("SELECT seg_id FROM segments WHERE path=?", (path,))]
            row = self._file_row(path)
            if row is not None and row[2] == 2:
                log.warning("%s : importé par une version précédente, ses anciens points restent "
                            "affichés jusqu'à une réindexation", path)
            seg_ids.extend(ids)
        removed = self._drop_points(paths, seg_ids)
        self.conn.executemany("DELETE FROM ingested_files WHERE path=?", [(p,) for p in paths])
        return removed

    def _drop_points(self, paths, seg_ids=None) -> Points:
        """Retire les points de ces fichiers de la base (sans commit) et de la mémoire."""
        if seg_ids is None:
            seg_ids = [r[0] for p in paths for r in self.conn.execute("SELECT seg_id FROM segments WHERE path=?", (p,))]
        self.conn.executemany("DELETE FROM points WHERE seg_id=?", [(s,) for s in seg_ids])
        self.conn.executemany("DELETE FROM segments WHERE path=?", [(p,) for p in paths])
        if not seg_ids:
            return Points.empty()
        pts = self.pts
        mask = np.isin(pts.seg, np.array(seg_ids, dtype=pts.seg.dtype))
        self.pts = pts.subset(~mask)
        return pts.subset(mask)

    def sync_folder(self, folder, progress=NULL_PROGRESS) -> dict:
        """Aligne la base sur le contenu du dossier : importe en un seul lot les .gpx
        nouveaux ou modifiés, et retire ceux qui ont disparu (ex : supprimés pendant que
        le service était arrêté)."""
        folder = normalize_path(folder)
        if not os.path.isdir(folder):
            # surtout ne pas le traiter comme vide : un partage réseau non monté
            # effacerait toute la heatmap
            log.warning("Dossier %s introuvable, synchronisation ignorée", folder)
            return {"imported": 0, "removed": 0}
        progress.phase("Analyse du dossier")
        present = _list_gpx(folder)
        with self._lock:
            known = [r[0] for r in self.conn.execute("SELECT path FROM ingested_files")]
            gone = [p for p in known if os.path.dirname(p) == folder and not os.path.exists(p)]
            removed = self.remove_files(gone, progress) if gone else 0
            imported = self.bulk_ingest(present, progress=progress)
        return {"imported": imported, "removed": removed}

    def reindex(self, folder, progress=NULL_PROGRESS) -> dict:
        """Vide entièrement la base et réimporte tout le dossier, puis recalcule toutes les
        tuiles. Utile pour une base créée par une version précédente (doublons possibles,
        suppression de fichiers non gérée)."""
        with self._lock:
            progress.phase("Vidage de la base")
            self.pending_rerender.add()
            for table in ("points", "segments", "ingested_files"):
                self.conn.execute(f"DELETE FROM {table}")
            self.conn.commit()
            self.conn.execute("VACUUM")
            self._load_points()
            imported = self.bulk_ingest(_list_gpx(folder), render=False, progress=progress)
            self.rerender_all(progress)
        return {"imported": imported}

    def needs_backfill(self) -> bool:
        return self._read("SELECT COUNT(*) FROM ingested_files "
                          "WHERE ok = 1 AND (year IS NULL OR sport IS NULL)")[0][0] > 0

    def backfill_activities(self, progress=NULL_PROGRESS) -> int:
        """Lit la date et le sport des activités importées par une version qui ne les gardait
        pas, puis calcule les tuiles des couches qui en dépendent. Les doublons déjà importés
        sont retirés au passage. Rien n'est modifié si la tâche est annulée pendant la
        lecture. Retourne le nombre de fichiers lus."""
        with self._lock:
            paths = [r[0] for r in self.conn.execute(
                "SELECT path FROM ingested_files WHERE ok = 1 AND (year IS NULL OR sport IS NULL) "
                "ORDER BY imported_at, path")]
            if not paths:
                return 0
            progress.phase("Lecture des dates et des sports", len(paths))
            found = []
            for path in paths:
                try:
                    found.append((path, gpx_utils.read_activity(path)))
                except Exception:  # fichier disparu ou devenu illisible : rangé comme non daté
                    found.append((path, None))
                progress.advance()

            twins = []
            for path, a in found:
                twin = self._find_twin(a) if a else None  # avant d'inscrire a : jamais lui-même
                if twin == path:
                    twin = None
                lat, lon = (a.start if a and a.start else (None, None))
                self.conn.execute(
                    "UPDATE ingested_files SET year=?, sport=?, start_ts=?, length_m=?, start_lat=?, start_lon=? "
                    "WHERE path=?", (*((a.year, a.sport, a.start_ts, a.length_m) if a else (0, "", None, None)),
                                     lat, lon, path))
                if twin:
                    twins.append((path, twin))
                    self.conn.execute("UPDATE ingested_files SET ok=3, points=0, dup_of=? WHERE path=?", (twin, path))
            pts = self.pts
            year, sport, day = self._labels(pts.seg)
            self.pts = Points(pts.seg, pts.lat, pts.lon, year, sport, day)
            removed = self._drop_points([p for p, _ in twins])
            if twins:
                log.info("%d doublon(s) retiré(s) de la carte", len(twins))
            self._queue_tiles(removed)
            kept = np.isin(pts.seg, self.pts.seg) if len(removed) else np.ones(len(pts), dtype=bool)
            # seules les couches dont une activité vient de changer d'étiquette sont à compléter
            self._queue_tiles(self.pts.subset((year != pts.year)[kept]), scope=0, labels="year")
            self._queue_tiles(self.pts.subset((sport != pts.sport)[kept]), scope=0, labels="sport")
            self.pending_rerender.add([NEW])
            self.conn.commit()
            log.info("Date et sport lus pour %d fichier(s)", len(found))
            self._render_pending(progress)
            self.rerender_all(progress, layers=[NEW], include_global=False)
            self._tile_count_cache = (0.0, 0)
            return len(found)

    def missing_groups(self):
        """Groupes de sports sans aucune tuile alors qu'ils ont des activités : base d'une
        version qui ne connaissait pas cette couche."""
        return [k for k in self.layer_keys() if k in GROUPS and not self.layer_dir(k).exists()]

    def set_zones(self, zones):
        """Remplace les zones de confidentialité. Les tuiles des zones ajoutées ou retirées
        sont effacées sur-le-champ (ce qui vient d'être masqué ne doit plus être servi) ;
        render_zones() les recalcule. Retourne True s'il y a quelque chose à recalculer."""
        old, self.zones = self.zones, tuple(zones)
        changed = [z for z in old if z not in self.zones] + [z for z in self.zones if z not in old]
        if not changed:
            return False
        m = NEW_MARGIN_DEG  # vaut aussi pour les nouveaux chemins, qui dépendent de leurs abords
        boxes = [(w - m, s - m, e + m, n + m) for w, s, e, n in map(privacy.zone_bbox, changed)]
        self.pending_rerender.add_boxes(boxes)
        tiles = self._find_tiles(self.params, boxes)
        for key in [None, *self.layer_keys()]:
            for z, x, y in tiles:
                self.tile_path(z, x, y, key).unlink(missing_ok=True)
        return True

    def render_zones(self, progress=NULL_PROGRESS):
        """Recalcule toutes les couches autour des zones modifiées par set_zones."""
        with self._lock:
            boxes = self.pending_rerender.boxes
            self._render_layers([(key, boxes) for key in [None, *self.layer_keys()]], progress)
            self.pending_rerender.boxes_done(boxes)
            self._tile_count_cache = (0.0, 0)

    # ---------- rendu ----------

    def rerender_all(self, progress=NULL_PROGRESS, layers=None, include_global=True):
        """Recalcule toutes les tuiles (après un changement de style/config) : celles de la
        couche « toutes années » et de chaque autre couche, ou seulement des couches `layers`
        (nouveau dégradé pour une année). Les tuiles existantes restent servies pendant le
        calcul (remplacement atomique) ; celles qui n'ont plus lieu d'être (zone vide, zoom
        hors plage, année sans activité) sont supprimées à la fin."""
        with self._lock:
            whole = layers is None and include_global
            self.pending_rerender.add(None if whole else layers)
            present = self.layer_keys()
            targets = present if layers is None else [k for k in layers if k in present]
            keys = ([None] if include_global else []) + targets
            base = self.visible_points()
            written = self._render_layers(
                [(k, [b[2:] for b in self._layer_points(base, k).bboxes()]) for k in keys], progress)

            progress.phase("Nettoyage des tuiles obsolètes")
            if include_global:
                _clean_layer(self.tiles_dir, written.get(None, set()), skip=LAYER_DIRS)
            for k in targets:
                _clean_layer(self.layer_dir(k), written.get(k, set()))
            # années, sports... qui n'ont plus d'activité : toute leur couche disparaît
            wanted = {self.layer_dir(k) for k in present}
            for parent in (YEARS_DIR, SPORTS_DIR, NEW_DIR):
                folder = self.tiles_dir / parent
                for d in list(folder.iterdir()) if folder.is_dir() else []:
                    if d not in wanted and (whole or (layers and d in {self.layer_dir(k) for k in layers})):
                        shutil.rmtree(d, ignore_errors=True)
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            if whole:
                shutil.rmtree(self.tiles_dir / HD_DIR, ignore_errors=True)  # toutes périmées
                self.conn.execute("DELETE FROM pending_tiles")
                self.conn.commit()
            self.pending_rerender.done(None if whole else layers)
            self._tile_count_cache = (0.0, 0)

    def _queue_tiles(self, *parts, scope=IN_GLOBAL | IN_NEW, labels="year sport"):
        """Note (sans commit) l'emprise des traces ajoutées ou retirées : leurs tuiles sont à
        refaire dans les couches de `scope`, de leur année et de leur sport."""
        rows = [(scope, y if "year" in labels else None, sp if "sport" in labels else None, *box)
                for part in parts for y, sp, *box in part.bboxes()]
        self.conn.executemany("INSERT INTO pending_tiles(scope, year, sport, west, south, east, north) "
                              "VALUES (?,?,?,?,?,?,?)", rows)

    def _render_pending(self, progress=NULL_PROGRESS):
        """(Re)calcule les tuiles en attente, y compris celles laissées par un arrêt ou une
        annulation. Elles ne quittent la liste qu'une fois écrites. Une activité ne recalcule
        que son année et son sport, en plus de la couche globale et des nouveaux chemins."""
        if progress is None:
            return
        rows = self.conn.execute(
            "SELECT scope, year, sport, west, south, east, north, id FROM pending_tiles").fetchall()
        if not rows:
            return
        boxes = defaultdict(set)
        names = {code: name for name, code in SPORTS.items()}
        m = NEW_MARGIN_DEG
        for scope, year, sport, w, s, e, n, _ in rows:
            if scope & IN_GLOBAL:
                boxes[None].add((w, s, e, n))
            if scope & IN_NEW:
                boxes[NEW].add((w - m, s - m, e + m, n + m))
            if year:
                boxes[year].add((w, s, e, n))
            if sport:
                for key in [names[sport]] + [g for g, members in GROUPS.items() if names[sport] in members]:
                    boxes[key].add((w, s, e, n))
        if NEW not in self.layer_keys():
            shutil.rmtree(self.layer_dir(NEW), ignore_errors=True)
            boxes.pop(NEW, None)
        self._render_layers([(k, list(b)) for k, b in boxes.items()], progress)
        self.conn.execute("DELETE FROM pending_tiles WHERE id <= ?", (max(r[-1] for r in rows),))
        self.conn.commit()

    @staticmethod
    def _buffer_deg(params, z):
        # marge en degrés de longitude ; appliquée aussi à la latitude, ce qui la majore
        # (en Mercator, un pixel couvre moins de degrés de latitude que de longitude)
        return 360.0 / (2 ** z * TILE_SIZE) * params.pad / params.scale

    @classmethod
    def _canvas_bounds(cls, params, z, x, y):
        b = mercantile.bounds(x, y, z)
        buf = cls._buffer_deg(params, z)
        return b.west - buf, b.south - buf, b.east + buf, b.north + buf

    def _render_layers(self, jobs, progress=NULL_PROGRESS):
        """jobs : (couche, emprises dont les tuiles sont à refaire). Retourne les tuiles
        écrites (non vides) par couche : {None, année, sport ou NEW: {(z, x, y)}}."""
        jobs = [j for j in jobs if j[1]]
        if not jobs:
            return {}
        base = self.visible_points()
        params = self.params
        progress.phase("Recherche des tuiles", len(jobs) * (params.max_zoom - params.min_zoom + 1))
        plan = [(key, self._find_tiles(params, boxes, progress)) for key, boxes in jobs]
        progress.phase("Calcul des tuiles", sum(len(tiles) for _, tiles in plan))
        return {key: self._render_tiles(tiles, self.layer_params(key), self._layer_points(base, key),
                                        self.layer_dir(key), progress)
                for key, tiles in plan}

    def _find_tiles(self, params, bboxes, progress=NULL_PROGRESS):
        """Tuiles à (re)générer : l'UNION des empreintes de chaque trace individuelle (pas
        la bbox globale du lot). Important pour un import groupé de traces
        géographiquement dispersées (ex: plusieurs pays) : une bbox globale engloberait
        d'immenses zones vides et ferait exploser le nombre de tuiles à haut zoom."""
        tiles = set()
        for z in range(params.min_zoom, params.max_zoom + 1):
            buf = self._buffer_deg(params, z)
            for west, south, east, north in bboxes:
                w, e = max(west - buf, -180), min(east + buf, 180)
                s, n = max(south - buf, -MAX_LAT), min(north + buf, MAX_LAT)
                for tile in mercantile.tiles(w, s, e, n, [z]):
                    tiles.add((z, tile.x, tile.y))
            progress.advance()
        return tiles

    def _render_tiles(self, tiles, params, pts, tiles_dir, progress=NULL_PROGRESS):
        """Rend les tuiles d'une couche, dans le processus principal pour un petit lot,
        sinon sur plusieurs processus."""
        workers = self.render_workers
        if workers <= 1 or len(tiles) < PARALLEL_MIN_TILES:
            return _render_tile_group(pts, params, tiles_dir, tiles, progress.advance)
        return self._render_tiles_parallel(tiles, params, pts, tiles_dir, workers, progress)

    def _render_tiles_parallel(self, tiles, params, pts, tiles_dir, workers, progress):
        """Répartit le rendu sur plusieurs processus (Python n'exécute qu'un thread à la fois :
        des threads n'apportent rien ici). Chaque tâche est une tuile « racine » et toutes ses
        descendantes à rendre, pour garder le filtrage des points par tuile mère. Les points
        sont écrits une fois en .npy et ouverts en lecture seule (memory-map) par chaque
        processus : le système partage ces pages en mémoire, sans copie par processus."""
        # zoom de découpe : le plus petit qui donne assez de tâches pour occuper les processus
        split = params.min_zoom
        while split < params.max_zoom and len({_ancestor(t, split) for t in tiles if t[0] >= split}) < 8 * workers:
            split += 1
        head = [t for t in tiles if t[0] < split]  # quelques tuiles des petits zooms : sur place
        groups = defaultdict(list)
        for t in tiles:
            if t[0] >= split:
                groups[_ancestor(t, split)].append(t)

        written = _render_tile_group(pts, params, tiles_dir, head, progress.advance)
        tmp = tempfile.mkdtemp(prefix="render-", dir=self.db_path.parent)
        try:
            for name in ("seg", "lat", "lon"):
                np.save(os.path.join(tmp, f"{name}.npy"), getattr(pts, name))
            # forkserver plutôt que fork : le serveur a déjà des threads (watcher, tâches...)
            methods = multiprocessing.get_all_start_methods()
            ctx = multiprocessing.get_context("forkserver" if "forkserver" in methods else "spawn")
            pool = ProcessPoolExecutor(max_workers=min(workers, len(groups)), mp_context=ctx,
                                       initializer=_worker_init, initargs=(tmp,))
            try:
                pending = {pool.submit(_worker_render, params, str(tiles_dir), group): len(group)
                           for group in groups.values()}
                while pending:
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        written |= future.result()
                        progress.advance(pending.pop(future))  # lève JobCancelled si annulé
            finally:
                # annulation ou erreur : les tâches pas encore commencées sont abandonnées
                pool.shutdown(wait=True, cancel_futures=True)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return written

    @staticmethod
    def _select(pts, idx, w, s, e, n):
        """Sous-ensemble (trié) des indices `idx` nécessaires pour dessiner la zone donnée :
        les points qui s'y trouvent, plus les deux extrémités de tout tronçon dont la bbox
        la recoupe. Sans ce dernier cas, un tronçon qui traverse la zone sans y avoir de
        point (points espacés, route planifiée, fort zoom) n'y serait pas dessiné."""
        if len(idx) == 0:
            return idx
        # bornes en microdegrés, arrondies vers l'extérieur
        w, s = math.floor(w * COORD_SCALE), math.floor(s * COORD_SCALE)
        e, n = math.ceil(e * COORD_SCALE), math.ceil(n * COORD_SCALE)
        lon, lat = pts.lon[idx], pts.lat[idx]
        keep = (lon >= w) & (lon <= e) & (lat >= s) & (lat <= n)
        if len(idx) >= 2:
            linked = (idx[1:] == idx[:-1] + 1) & (pts.seg[idx[1:]] == pts.seg[idx[:-1]])
            crossing = (
                linked
                & (np.minimum(lon[:-1], lon[1:]) <= e) & (np.maximum(lon[:-1], lon[1:]) >= w)
                & (np.minimum(lat[:-1], lat[1:]) <= n) & (np.maximum(lat[:-1], lat[1:]) >= s)
            )
            keep[:-1] |= crossing
            keep[1:] |= crossing
        if keep.all():
            return idx  # pas de copie : les tuiles des petits zooms contiennent souvent tout
        return idx[keep]

    @staticmethod
    def _draw_tile(pts, params, z, x, y, idx):
        """Dessine une tuile à partir des points déjà sélectionnés pour elle (voir _select)."""
        if len(idx) == 0:
            return None

        pad, scale = params.pad, params.scale
        size = TILE_SIZE * scale
        canvas_size = size + 2 * pad
        canvas = np.zeros((canvas_size, canvas_size), dtype=np.float32)
        px, py = HeatmapEngine._lonlat_to_pixel(pts.lon[idx] / COORD_SCALE, pts.lat[idx] / COORD_SCALE, z)
        lx = px * scale - (x * size - pad)
        ly = py * scale - (y * size - pad)

        seg_starts = np.flatnonzero(np.diff(pts.seg[idx])) + 1
        for g in np.split(np.arange(len(idx)), seg_starts):
            # portions continues du segment : un trou dans les indices veut dire que la
            # trace est sortie de la zone de cette tuile puis y est revenue plus tard
            # (boucle, aller-retour...) : il ne faut PAS relier ces deux portions, sous
            # peine de créer une fausse ligne droite
            runs = np.split(g, np.flatnonzero(np.diff(idx[g]) != 1) + 1)
            HeatmapEngine._draw_segment(canvas, [(lx[r], ly[r]) for r in runs], params.line_width_px)

        if params.blur_sigma_px > 0:
            canvas = ndimage.gaussian_filter(canvas, sigma=params.blur_sigma_px, truncate=BLUR_TRUNCATE)
        return params.colorize(canvas[pad:pad + size, pad:pad + size])

    @staticmethod
    def _draw_segment(canvas, runs, line_width):
        """Ajoute un segment (liste de portions (xs, ys)) au canevas. Toutes ses portions
        sont dessinées sur la même image avant d'être ajoutées : une trace ne contribue
        jamais plus d'1 "unité" à un pixel, même si elle se recoupe (aller-retour) ->
        un passage = un passage. Le dessin se fait sur la seule zone englobante."""
        size = canvas.shape[0]
        r = line_width / 2 + 1
        x0 = max(int(math.floor(min(xs.min() for xs, _ in runs) - r)), 0)
        y0 = max(int(math.floor(min(ys.min() for _, ys in runs) - r)), 0)
        x1 = min(int(math.ceil(max(xs.max() for xs, _ in runs) + r)) + 1, size)
        y1 = min(int(math.ceil(max(ys.max() for _, ys in runs) + r)) + 1, size)
        if x0 >= x1 or y0 >= y1:
            return

        temp = Image.new("L", (x1 - x0, y1 - y0), 0)
        draw = ImageDraw.Draw(temp)
        for xs, ys in runs:
            if len(xs) == 1:
                cx, cy, rr = xs[0] - x0, ys[0] - y0, line_width / 2
                draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=255)
            else:
                coords = list(zip((xs - x0).tolist(), (ys - y0).tolist()))
                draw.line(coords, fill=255, width=line_width, joint="curve")
        canvas[y0:y1, x0:x1] += np.asarray(temp) > 0

    def render_preview(self, z, x, y, params: RenderParams):
        """PNG d'une tuile rendue avec des réglages candidats, sans rien écrire (aperçu de
        l'admin). Ne prend pas le verrou : utilisable pendant un import."""
        pts = self.visible_points()
        if not params.min_zoom <= z <= params.max_zoom or not len(pts):
            return None
        img = self._draw_tile(pts, params, z, x, y, self._preview_cache.get(pts, None, pts, params, z, x, y))
        if img is None:
            return None
        buf = io.BytesIO()
        _save_png(img, buf, compress_level=1)  # servi en local : vitesse avant taille
        return buf.getvalue()

    def near_tracks(self, z, x, y, scale, radius_m, directions=False):
        """Pixels d'une tuile (256 × scale) à moins de radius_m d'une trace visible, None s'il n'y
        en a pas. Une zone masquée l'est aussi ici : rien n'y est signalé comme parcouru.
        Avec `directions` : (pixels proches, distance en part du rayon, direction de la trace la plus
        proche en y et en x)."""
        pts = self.visible_points()
        if not len(pts):
            return None
        b = mercantile.bounds(x, y, z)
        # Les traces sont dessinées d'un trait fin, puis élargies toutes ensemble. Un trait large
        # par trace coûterait bien plus cher, une sortie GPS ayant un point tous les un ou deux
        # pixels. 256 px suffisent, sauf pour un couloir de quelques pixels (petits zooms).
        m_per_px = 40075016.686 * math.cos(math.radians((b.north + b.south) / 2)) / (2 ** z * TILE_SIZE)
        half = min(max(radius_m / m_per_px, NEAR_MIN_PX / scale), NEAR_MAX_PX)
        fine = scale if half < 6 else 1
        # marge fixe, pour que les sélections de points servent à tous les zooms
        pad = NEAR_MAX_PX + 2
        params = replace(self.params, scale=1, pad=pad)
        idx = self._near_cache.get(pts, None, pts, params, z, x, y)
        if not len(idx):
            return None
        px, py = self._lonlat_to_pixel(pts.lon[idx] / COORD_SCALE, pts.lat[idx] / COORD_SCALE, z)
        xy = np.round(np.c_[px - (x * TILE_SIZE - pad), py - (y * TILE_SIZE - pad)] * fine).astype(np.int32)
        cut = (np.diff(idx) != 1) | (np.diff(pts.seg[idx]) != 0)
        # points confondus au pixel près : inutiles, sauf aux bouts de chaque portion
        keep = np.r_[True, cut | (np.diff(xy, axis=0) != 0).any(axis=1)]
        part = np.cumsum(np.r_[0, cut])[keep]
        xy = xy[keep]
        lines = Image.new("L", ((TILE_SIZE + 2 * pad) * fine,) * 2, 255)
        draw = ImageDraw.Draw(lines)
        for run in np.split(xy, np.flatnonzero(np.diff(part)) + 1):
            if len(run) == 1:
                draw.point(run.ravel().tolist(), fill=0)
            else:
                draw.line(run.ravel().tolist(), fill=0)
        window = (slice(pad * fine, (pad + TILE_SIZE) * fine),) * 2

        def enlarge(a):
            return a.repeat(scale // fine, axis=0).repeat(scale // fine, axis=1)
        if not directions:
            near = ndimage.distance_transform_edt(np.asarray(lines))[window] <= half * fine
            return enlarge(near) if near.any() else None
        gap, (row, col) = ndimage.distance_transform_edt(np.asarray(lines), return_indices=True)
        gap = gap[window]
        near = gap <= half * fine
        if not near.any():
            return None
        rows, cols = np.ogrid[window]
        away = np.maximum(gap, 1e-6)
        return tuple(enlarge(a) for a in (near, gap / (half * fine), (row[window] - rows) / away, (col[window] - cols) / away))

    def hd_tile(self, z, x, y, key=None):
        """Fichier de la tuile @2x (512 px), calculée à la première demande puis gardée. Elle
        porte la date de la tuile normale dont elle est le double : dès que celle-ci est
        recalculée, la date diffère et la version @2x est refaite. None si la tuile est vide."""
        path = self.tile_path(z, x, y, key)
        folder = self.tiles_dir / HD_DIR / (path.relative_to(self.tiles_dir) if key is not None
                                            else Path("all") / path.relative_to(self.tiles_dir)).parent
        hd = folder / path.name
        try:
            stamp = path.stat().st_mtime_ns  # lu AVANT les points : jamais plus récent qu'eux
        except (FileNotFoundError, NotADirectoryError):
            return None

        def fresh():
            try:
                return hd.stat().st_mtime_ns == stamp
            except FileNotFoundError:
                return False
        if fresh():
            return hd
        with self._hd_slots:
            if fresh():
                return hd
            base = self.visible_points()
            pts = self._layer_points(base, key)
            params = self.layer_params(key).scaled(HD_SCALE)
            img = self._draw_tile(pts, params, z, x, y, self._hd_cache.get(base, key, pts, params, z, x, y))
            if img is None:
                return None
            self._write_tile(hd, img, stamp)
        return hd

    def tile_path(self, z, x, y, key=None) -> Path:
        return _tile_path(self.layer_dir(key), z, x, y)

    def get_tile_path(self, z, x, y, key=None):
        p = self.tile_path(z, x, y, key)
        return p if p.exists() else None

    @staticmethod
    def _write_tile(path: Path, img: Image.Image, mtime_ns=None):
        # écriture dans un fichier temporaire puis renommage atomique : une requête
        # concurrente lit l'ancienne ou la nouvelle tuile, jamais une tuile à moitié écrite
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
        # compress_level=3 : sur une image à palette, presque aussi compact que 6 (~2 %)
        # et ~2 fois plus rapide ; optimize=True essaierait plusieurs réglages par tuile
        _save_png(img, tmp, compress_level=3)
        if mtime_ns is not None:
            os.utime(tmp, ns=(mtime_ns, mtime_ns))
        os.replace(tmp, path)

    @staticmethod
    def _lonlat_to_pixel(lon, lat, zoom):
        lat_rad = np.radians(np.clip(lat, -MAX_LAT, MAX_LAT))
        n = 2 ** zoom
        x = (lon + 180.0) / 360.0 * n * TILE_SIZE
        y = (1.0 - np.log(np.tan(lat_rad) + 1.0 / np.cos(lat_rad)) / math.pi) / 2.0 * n * TILE_SIZE
        return x, y

    # ---------- consultation (admin) ----------

    def _read(self, sql, args=()):
        with self._read_lock:
            return self._read_conn.execute(sql, args).fetchall()

    def stats(self) -> dict:
        by_status = dict(self._read("SELECT ok, COUNT(*) FROM ingested_files GROUP BY ok"))
        return {
            "files": sum(by_status.values()),
            "files_ok": by_status.get(1, 0),
            "files_failed": by_status.get(0, 0),
            "files_legacy": by_status.get(2, 0),
            "files_duplicate": by_status.get(3, 0),
            "segments": self._read("SELECT COUNT(*) FROM segments")[0][0],
            "points": self.point_count,
            "tiles": self.tile_count(),
            "data_bounds": self.data_bounds(),
        }

    def tile_count(self, max_age=30.0) -> int:
        at, count = self._tile_count_cache
        if time.monotonic() - at > max_age:
            hd = self.tiles_dir / HD_DIR  # simple cache, rempli par les visites : pas compté
            count = sum(1 for p in self.tiles_dir.rglob("*.png") if hd not in p.parents)
            self._tile_count_cache = (time.monotonic(), count)
        return count

    def data_bounds(self):
        """[ouest, sud, est, nord] de l'essentiel des points (centiles 0,5-99,5 % pour
        ignorer les points GPS aberrants), ou None sans données."""
        pts = self.visible_points()
        key, bounds = self._bounds_cache
        if key is pts:
            return bounds
        bounds = None
        if len(pts):
            lo_lon, hi_lon = np.percentile(pts.lon, [0.5, 99.5]) / COORD_SCALE
            lo_lat, hi_lat = np.percentile(pts.lat, [0.5, 99.5]) / COORD_SCALE
            bounds = [float(lo_lon), float(lo_lat), float(hi_lon), float(hi_lat)]
        self._bounds_cache = (pts, bounds)
        return bounds

    def home(self):
        """(lat, lon) du milieu de la région la plus fréquentée, None sans données. Volontairement
        grossier (maille d'un demi-degré) : ne dit rien d'une adresse."""
        pts = self.visible_points()
        key, home = self._home_cache
        if key is pts:
            return home
        home = None
        if len(pts):
            size = int(HOME_CELL_DEG * COORD_SCALE)
            cells, counts = np.unique(np.stack([pts.lat // size, pts.lon // size]), axis=1, return_counts=True)
            home = [(float(v) + 0.5) * HOME_CELL_DEG for v in cells[:, counts.argmax()]]
        self._home_cache = (pts, home)
        return home

    # ---------- temps écoulé depuis le dernier passage ----------

    def forgotten_years(self):
        """Durées proposées : celles où au moins une activité datée est plus ancienne."""
        pts = self.visible_points()
        dated = pts.year > 0
        if not dated.any():
            return []
        oldest = int((pts.year[dated].astype(np.int64) * 1000 + pts.day[dated]).min())
        return [n for n in FORGOTTEN_YEARS if oldest < _years_ago(n)]

    def _past_points(self, kind, years):
        limit = _years_ago(years)
        with self._past_lock:
            base = self.visible_points()
            if self._past[0] is not base:
                self._past = (base, OrderedDict(), OrderedDict())
            _, cache, tiles = self._past
            if (kind, limit) not in cache:
                # sans date, impossible de dire qu'on n'y est pas repassé : comptée comme récente
                recent = (base.year == 0) | (base.year.astype(np.int64) * 1000 + base.day >= limit)
                cache[kind, limit] = base.subset(recent) if kind == "recent" \
                    else Points(*novelty.new_paths(base.seg, base.lat, base.lon, ~recent))
                while len(cache) > 6:
                    cache.popitem(last=False)
            cache.move_to_end((kind, limit))
            return cache[kind, limit], limit, tiles

    def recent_points(self, years) -> Points:
        """Traces des `years` dernières années."""
        return self._past_points("recent", years)[0]

    def forgotten_tile(self, years, z, x, y, scale=1):
        """PNG des chemins où l'on n'est pas repassé depuis `years` ans, None si la tuile est vide.
        Calculée à la demande : la limite avance d'un jour à l'autre."""
        if not self.params.min_zoom <= z <= self.params.max_zoom:
            return None
        pts, limit, tiles = self._past_points("forgotten", years)
        key = (limit, z, x, y, scale)
        with self._past_lock:
            if key in tiles:
                tiles.move_to_end(key)
                return tiles[key]
        png = None
        if len(pts):
            params = self.params.scaled(scale) if scale > 1 else self.params
            with self._hd_slots:
                img = self._draw_tile(pts, params, z, x, y, self._past_selection.get(pts, None, pts, params, z, x, y))
            if img is not None:
                buf = io.BytesIO()
                _save_png(img, buf, compress_level=1)
                png = buf.getvalue()
        with self._past_lock:
            tiles[key] = png
            while len(tiles) > 400:
                tiles.popitem(last=False)
        return png

    def passes(self, lat, lon, radius_m) -> dict:
        """Activités passant à moins de radius_m d'un point : combien, quand, quels sports. Rien
        dans une zone masquée, comme si aucune trace n'y existait."""
        pts = self.pts
        kx, ky = 111_320 * math.cos(math.radians(lat)), 111_130
        nothing = {"count": 0, "first": None, "last": None, "years": [], "sports": {}, "items": []}
        for z_lat, z_lon, z_radius in (z["hidden"] for z in self.zones):
            if math.hypot((lon - z_lon) * kx, (lat - z_lat) * ky) < z_radius:
                return nothing
        dx, dy = radius_m / kx, radius_m / ky
        idx = self._select(pts, _indices(len(pts)), lon - dx, lat - dy, lon + dx, lat + dy)
        if not len(idx):
            return nothing
        x, y = (pts.lon[idx] / COORD_SCALE - lon) * kx, (pts.lat[idx] / COORD_SCALE - lat) * ky
        seg, near = pts.seg[idx], np.hypot(x, y) <= radius_m
        if len(idx) > 1:  # distance au tronçon, pas seulement à ses points : ils sont parfois espacés
            linked = (np.diff(idx) == 1) & (seg[1:] == seg[:-1])
            ux, uy = np.diff(x), np.diff(y)
            t = np.clip(-(x[:-1] * ux + y[:-1] * uy) / np.maximum(ux ** 2 + uy ** 2, 1e-9), 0, 1)
            near[:-1] |= linked & (np.hypot(x[:-1] + t * ux, y[:-1] + t * uy) <= radius_m)
        found, first = np.unique(seg[near], return_index=True)
        if not len(found):
            return nothing
        # une activité en pause donne plusieurs segments : on compte les fichiers
        files = {}
        for i in range(0, len(found), 900):
            part = [int(v) for v in found[i:i + 900]]
            files.update(self._read(f"SELECT seg_id, path FROM segments WHERE seg_id IN ({','.join('?' * len(part))})", part))
        names, seen = {code: name for name, code in SPORTS.items()}, {}
        for s, at in zip(found.tolist(), idx[near][first].tolist()):
            seen.setdefault(files.get(s, s), (int(pts.year[at]), int(pts.day[at]), names.get(int(pts.sport[at]), ""), s))
        dated = sorted((y, d) for y, d, *_ in seen.values() if y and d)
        sports = Counter(s for _, _, s, _ in seen.values() if s)

        def iso(when):
            return (datetime(when[0], 1, 1) + timedelta(days=when[1] - 1)).date().isoformat()
        recent = sorted(seen.items(), key=lambda kv: kv[1][:2], reverse=True)[:PASSES_LISTED]
        km = {}
        if recent:
            km = dict(self._read(f"SELECT path, length_m FROM ingested_files WHERE path IN ({','.join('?' * len(recent))})", [str(p) for p, _ in recent]))
        items = [{"id": s, "date": iso((y, d)) if y and d else None, "sport": sport, "km": round(km[p] / 1000, 1) if km.get(p) else None}
                 for p, (y, d, sport, s) in recent]
        return {"count": len(seen), "items": items, "first": iso(dated[0]) if dated else None, "last": iso(dated[-1]) if dated else None,
                "years": sorted(Counter(y for y, _ in dated).items()), "sports": dict(sports.most_common())}

    def track(self, seg_id):
        """Tracé de l'activité à laquelle appartient un segment, hors zones masquées : liste de
        morceaux [[lat, lon]…]. None si elle est inconnue."""
        segs = [r[0] for r in self._read("SELECT seg_id FROM segments WHERE path = (SELECT path FROM segments WHERE seg_id = ?)", (seg_id,))]
        pts = self.pts
        mine = pts.subset(np.isin(pts.seg, segs or [seg_id]))
        for zone in self.zones:
            cut = privacy.cut_disc(mine.seg, mine.lat, mine.lon, zone["hidden"]) if len(mine) else None
            if cut is not None:
                mine = Points(*cut[:3])
        if not len(mine):
            return None
        out = []
        for idx in np.split(np.arange(len(mine)), np.flatnonzero(np.diff(mine.seg)) + 1):
            line = np.stack([mine.lat[idx], mine.lon[idx]], axis=1) / COORD_SCALE
            if len(line) > 1:
                out.append(np.round(line[simplify_track(line, TIMELINE_TOLERANCE_M)], 5).tolist())
        return out

    def year_totals(self, year):
        """(activités, mètres) d'une année, doublons exclus."""
        return self._read("SELECT COUNT(*), COALESCE(SUM(length_m), 0) FROM ingested_files WHERE ok = 1 AND year = ?", (year,))[0]

    def timeline(self, year) -> dict:
        """Traces d'une année dans l'ordre des jours, pour l'animation de la carte. Tirées des
        points visibles : une zone masquée l'est aussi ici. Chaque trace est allégée et codée
        en 1e-5 degré (~1 m) : premier point, puis écarts d'un point au suivant."""
        with self._timeline_lock:
            base = self.visible_points()
            cached_base, cache = self._timeline_cache
            if cached_base is not base:
                cache = OrderedDict()
                self._timeline_cache = (base, cache)
            if year not in cache:
                pts = self._layer_points(base, year)
                names = {code: name for name, code in SPORTS.items()}
                tracks = []
                for idx in np.split(np.arange(len(pts)), np.flatnonzero(np.diff(pts.seg)) + 1):
                    if len(idx) < 2:
                        continue
                    line = np.stack([pts.lat[idx], pts.lon[idx]], axis=1)
                    line = line[simplify_track(line / COORD_SCALE, TIMELINE_TOLERANCE_M)]
                    e5 = np.round(line / 10).astype(np.int64)
                    first = idx[0]
                    tracks.append({"d": int(pts.day[first]) or 1, "s": names.get(int(pts.sport[first]), ""),
                                   "p": np.concatenate([e5[:1], np.diff(e5, axis=0)]).ravel().tolist()})
                tracks.sort(key=lambda t: t["d"])
                cache[year] = {"year": year, "days": datetime(year, 12, 31).timetuple().tm_yday, "tracks": tracks}
                while len(cache) > TIMELINE_CACHE_SIZE:
                    cache.popitem(last=False)
            cache.move_to_end(year)
            return cache[year]

    def list_files(self, query="", status="all", offset=0, limit=50) -> dict:
        where, args = [], []
        if query:
            where.append("path LIKE ?")
            args.append(f"%{query}%")
        codes = {v: k for k, v in FILE_STATUS.items()}
        if status in codes:
            where.append("ok = ?")
            args.append(codes[status])
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        total = self._read(f"SELECT COUNT(*) FROM ingested_files {clause}", args)[0][0]
        rows = self._read(
            f"SELECT path, ok, points, size, mtime, imported_at, error, dup_of FROM ingested_files {clause} "
            "ORDER BY imported_at IS NULL, imported_at DESC, path LIMIT ? OFFSET ?",
            args + [limit, offset],
        )
        return {
            "total": total,
            "items": [
                {"path": p, "name": os.path.basename(p), "status": FILE_STATUS.get(ok, "ok"), "points": pts,
                 "size": size, "mtime": mtime, "imported_at": at, "error": err,
                 "duplicate_of": os.path.basename(dup) if dup else None}
                for p, ok, pts, size, mtime, at, err, dup in rows
            ],
        }

    def failed_files(self):
        return [r[0] for r in self._read("SELECT path FROM ingested_files WHERE ok = 0")]

    def year_stats(self) -> dict:
        """{année: nombre d'activités importées} ; 0 = non datées, None = pas encore lues."""
        return dict(self._read("SELECT year, COUNT(*) FROM ingested_files WHERE ok = 1 GROUP BY year"))

    def sport_stats(self) -> dict:
        """{sport: nombre d'activités importées} ; "" = sport inconnu, None = pas encore lu."""
        return dict(self._read("SELECT sport, COUNT(*) FROM ingested_files WHERE ok = 1 GROUP BY sport"))


# ---------- rendu d'un groupe de tuiles (processus principal ou processus de rendu) ----------

def _tile_path(tiles_dir, z, x, y) -> Path:
    return Path(tiles_dir) / str(z) / str(x) / f"{y}.png"


def _values_of(seg, pairs, dtype):
    """Valeur de chaque point, d'après les couples (seg_id, valeur) ; 0 pour un segment
    inconnu (fichier importé par une très ancienne version)."""
    if not len(pairs) or not len(seg):
        return np.zeros(len(seg), dtype=dtype)
    pairs = np.array(pairs, dtype=np.int64)
    pairs = pairs[np.argsort(pairs[:, 0])]
    ids, values = pairs[:, 0], np.clip(pairs[:, 1], 0, np.iinfo(dtype).max)
    pos = np.minimum(np.searchsorted(ids, seg), len(ids) - 1)
    return np.where(ids[pos] == seg, values[pos], 0).astype(dtype)


def _clean_layer(layer_dir, written, skip=()):
    """Supprime les tuiles d'une couche qui n'ont pas été écrites par le dernier recalcul
    complet, puis les dossiers vides. `skip` : sous-dossiers à ne pas toucher (les autres
    couches, rangées dans le dossier de la couche globale)."""
    layer_dir = Path(layer_dir)
    if not layer_dir.is_dir():
        return
    entries = [p for p in layer_dir.rglob("*") if p.relative_to(layer_dir).parts[0] not in skip]
    for f in entries:
        if not f.is_file():
            continue
        try:
            key = (int(f.parent.parent.name), int(f.parent.name), int(f.name.split(".")[0]))
        except ValueError:
            key = None
        if f.suffix != ".png" or key not in written:
            f.unlink(missing_ok=True)
    for d in sorted((d for d in entries if d.is_dir()), reverse=True):
        if not any(d.iterdir()):
            d.rmdir()


def _ancestor(tile, z):
    tz, x, y = tile
    return z, x >> (tz - z), y >> (tz - z)


def _render_tile_group(pts, params, tiles_dir, tiles, advance=None):
    """Rend les tuiles zoom par zoom, du plus petit au plus grand. Les points retenus
    pour une tuile sont filtrés parmi ceux de sa tuile mère au zoom précédent (la zone
    d'une tuile fille est incluse dans celle de sa mère) : le coût d'une tuile dépend
    des points de sa zone, et non de tous ceux de la région, ce qui évite qu'une zone
    très fréquentée ralentisse fortement le calcul aux grands zooms. Retourne les tuiles
    écrites (non vides)."""
    all_idx = None
    selections = {}  # (z, x, y) -> indices des points nécessaires à la tuile

    def selection(z, x, y):
        nonlocal all_idx
        key = (z, x, y)
        if key not in selections:
            if z <= params.min_zoom:
                if all_idx is None:
                    all_idx = _indices(len(pts))
                source = all_idx
            else:
                source = selection(z - 1, x >> 1, y >> 1)
            selections[key] = HeatmapEngine._select(pts, source, *HeatmapEngine._canvas_bounds(params, z, x, y))
        return selections[key]

    written = set()
    current_zoom = None
    for z, x, y in sorted(tiles):
        if z != current_zoom:
            # nouveau zoom : seules les sélections du zoom précédent servent encore
            for key in [k for k in selections if k[0] < z - 1]:
                del selections[key]
            current_zoom = z
        out = _tile_path(tiles_dir, z, x, y)
        img = HeatmapEngine._draw_tile(pts, params, z, x, y, selection(z, x, y))
        if img is None:
            out.unlink(missing_ok=True)
        else:
            HeatmapEngine._write_tile(out, img)
            written.add((z, x, y))
        if advance:
            advance()
    return written


_worker_pts = None


def _worker_init(points_dir):
    global _worker_pts
    _worker_pts = Points(*(np.load(os.path.join(points_dir, f"{name}.npy"), mmap_mode="r")
                           for name in ("seg", "lat", "lon")))


def _worker_render(params, tiles_dir, tiles):
    return _render_tile_group(_worker_pts, params, tiles_dir, tiles)
