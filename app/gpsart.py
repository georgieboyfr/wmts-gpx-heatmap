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

from . import novelty, osm
from .heatmap import HeatmapEngine
from .jobs import JobCancelled

log = logging.getLogger("gpsart")

KM = (2, 25)
MAX_ROUTES = 5
PATH_CAP = 60_000
OUTLINE = 200  # points du dessin renvoyés à la carte
ROTATION = 0.32  # radians : au-delà, un cœur ou un sapin paraît couché
START_REACH_M = 400
KEEP_JOBS = 5
PREFERENCES = ("popular", "unseen", "none")
M_LAT = 111_130.0


# ---------- formes ----------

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
    return {"heart": heart, "star": star, "cat": cat, "fish": fish, "tree": tree, "moon": moon}


def _normalized(points):
    points = points - (points.min(axis=0) + points.max(axis=0)) / 2
    return points / np.abs(points).max()


SHAPES = {k: _normalized(v) for k, v in _shapes().items()}


def from_drawing(points):
    """Dessin à main levée -> contour fermé, régulier et débarrassé des tremblements."""
    p = np.asarray(points, dtype=np.float64)
    if p.ndim != 2 or p.shape[1] != 2 or not 3 <= len(p) <= 2000 or not np.isfinite(p).all() or np.abs(p).max() > 1e6:
        raise ValueError("Dessin invalide")
    p = np.r_[p, p[:1]]
    length = np.r_[0, np.cumsum(np.hypot(*np.diff(p, axis=0).T))]
    extent = np.ptp(p, axis=0).max()
    if extent <= 0 or np.ptp(p, axis=0).min() < extent * 0.05:
        raise ValueError("Dessin trop plat : trace une forme qui se referme")
    if length[-1] > extent * 15:
        raise ValueError("Dessin trop compliqué : essaie une forme plus simple")
    at = np.linspace(0, length[-1], 240, endpoint=False)
    p = np.c_[np.interp(at, length, p[:, 0]), np.interp(at, length, p[:, 1])]
    return _normalized(ndimage.gaussian_filter1d(p, 1.2, axis=0, mode="wrap"))


def _reach(shape):
    """Plus grande distance entre deux points du dessin, pour un contour de longueur 1."""
    closed = np.r_[shape, shape[:1]]
    perimeter = np.hypot(*np.diff(closed, axis=0).T).sum()
    return max(np.hypot(*(shape - p).T).max() for p in shape) / perimeter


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


def search(x, y, edges, length, weight, liked, shape, start, target_m, threads, state):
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
           ci(len(shape)), ptr(shape, ctypes.c_double), ci(int(start)), cf(target_m), cf(ROTATION), ci(threads), ptr(state, ci),
           ci(MAX_ROUTES), ci(PATH_CAP), ptr(metrics, cf), ptr(sizes, ci), ptr(paths, ci), ci(OUTLINE), ptr(outline, cf))
    if n < 0:
        raise JobCancelled()
    return [{"length": float(m[0]), "gap": float(m[1]), "liked": float(m[2]), "path": paths[k, :sizes[k]].copy(), "outline": outline[k].copy()}
            for k, m in enumerate(metrics[:n])]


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


def find_routes(paths, lat, lon, km, shape, prefer, points, relay, threads, progress, state):
    m_lon = M_LAT * 1.0017 * math.cos(math.radians(lat))
    radius = _reach(shape) * km * 1000 + 300
    dlat, dlon = radius / M_LAT, radius / m_lon
    try:
        nlat, nlon, edges, weight = paths.load(lat - dlat, lon - dlon, lat + dlat, lon + dlon, progress)
    except osm.OsmError as e:
        log.warning("Chemins OpenStreetMap indisponibles : %s", e)
        raise RouteError("paths")
    if not len(edges):
        raise RouteError("nothing")
    # seul le réseau relié au départ compte (pas une allée close, ni l'autre rive sans pont)
    _, group = connected_components(coo_matrix((np.ones(len(edges)), edges.T), shape=(len(nlat),) * 2), directed=False)
    x, y = (nlon - lon) * m_lon, (nlat - lat) * M_LAT
    near = np.hypot(x, y)
    main = np.bincount(group[edges[:, 0]]).argmax()
    near[group != main] = np.inf
    start = int(near.argmin())
    if near[start] > START_REACH_M:
        raise RouteError("start")
    edges, weight = edges[group[edges[:, 0]] == main], weight[group[edges[:, 0]] == main]
    a, b = edges.T
    length = np.hypot(x[a] - x[b], y[a] - y[b])
    mlat, mlon = (nlat[a] + nlat[b]) / 2, (nlon[a] + nlon[b]) / 2
    liked, applied = np.zeros(len(edges)), "none"
    if prefer == "popular" and relay.enabled:
        heat = strava_heat(relay, mlat, mlon, progress)
        if heat is not None:
            liked, weight, applied = heat, weight * (1.35 - 0.45 * heat), "popular"
    elif prefer == "unseen":
        liked = 1.0 - already_taken(points, mlat, mlon)
        weight, applied = weight * (1.5 - 0.5 * liked), "unseen"
    progress.phase("search")
    routes = search(x, y, edges, length, weight, liked, shape, start, km * 1000, threads, state)
    if not routes:
        raise RouteError("nothing")

    def place(px, py):
        return [[round(lat + float(v) / M_LAT, 6), round(lon + float(u) / m_lon, 6)] for u, v in zip(px, py)]
    return {"prefer": applied, "routes": [{
        "km": round(r["length"] / 1000, 2), "gap": round(r["gap"]), "liked": round(r["liked"], 2),
        "path": place(x[r["path"]], y[r["path"]]), "outline": place(*r["outline"].T)} for r in routes]}


def gpx(route, name):
    points = "".join(f'<trkpt lat="{a:.6f}" lon="{b:.6f}"/>\n' for a, b in route["path"])
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="wmts-gpx-heatmap" xmlns="http://www.topografix.com/GPX/1/1">\n'
            '<metadata><copyright author="OpenStreetMap contributors"><license>https://opendatacommons.org/licenses/odbl/1-0/</license>'
            f"</copyright></metadata>\n<trk><name>{escape(name)}</name><type>running</type><trkseg>\n{points}</trkseg></trk>\n</gpx>\n")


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
        done, total = (int(self.state[0]), int(self.state[1])) if self.step == "search" else (self.done, self.total)
        return {"id": self.id, "status": self.status, "step": self.step, "progress": min(done / total, 1) if total else 0,
                "error": self.error, **(self.result or {})}


class RouteFinder:
    """Une recherche à la fois : elle occupe tous les cœurs qu'on lui laisse."""

    def __init__(self, folder, urls, threads):
        self.paths = osm.OsmPaths(folder, urls)
        self.threads = threads
        self._lock = threading.Lock()
        self._jobs = OrderedDict()

    def get(self, job_id):
        return self._jobs.get(job_id)

    def submit(self, name, **request):
        """Lance la recherche, ou rend None si une autre est en cours."""
        with self._lock:
            if any(j.status == "running" for j in self._jobs.values()):
                return None
            job = RouteJob(name)
            self._jobs[job.id] = job
            while len(self._jobs) > KEEP_JOBS:
                self._jobs.popitem(last=False)
        threading.Thread(target=self._run, args=(job, request), daemon=True, name="gpsart").start()
        return job

    def _run(self, job, request):
        try:
            job.result = find_routes(self.paths, threads=self.threads, progress=job, state=job.state, **request)
            job.status = "done"
        except JobCancelled:
            job.status = "cancelled"
        except RouteError as e:
            job.status, job.error = "failed", e.code
        except Exception:
            log.exception("Recherche de parcours interrompue")
            job.status, job.error = "failed", "error"
