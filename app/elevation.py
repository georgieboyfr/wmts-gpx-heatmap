"""
Altitudes : tuiles « Terrarium » du jeu de données public Terrain Tiles (AWS Open Data, d'après
SRTM, EU-DEM et d'autres). L'altitude d'un pixel est écrite dans ses trois couleurs. Environ 30 m
de finesse : assez pour estimer un dénivelé, pas pour voir un escalier ou un pont.
"""
import io
import logging
import math
import os
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage

from .osm import USER_AGENT

log = logging.getLogger("elevation")

URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
ZOOM, SIZE = 13, 256  # ~13 m par pixel vers 45° de latitude
MAX_TILES = 60
KEEP_TILES = 600
TIMEOUT_S = 15
SMOOTH_PX = 1.5
STEP_M = 25.0  # finesse d'un profil
BUMP_M = 4.0  # un creux ou une bosse plus petit est du bruit, pas du dénivelé
CREDIT = "Terrain Tiles (Mapzen, AWS Open Data)"


class ElevationError(Exception):
    pass


class Elevation:
    def __init__(self, folder):
        self.folder = Path(folder)
        self._lock = threading.Lock()

    def at(self, lat, lon, progress=None):
        """Altitude (m) de chaque point."""
        lat, lon = np.asarray(lat, dtype=np.float64), np.asarray(lon, dtype=np.float64)
        s = np.sin(np.radians(lat))
        px = (lon + 180) / 360 * 2 ** ZOOM * SIZE - .5
        py = (0.5 - np.log((1 + s) / (1 - s)) / (4 * np.pi)) * 2 ** ZOOM * SIZE - .5
        x0, x1 = int((px.min() - 8) // SIZE), int((px.max() + 8) // SIZE)
        y0, y1 = int((py.min() - 8) // SIZE), int((py.max() + 8) // SIZE)
        tiles = [(x, y) for y in range(y0, y1 + 1) for x in range(x0, x1 + 1)]
        if len(tiles) > MAX_TILES:
            raise ElevationError("zone trop étendue")
        if progress is not None:
            progress.phase("elevation", len(tiles))
        ground = np.empty(((y1 - y0 + 1) * SIZE, (x1 - x0 + 1) * SIZE), dtype=np.float32)
        with self._lock, ThreadPoolExecutor(4) as pool:
            jobs = [pool.submit(self._tile, *t) for t in tiles]
            try:
                for (x, y), job in zip(tiles, jobs):
                    ground[(y - y0) * SIZE:(y - y0 + 1) * SIZE, (x - x0) * SIZE:(x - x0 + 1) * SIZE] = job.result()
                    if progress is not None:
                        progress.advance()
            except BaseException:
                for job in jobs:
                    job.cancel()
                raise
            self._prune()
        ground = ndimage.gaussian_filter(ground, SMOOTH_PX)
        return ndimage.map_coordinates(ground, [py - y0 * SIZE, px - x0 * SIZE], order=1, mode="nearest")

    def _tile(self, x, y):
        path = self.folder / f"{ZOOM}_{x}_{y}.png"
        try:
            return self._decode(path.read_bytes())
        except FileNotFoundError:
            pass
        except Exception:
            log.warning("Tuile d'altitude illisible, retéléchargée : %s", path.name)
        content = self._get(URL.format(z=ZOOM, x=x, y=y))
        try:
            ground = self._decode(content)
        except Exception:
            raise ElevationError("tuile d'altitude illisible")
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
        tmp.write_bytes(content)
        os.replace(tmp, path)
        return ground

    @staticmethod
    def _decode(content):
        rgb = np.asarray(Image.open(io.BytesIO(content)).convert("RGB"), dtype=np.float32)
        if rgb.shape != (SIZE, SIZE, 3):
            raise ValueError("taille inattendue")
        return rgb[..., 0] * 256 + rgb[..., 1] + rgb[..., 2] / 256 - 32768

    @staticmethod
    def _get(url):
        for attempt in range(2):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=TIMEOUT_S) as r:
                    return r.read(2_000_000)
            except (OSError, urllib.error.URLError) as e:
                reason = e
        raise ElevationError(str(getattr(reason, "reason", reason)))

    def _prune(self):
        files = sorted(self.folder.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files[KEEP_TILES:]:
            p.unlink(missing_ok=True)


def along(lat, lon):
    """Distance parcourue (m) en chaque point d'un tracé."""
    lat, lon = np.asarray(lat, dtype=np.float64), np.asarray(lon, dtype=np.float64)
    kx = 111_320 * math.cos(math.radians(float(lat.mean())))
    return np.r_[0, np.cumsum(np.hypot(np.diff(lon) * kx, np.diff(lat) * 111_130))]


def climb(heights):
    """Dénivelé positif d'un profil : somme des montées, petites bosses ignorées."""
    total, low, high = 0.0, heights[0], heights[0]
    for h in heights:
        if h > high:
            high = h
        elif h < high - BUMP_M:  # la montée est finie
            total += max(0.0, high - low)
            low = high = h
        if h < low:
            low = high = h
    return float(total + max(0.0, high - low))


def profile(ground, path):
    """{climb, profile: [[km, m]…], ele: altitude de chaque point du tracé} d'un parcours."""
    lat, lon = np.array(path, dtype=np.float64).T
    d = along(lat, lon)
    n = max(2, int(d[-1] / STEP_M) + 1)
    at = np.linspace(0, d[-1], n)
    heights = ground.at(np.interp(at, d, lat), np.interp(at, d, lon))
    shown = np.linspace(0, n - 1, min(n, 120)).astype(int)
    return {"climb": round(climb(heights.tolist())), "profile": [[round(at[i] / 1000, 2), round(float(heights[i]))] for i in shown],
            "ele": [round(float(h), 1) for h in np.interp(d, at, heights)]}
