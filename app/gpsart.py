"""
Parcours en forme de dessin (« GPS art ») : à partir d'un départ, d'une forme et d'une distance,
cherche les boucles réelles qui la dessinent le mieux. Les chemins viennent d'OpenStreetMap
(osm.py), la recherche elle-même est en C++ (native/gpsart.cpp).
"""
import ctypes
import hashlib
import io
import logging
import math
import secrets
import shutil
import subprocess
import tempfile
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.sax.saxutils import escape

import mercantile
import numpy as np
from PIL import Image
from scipy import ndimage
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

from . import elevation, lettering, novelty, osm, vectiles
from .heatmap import HeatmapEngine
from .jobs import JobCancelled

log = logging.getLogger("gpsart")

KM = (2, 25)
MAX_ROUTES = 5
PATH_CAP = 60_000
OUTLINE = 200  # points du dessin renvoyés à la carte
ROTATION = 0.32  # radians : au-delà, un cœur ou un sapin paraît couché
TEXT_ROTATION = 0.2
START_REACH_M = 400
KEEP_JOBS = 5
TERRAINS = ("any", "trail", "road")
MAX_VIA = 3
VIA_REACH_M = 250
CLIMB = (0, 2500)
PREFERENCES = ("popular", "unseen", "none")
M_LAT = 111_130.0


# ---------- formes ----------

def _smooth(p, n=8):
    """Courbe fermée passant par tous les points (Catmull-Rom)."""
    p = np.array(p, dtype=np.float64)
    a, b, c, d = np.roll(p, 1, axis=0), p, np.roll(p, -1, axis=0), np.roll(p, -2, axis=0)
    t = np.linspace(0, 1, n, endpoint=False)[:, None, None]
    curve = .5 * (2 * b + (c - a) * t + (2 * a - 5 * b + 4 * c - d) * t ** 2 + (3 * b - 3 * c + d - a) * t ** 3)
    return curve.transpose(1, 0, 2).reshape(-1, 2)


def _mirror(right):
    return [*right, *[(-x, y) for x, y in reversed(right) if abs(x) > 1e-9]]


def _shapes():
    t = np.linspace(0, 2 * np.pi, 120, endpoint=False)
    heart = np.c_[16 * np.sin(t) ** 3, 13 * np.cos(t) - 5 * np.cos(2 * t) - 2 * np.cos(3 * t) - np.cos(4 * t)]
    a = np.pi / 2 + np.arange(10) * np.pi / 5
    star = np.c_[np.cos(a), np.sin(a)] * np.where(np.arange(10) % 2, 0.45, 1.0)[:, None]
    fish = np.c_[np.sin(t) ** 2 / np.sqrt(2) - np.cos(t), np.cos(t) * np.sin(t)] * [1, 1.15]
    cat = np.array([(-1, 1.35), (-.45, .8), (.45, .8), (1, 1.35), (1.1, .1), (.75, -.6), (0, -.95), (-.75, -.6), (-1.1, .1)])
    side = [(.55, .75), (.28, .75), (.8, 0), (.42, 0), (1.05, -.8), (.2, -.8), (.2, -1.15)]
    tree = np.array([(0, 1.5), *side, *[(-x, y) for x, y in reversed(side)]])
    outer, inner = np.radians(np.linspace(55, 305, 60)), np.radians(np.linspace(283, 77, 45))
    moon = np.r_[np.c_[np.cos(outer), np.sin(outer)], np.c_[.45 + .84 * np.cos(inner), .84 * np.sin(inner)]]
    rabbit = _smooth(_mirror([(0, .55), (.2, .6), (.3, 1.2), (.45, 1.75), (.68, 1.7), (.7, 1.2), (.55, .5), (.85, .1), (.85, -.4), (.5, -.85), (0, -1)]))
    duck = _smooth([(-1.35, .62), (-1, .78), (-.85, 1.1), (-.5, 1.25), (-.15, 1.05), (-.08, .7), (-.2, .35), (.1, .15), (.6, .2), (1, .35),
                    (1.4, .6), (1.3, .05), (1, -.5), (.4, -.75), (-.3, -.75), (-.8, -.45), (-.95, -.05), (-.8, .35), (-.95, .52)])
    butterfly = _smooth(_mirror([(0, .35), (.25, .75), (.75, 1.1), (1.25, .95), (1.2, .4), (.75, .02), (1, -.3), (.9, -.8), (.5, -.95), (.2, -.55), (0, -.4)]))
    whale = _smooth([(-1.5, 0), (-1.3, .5), (-.7, .75), (0, .65), (.6, .25), (1.05, .15), (1.2, .55), (.95, 1), (1.35, .85), (1.75, 1),
                     (1.5, .5), (1.35, -.05), (.9, -.5), (.2, -.75), (-.7, -.75), (-1.3, -.5)])
    dino = np.array([(-1.6, .95), (-1.45, 1.25), (-1, 1.3), (-.75, 1.05), (-.55, .35), (-.1, .55), (.4, .5), (.8, .15), (1.7, -.25), (.95, -.25),
                     (.7, -.4), (.7, -1), (.35, -1), (.3, -.5), (-.3, -.5), (-.35, -1), (-.7, -1), (-.75, -.3), (-1, .3), (-1.1, .85)])
    circle = np.c_[np.cos(t), np.sin(t)]
    flower = circle * (1 + .32 * np.cos(5 * (t - np.pi / 2)))[:, None]
    clover = circle * (.25 + np.abs(np.cos(1.5 * (t - np.pi / 2))) ** .6)[:, None]
    half = np.linspace(0, np.pi, 30)
    mushroom = np.r_[np.c_[1.15 * np.cos(half), 1.05 * np.sin(half)], [(-1, -.18), (-.32, -.18), (-.42, -1), (.42, -1), (.32, -.18), (1, -.18)]]
    house = np.array([(-1.2, .2), (0, 1.2), (.45, .82), (.45, 1.15), (.75, 1.15), (.75, .57), (1.2, .2), (.9, .2), (.9, -1), (-.9, -1), (-.9, .2)])
    boat = np.array([(-1.3, -.4), (-.05, -.4), (-.05, 1.3), (1.05, -.2), (.1, -.2), (.1, -.4), (1.4, -.4), (.95, -1), (-.85, -1)])
    rocket = np.array(_mirror([(0, 1.6), (.3, 1.2), (.42, .7), (.42, -.1), (.85, -.6), (.85, -1.05), (.35, -.75), (0, -1.2)]))
    bolt = np.array([(.25, 1.4), (-.75, -.15), (-.1, -.15), (-.45, -1.4), (.8, .35), (.12, .35), (.75, 1.4)])
    crown = np.array([(-1.2, .75), (-.6, .1), (0, 1), (.6, .1), (1.2, .75), (.95, -.8), (-.95, -.8)])
    head, body = np.radians(np.linspace(-52, 232, 30)), np.radians(np.linspace(130, 410, 40))
    snowman = np.r_[np.c_[.5 * np.cos(head), .75 + .5 * np.sin(head)], np.c_[.85 * np.cos(body), .85 * np.sin(body) - .4]]
    infinity = np.c_[1.4 * np.cos(t), 1.6 * np.sin(t) * np.cos(t)] / (1 + np.sin(t) ** 2)[:, None]
    return {"heart": heart, "star": star, "cat": cat, "rabbit": rabbit, "duck": duck, "fish": fish, "whale": whale, "butterfly": butterfly,
            "dino": dino, "flower": flower, "clover": clover, "mushroom": mushroom, "tree": tree, "snowman": snowman, "moon": moon,
            "bolt": bolt, "house": house, "boat": boat, "rocket": rocket, "crown": crown, "infinity": infinity}


def _normalized(points):
    points = points - (points.min(axis=0) + points.max(axis=0)) / 2
    return points / np.abs(points).max()


SHAPES = {k: _normalized(v) for k, v in _shapes().items()}


def from_drawing(points, closed=True):
    """Dessin à main levée -> tracé régulier et débarrassé des tremblements, refermé si demandé."""
    p = np.asarray(points, dtype=np.float64)
    if p.ndim != 2 or p.shape[1] != 2 or not (3 if closed else 2) <= len(p) <= 2000 or not np.isfinite(p).all() or np.abs(p).max() > 1e6:
        raise ValueError("Dessin invalide")
    if closed:
        p = np.r_[p, p[:1]]
    length = np.r_[0, np.cumsum(np.hypot(*np.diff(p, axis=0).T))]
    extent = np.ptp(p, axis=0).max()
    if extent <= 0 or closed and np.ptp(p, axis=0).min() < extent * 0.05:
        raise ValueError("Dessin trop plat : trace une forme qui se referme")
    if length[-1] > extent * 15:
        raise ValueError("Dessin trop compliqué : essaie une forme plus simple")
    at = np.linspace(0, length[-1], 240, endpoint=not closed)
    p = np.c_[np.interp(at, length, p[:, 0]), np.interp(at, length, p[:, 1])]
    return _normalized(ndimage.gaussian_filter1d(p, 1.0, axis=0, mode="wrap" if closed else "nearest"))


def _reach(shape, closed, rotation, target_m):
    """Cadre (ouest, sud, est, nord, en mètres depuis le départ) de toutes les poses à essayer."""
    line = np.r_[shape, shape[:1]] if closed else shape
    scale = 1.06 * target_m / np.hypot(*np.diff(line, axis=0).T).sum()
    anchors = shape if closed else shape[[0, -1]]
    boxes = []
    for a in np.linspace(-rotation, rotation, 7):
        turned = shape @ np.array([[math.cos(a), math.sin(a)], [-math.sin(a), math.cos(a)]]) * scale
        base = anchors @ np.array([[math.cos(a), math.sin(a)], [-math.sin(a), math.cos(a)]]) * scale
        boxes.append([*(turned.min(axis=0) - base.max(axis=0)), *(turned.max(axis=0) - base.min(axis=0))])
    boxes = np.array(boxes)
    margin = 300 if closed else 500
    return (*(boxes[:, :2].min(axis=0) - margin), *(boxes[:, 2:].max(axis=0) + margin))


# ---------- moteur C++ ----------

_lib_lock = threading.Lock()
_lib = None


def _library():
    """Bibliothèque de l'image Docker, sinon compilée à la volée depuis le code source."""
    global _lib
    with _lib_lock:
        if _lib is None:
            built = Path(__file__).with_name("libgpsart.so")
            source = Path(__file__).resolve().parent.parent / "native" / "gpsart.cpp"
            if not built.exists():
                compiler = shutil.which("g++") or shutil.which("c++")
                if not compiler or not source.exists():
                    raise RuntimeError("moteur de parcours absent")
                digest = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
                built = Path(tempfile.gettempdir()) / f"gpsart-{digest}-{secrets.token_hex(4)}.so"
                subprocess.run([compiler, "-std=c++17", "-O3", "-fno-math-errno", "-fno-trapping-math", "-shared", "-fPIC", "-pthread",
                                str(source), "-o", str(built)], check=True, capture_output=True, timeout=300)
                _lib = ctypes.CDLL(str(built))
                built.unlink()
            else:
                _lib = ctypes.CDLL(str(built))
        return _lib


def available():
    try:
        _library()
        return True
    except Exception as e:
        log.warning("Dessin de parcours indisponible : %s", e)
        return False


def search(x, y, edges, length, weight, liked, shape, closed, retraced, start, target_m, rotation, threads, state):
    """Meilleurs parcours : liste de {length, gap, liked, path (indices), outline (x, y)}."""
    f, i = np.float32, np.int32

    def ptr(a, kind):
        return a.ctypes.data_as(ctypes.POINTER(kind))

    x, y, length, weight, liked = (np.ascontiguousarray(v, dtype=f) for v in (x, y, length, weight, liked))
    a, b = (np.ascontiguousarray(edges[:, k], dtype=i) for k in (0, 1))
    shape = np.ascontiguousarray(shape, dtype=np.float64)
    metrics, outline = np.zeros((MAX_ROUTES, 4), dtype=f), np.zeros((MAX_ROUTES, OUTLINE, 2), dtype=f)
    sizes, paths = np.zeros(MAX_ROUTES, dtype=i), np.zeros((MAX_ROUTES, PATH_CAP), dtype=i)
    cf, ci = ctypes.c_float, ctypes.c_int
    fn = _library().gpsart_search
    fn.restype = ci
    n = fn(ci(len(x)), ptr(x, cf), ptr(y, cf), ci(len(a)), ptr(a, ci), ptr(b, ci), ptr(length, cf), ptr(weight, cf), ptr(liked, cf),
           ci(len(shape)), ptr(shape, ctypes.c_double), ci(int(start)), cf(target_m), ci(int(closed)), cf(retraced), cf(rotation), ci(threads), ptr(state, ci),
           ci(MAX_ROUTES), ci(PATH_CAP), ptr(metrics, cf), ptr(sizes, ci), ptr(paths, ci), ci(OUTLINE), ptr(outline, cf))
    if n < 0:
        raise JobCancelled()
    return [{"length": float(m[0]), "gap": float(m[1]), "liked": float(m[2]), "path": paths[k, :sizes[k]].copy(), "outline": outline[k].copy()}
            for k, m in enumerate(metrics[:n])]


def planarize(seg, level, ends, tolerance):
    """Réseau (carrefours, arêtes, trait d'origine de chaque arête) formé par des traits."""
    seg = np.ascontiguousarray(seg, dtype=np.float64)
    level, ends = np.ascontiguousarray(level, dtype=np.int8), np.ascontiguousarray(ends, dtype=np.uint8)
    fn, count = _library().planarize, ctypes.c_int()
    fn.restype = ctypes.c_int
    room = 4 * len(seg) + 1000
    while True:  # de longs traits très croisés demandent plus de place
        nodes, edges, source = np.zeros((room, 2)), np.zeros((room, 2), dtype=np.int32), np.zeros(room, dtype=np.int32)
        n = fn(ctypes.c_int(len(seg)), *(v.ctypes.data_as(ctypes.c_void_p) for v in (seg, level, ends)), ctypes.c_double(tolerance),
               ctypes.c_int(room), nodes.ctypes.data_as(ctypes.c_void_p), ctypes.byref(count),
               ctypes.c_int(room), edges.ctypes.data_as(ctypes.c_void_p), source.ctypes.data_as(ctypes.c_void_p))
        if n >= 0:
            break
        if room > 30_000_000:
            raise RuntimeError("réseau de rues trop dense")
        room *= 4
    return nodes[:count.value].copy(), edges[:n].copy(), source[:n].copy()


def search_loops(x, y, edges, length, weight, fresh, liked, start, target_m, threads, state, heights=None, climb=0, via=()):
    """Boucles passant par le plus de chemins nouveaux : liste de {length, fresh, path (indices)}."""
    heights = np.zeros(len(x)) if heights is None else heights
    x, y, length, weight, fresh, liked, heights = (np.ascontiguousarray(v, dtype=np.float32) for v in (x, y, length, weight, fresh, liked, heights))
    via = np.ascontiguousarray(via, dtype=np.int32)
    a, b = (np.ascontiguousarray(edges[:, k], dtype=np.int32) for k in (0, 1))
    metrics, sizes = np.zeros((MAX_ROUTES, 4), dtype=np.float32), np.zeros(MAX_ROUTES, dtype=np.int32)
    paths = np.zeros((MAX_ROUTES, PATH_CAP), dtype=np.int32)
    cf, ci = ctypes.c_float, ctypes.c_int

    def ptr(v):
        return v.ctypes.data_as(ctypes.POINTER(cf if v.dtype == np.float32 else ci))
    fn = _library().discovery_search
    fn.restype = ci
    n = fn(ci(len(x)), ptr(x), ptr(y), ci(len(a)), ptr(a), ptr(b), ptr(length), ptr(weight), ptr(fresh), ptr(liked), ptr(heights), cf(climb), ci(len(via)), ptr(via),
           ci(int(start)), cf(target_m), ci(threads), ptr(state), ci(MAX_ROUTES), ci(PATH_CAP), ptr(metrics), ptr(sizes), ptr(paths))
    if n < 0:
        raise JobCancelled()
    return [{"length": float(m[0]), "fresh": float(m[1]), "path": paths[k, :sizes[k]].copy()} for k, m in enumerate(metrics[:n])]


# ---------- préférences ----------

def strava_heat(relay, lat, lon, progress):
    """Fréquentation Strava (0 à 1) en chaque point, None si la source ne répond pas."""
    z = 14 if max(np.ptp(lat) * M_LAT, np.ptp(lon) * M_LAT * math.cos(math.radians(lat[0]))) < 9000 else 13
    fx = (lon + 180) / 360 * 2 ** z
    s = np.sin(np.radians(lat))
    fy = (0.5 - np.log((1 + s) / (1 - s)) / (4 * np.pi)) * 2 ** z
    tx, ty = fx.astype(int), fy.astype(int)
    tiles = np.unique(np.c_[tx, ty], axis=0)
    progress.phase("strava", len(tiles))
    heat, got = np.full(len(lat), 0.25), 0

    def fetch(t):
        try:
            progress.check_cancel()
            found = relay.tile(z, int(t[0]), int(t[1]))
            return np.array(Image.open(io.BytesIO(found[0])).convert("RGBA"), dtype=np.float32) if found else None
        except Exception:
            return None

    with ThreadPoolExecutor(4) as pool:
        for t, img in zip(tiles, pool.map(fetch, tiles)):
            progress.advance()
            if img is None or img.shape[0] != img.shape[1]:
                continue
            got += 1
            # éclat de la couleur, sur quelques pixels : la trace n'est jamais pile sur la rue
            size = img.shape[0]
            glow = ndimage.maximum_filter(img[..., :3].max(axis=2) * img[..., 3] / 255 ** 2, size=max(size // 100, 3))
            here = (tx == t[0]) & (ty == t[1])
            px, py = ((fx[here] % 1) * size).astype(int), ((fy[here] % 1) * size).astype(int)
            heat[here] = np.clip((glow[py, px] - 0.35) / 0.65, 0, 1)
    return heat if got else None


def already_taken(points, lat, lon):
    """Vrai là où une de ses traces visibles passe à moins d'une trentaine de mètres."""
    margin = 0.003
    index = HeatmapEngine._select(points, np.arange(len(points)), lon.min() - margin, lat.min() - margin,
                                  lon.max() + margin, lat.max() + margin)
    if not len(index):
        return np.zeros(len(lat), dtype=bool)
    # un point écarté couperait la trace en deux : on ne relie que des points voisins à l'origine
    seg = np.cumsum(np.r_[0, (np.diff(index) != 1) | (np.diff(points.seg[index]) != 0)])
    known = np.unique(np.concatenate([np.unique(novelty._cells(x, y))
                                      for _, x, y in novelty._resample(seg, points.lat[index], points.lon[index])]))
    x, y = novelty._mercator(lat * 1e6, lon * 1e6)
    seen = np.zeros(len(lat), dtype=bool)
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            c = novelty._cells(x, y, dx, dy)
            seen |= known[np.minimum(np.searchsorted(known, c), len(known) - 1)] == c
    return seen


# ---------- recherche complète ----------

class RouteError(Exception):
    """Échec à expliquer à l'utilisateur : `code` est traduit par la page de la carte."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Network:
    """Chemins à pied autour d'un départ, en mètres depuis lui, réduits à ce qu'on peut rejoindre."""

    def __init__(self, paths, lat, lon, box, progress):
        self.lat, self.lon = lat, lon
        self.m_lon = m_lon = M_LAT * 1.0017 * math.cos(math.radians(lat))
        west, south, east, north = box
        try:
            nlat, nlon, edges, weight, kind = paths.load(lat + south / M_LAT, lon + west / m_lon, lat + north / M_LAT, lon + east / m_lon, progress)
        except osm.AreaTooLarge:
            raise RouteError("large")
        except osm.OsmError as e:
            log.warning("Chemins OpenStreetMap indisponibles : %s", e)
            raise RouteError("paths")
        if not len(edges):
            raise RouteError("nothing")
        # seul le réseau relié au départ compte (pas une allée close, ni l'autre rive sans pont)
        _, group = connected_components(coo_matrix((np.ones(len(edges)), edges.T), shape=(len(nlat),) * 2), directed=False)
        self.x, self.y = (nlon - lon) * m_lon, (nlat - lat) * M_LAT
        near = np.hypot(self.x, self.y)
        main = np.bincount(group[edges[:, 0]]).argmax()
        self.joined = group == main
        near[~self.joined] = np.inf
        self.start = int(near.argmin())
        if near[self.start] > START_REACH_M:
            raise RouteError("start")
        kept = group[edges[:, 0]] == main
        self.edges, self.weight, self.kind = edges[kept], weight[kept], kind[kept]
        self.nlat, self.nlon = nlat, nlon
        a, b = self.edges.T
        self.length = np.hypot(self.x[a] - self.x[b], self.y[a] - self.y[b])
        self.mid_lat, self.mid_lon = (nlat[a] + nlat[b]) / 2, (nlon[a] + nlon[b]) / 2

    def nearest(self, lat, lon):
        """Carrefour ou point de chemin le plus proche, parmi ceux qu'on peut rejoindre."""
        d = np.hypot(self.x - (lon - self.lon) * self.m_lon, self.y - (lat - self.lat) * M_LAT)
        d[~self.joined] = np.inf
        at = int(d.argmin())
        if d[at] > VIA_REACH_M:
            raise RouteError("via")
        return at

    def terrain(self, wanted):
        """(gêne, attrait) de chaque voie selon le sol préféré."""
        trail = self.kind == osm.TRAIL
        if wanted == "trail":
            return np.where(trail, 0.75, 1.3), trail.astype(float)
        if wanted == "road":
            return np.where(trail, 1.6, 1.0), (~trail).astype(float)
        return np.ones(len(trail)), np.zeros(len(trail))

    def describe(self, path, ground):
        """Ce qui vaut pour tout parcours : tracé, part de chemins, dénivelé et profil."""
        if not hasattr(self, "_kinds"):
            self._kinds = {(int(a), int(b)): (k == osm.TRAIL, float(m)) for (a, b), k, m in zip(self.edges, self.kind.tolist(), self.length)}
        trail = total = 0.0
        for a, b in zip(path[:-1].tolist(), path[1:].tolist()):
            soft, m = self._kinds.get((min(a, b), max(a, b)), (False, 0.0))
            trail, total = trail + soft * m, total + m
        out = {"path": self.place(self.x[path], self.y[path]), "trail": round(trail / total, 2) if total else 0, "climb": None}
        if ground is not None:
            try:
                out.update(elevation.profile(ground, out["path"]))
            except elevation.ElevationError as e:
                log.warning("Altitudes indisponibles : %s", e)
        return out

    def place(self, px, py):
        return [[round(self.lat + float(v) / M_LAT, 6), round(self.lon + float(u) / self.m_lon, 6)] for u, v in zip(px, py)]


def find_loops(paths, lat, lon, km, points, relay, threads, progress, state, ground=None, climb=0, terrain="any", via=()):
    """Boucles de découverte : le plus possible de chemins jamais pris."""
    reach = min(0.34 * km * 1000 + 300, 6000)
    m_lon = M_LAT * math.cos(math.radians(lat))
    stops = [((b - lon) * m_lon, (a - lat) * M_LAT) for a, b in via]
    if any(math.hypot(*s) > km * 500 for s in stops):
        raise RouteError("far")  # même en ligne droite, l'aller-retour dépasse la distance voulue
    west, south = (min([-reach, *(s[i] - 400 for s in stops)]) for i in (0, 1))
    east, north = (max([reach, *(s[i] + 400 for s in stops)]) for i in (0, 1))
    net = Network(paths, lat, lon, (west, south, east, north), progress)
    through = [net.nearest(a, b) for a, b in via]
    heights = None
    if climb:
        try:
            heights = ground.at(net.nlat, net.nlon, progress)
        except elevation.ElevationError as e:
            log.warning("Altitudes indisponibles : %s", e)
            raise RouteError("elevation")
    fresh = 1.0 - already_taken(points, net.mid_lat, net.mid_lon)
    heat = strava_heat(relay, net.mid_lat, net.mid_lon, progress) if relay is not None and relay.enabled else None
    hard, suits = net.terrain(terrain)
    weight = net.weight * np.where(fresh > 0, 1.0, 2.2) * hard
    if heat is not None:  # entre deux rues nouvelles, celle que les autres coureurs choisissent
        weight = weight * (1.3 - 0.4 * heat)
    progress.phase("loops")
    loops = search_loops(net.x, net.y, net.edges, net.length, weight, fresh, 2 * suits + (heat if heat is not None else 0),
                         net.start, km * 1000, threads, state, heights, climb, through)
    if not loops:
        raise RouteError("nothing")
    new = {(int(a), int(b)): bool(f) for (a, b), f in zip(net.edges, fresh)}
    routes = []
    for r in loops:
        p = r["path"]
        flags = [new[(min(a, b), max(a, b))] for a, b in zip(p[:-1].tolist(), p[1:].tolist())]
        cuts = [0, *(i for i in range(1, len(flags)) if flags[i] != flags[i - 1]), len(flags)]
        routes.append({"km": round(r["length"] / 1000, 2), "fresh_km": round(r["fresh"] / 1000, 2), "back": 0,
                       **net.describe(p, ground),
                       # portions [nouvelle ?, premier point, dernier point]
                       "parts": [[flags[i], i, j] for i, j in zip(cuts, cuts[1:])]})
    return {"kind": "discover", "closed": True, "routes": routes}


def find_routes(paths, lat, lon, km, shape, prefer, points, relay, threads, progress, state, closed=True, retraced=0.0, rotation=ROTATION,
                ground=None, terrain="any"):
    net = Network(paths, lat, lon, _reach(shape, closed, rotation, km * 1000), progress)
    x, y, edges, weight, length, mlat, mlon, start = net.x, net.y, net.edges, net.weight, net.length, net.mid_lat, net.mid_lon, net.start
    liked, applied = np.zeros(len(edges)), "none"
    weight = weight * net.terrain(terrain)[0]
    if prefer == "popular" and relay.enabled:
        heat = strava_heat(relay, mlat, mlon, progress)
        if heat is not None:
            liked, weight, applied = heat, weight * (1.35 - 0.45 * heat), "popular"
    elif prefer == "unseen":
        liked = 1.0 - already_taken(points, mlat, mlon)
        weight, applied = weight * (1.5 - 0.5 * liked), "unseen"
    progress.phase("search")
    routes = search(x, y, edges, length, weight, liked, shape, closed, retraced, start, km * 1000, rotation, threads, state)
    if not routes:
        raise RouteError("nothing")

    def back(r):  # distance à vol d'oiseau entre l'arrivée et le départ
        a, b = r["path"][0], r["path"][-1]
        return round(math.hypot(x[a] - x[b], y[a] - y[b]))
    return {"kind": "drawing", "prefer": applied, "closed": closed, "routes": [{
        "km": round(r["length"] / 1000, 2), "gap": round(r["gap"]), "liked": round(r["liked"], 2), "back": back(r),
        **net.describe(r["path"], ground), "outline": net.place(*r["outline"].T)} for r in routes]}


def gpx(route, name):
    ele = route.get("ele")
    points = "".join(f'<trkpt lat="{a:.6f}" lon="{b:.6f}"' + (f"><ele>{ele[i]:.1f}</ele></trkpt>\n" if ele else "/>\n")
                     for i, (a, b) in enumerate(route["path"]))
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="wmts-gpx-heatmap" xmlns="http://www.topografix.com/GPX/1/1">\n'
            '<metadata><copyright author="OpenStreetMap contributors"><license>https://opendatacommons.org/licenses/odbl/1-0/</license>'
            f"</copyright></metadata>\n<trk><name>{escape(name)}</name><type>{"trail_running" if route.get("trail", 0) > 0.5 else "running"}</type><trkseg>\n{points}</trkseg></trk>\n</gpx>\n")


class RouteJob:
    """Une recherche. Sert d'objet « progress » (voir jobs.py) aux étapes qu'elle traverse."""

    def __init__(self, name):
        self.id = secrets.token_urlsafe(9)
        self.name = name
        self.status, self.error, self.result = "running", None, None
        self.step, self.done, self.total = "paths", 0, None
        self.state = np.zeros(3, dtype=np.int32)

    def phase(self, name, total=None):
        self.check_cancel()
        self.step, self.done, self.total = name, 0, total

    def advance(self, n=1, phase=None):
        self.done += n
        self.check_cancel()

    def check_cancel(self):
        if self.state[2]:
            raise JobCancelled()

    def cancel(self):
        self.state[2] = 1

    def to_dict(self):
        done, total = (int(self.state[0]), int(self.state[1])) if self.step in ("search", "loops") else (self.done, self.total)
        return {"id": self.id, "status": self.status, "step": self.step, "progress": min(done / total, 1) if total else 0,
                "error": self.error, **(self.result or {})}


class RouteFinder:
    """Une recherche à la fois : elle occupe tous les cœurs qu'on lui laisse."""

    def __init__(self, folder, urls, threads):
        # serveur Overpass seulement si on en a choisi un : les publics sont saturés
        self.paths = osm.OsmPaths(folder, urls) if urls else vectiles.VectorPaths(folder, planarize)
        self.threads = threads
        self._lock = threading.Lock()
        self._jobs = OrderedDict()

    def get(self, job_id):
        return self._jobs.get(job_id)

    def submit(self, name, find=find_routes, **request):
        """Lance la recherche, ou rend None si une autre est en cours."""
        with self._lock:
            if any(j.status == "running" and not j.state[2] for j in self._jobs.values()):
                return None
            job = RouteJob(name)
            self._jobs[job.id] = job
            while len(self._jobs) > KEEP_JOBS:
                self._jobs.popitem(last=False)
        threading.Thread(target=self._run, args=(job, find, request), daemon=True, name="gpsart").start()
        return job

    def _run(self, job, find, request):
        try:
            job.result = find(self.paths, threads=self.threads, progress=job, state=job.state, **request)
            job.status = "done"
        except JobCancelled:
            job.status = "cancelled"
        except RouteError as e:
            job.status, job.error = "failed", e.code
        except Exception:
            log.exception("Recherche de parcours interrompue")
            job.status, job.error = "failed", "error"
