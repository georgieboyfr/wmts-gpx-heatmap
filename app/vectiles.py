"""
Chemins praticables à pied tirés des tuiles vectorielles d'OpenFreeMap (données OpenStreetMap,
schéma OpenMapTiles). Ces tuiles passent par un réseau de diffusion et arrivent en quelques
secondes, là où les serveurs Overpass publics sont souvent saturés.

Seules les tuiles de la zone d'une recherche lancée par l'utilisateur sont téléchargées, puis
gardées sur le disque. Conditions d'OpenFreeMap : 3000 tuiles et 50 Mo par téléchargement, 4
demandes à la fois au plus, et un nom d'application propre dans l'en-tête User-Agent.
"""
import gzip
import json
import logging
import os
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from .osm import MINOR, USER_AGENT, AreaTooLarge, OsmError, nature, penalty

log = logging.getLogger("osm")

DEFAULT_URL = "https://tiles.openfreemap.org/planet"
ZOOM, EXTENT = 14, 4096
MAX_TILES = 240
WORKERS = 3
TIMEOUT_S = 15
TRIES = 3
MAX_BYTES = 8 * 1024 * 1024
MAX_TOTAL = 50 * 1024 * 1024
LIMIT_S = 120  # au-delà, mieux vaut dire que le service ne répond pas
SOURCE_AGE_S = 12 * 3600  # l'adresse des tuiles change à chaque mise à jour des données
MAX_AGE_S = 180 * 86400
KEEP_TILES = 1500
FORMAT = 3
TOUCH = 2.5  # unités de tuile (~1 m) : tolérance pour reconnaître un carrefour
LEVELS = {"bridge": 1, "tunnel": 2}
KINDS = {"minor": "residential", "pier": "footway"}


# ---------- lecture d'une tuile (Mapbox Vector Tile) ----------

def _varint(b, i):
    value = shift = 0
    while True:
        c = b[i]
        i += 1
        value |= (c & 0x7F) << shift
        if c < 0x80:
            return value, i
        shift += 7


def _fields(b):
    """(numéro, valeur) des champs d'un message protobuf : entier, ou portion d'octets."""
    i, n = 0, len(b)
    while i < n:
        key, i = _varint(b, i)
        kind = key & 7
        if kind == 0:
            value, i = _varint(b, i)
        elif kind == 2:
            size, i = _varint(b, i)
            value, i = b[i:i + size], i + size
        elif kind in (1, 5):
            size = 8 if kind == 1 else 4
            value, i = b[i:i + size], i + size
        else:
            raise ValueError("tuile illisible")
        if i > n:
            raise ValueError("tuile tronquée")
        yield key >> 3, value


def _packed(b):
    raw = np.frombuffer(b, dtype=np.uint8)
    if not len(raw):
        return np.empty(0, dtype=np.int64)
    last = np.flatnonzero(raw < 0x80)
    first = np.r_[0, last[:-1] + 1]
    place = np.arange(last[-1] + 1) - np.repeat(first, last - first + 1)
    return np.add.reduceat((raw[:last[-1] + 1] & 0x7F).astype(np.int64) << (7 * place), first)


def _value(b):
    for number, value in _fields(b):
        if number == 1:
            return bytes(value).decode("utf-8", "replace")
        if number in (2, 3):
            return struct.unpack("<f" if number == 2 else "<d", value)[0]
        if number == 6:
            return (value >> 1) ^ -(value & 1)
        if number in (4, 5, 7):
            return value - (1 << 64) if value >> 63 else value
    return None


def _lines(geometry, polygon):
    """Lignes d'un objet, en unités de la tuile ; le contour d'une place est une ligne fermée."""
    g, i, x, y, out, line = _packed(geometry), 0, 0, 0, [], None
    while i < len(g):
        command, count = int(g[i]) & 7, int(g[i]) >> 3
        i += 1
        if command in (1, 2):
            z = g[i:i + 2 * count]
            i += 2 * count
            moves = ((z >> 1) ^ -(z & 1)).reshape(-1, 2)
            points = np.cumsum(moves, axis=0) + (x, y)
            x, y = (int(v) for v in points[-1])
            if command == 1:
                line = [points[-1:]]
                out.append(line)
            elif line is not None:
                line.append(points)
        elif command == 7 and polygon and line is not None:
            line.append(line[0])
    return [np.concatenate(p) for p in out if len(p) > 1]


def _tags(p):
    """Attributs OpenMapTiles -> étiquettes OpenStreetMap comprises par osm.penalty."""
    kind = p.get("class") or ""
    if kind == "path":
        kind = p.get("subclass") or "path"
    tags = {"highway": KINDS.get(kind, kind)}
    for name in ("foot", "access", "service", "surface"):
        if p.get(name):
            tags[name] = p[name]
    return tags


def _level(p):
    """Deux voies de niveaux différents se croisent sans se rejoindre."""
    base, layer = LEVELS.get(p.get("brunnel"), 0), p.get("layer")
    return base + 3 * int(max(-9, min(9, layer))) if base and isinstance(layer, (int, float)) else base


def _plain(content):
    return gzip.decompress(content) if content[:2] == b"\x1f\x8b" else content


def _cemeteries(layer, extent):
    """Cimetières d'une tuile : masque de 1024 pixels de côté, None s'il n'y en a pas."""
    keys, values, features = [], [], []
    for k, v in _fields(layer):
        if k == 2:
            features.append(v)
        elif k == 3:
            keys.append(bytes(v).decode("utf-8", "replace"))
        elif k == 4:
            values.append(_value(v))
    mask = None
    for feature in features:
        f = dict(_fields(feature))
        pairs = _packed(f.get(2, b"")).tolist()
        if f.get(3) != 3 or 4 not in f or {keys[a]: values[b] for a, b in zip(pairs[::2], pairs[1::2])}.get("class") != "cemetery":
            continue
        mask = mask or Image.new("1", (1024, 1024))
        for ring in _lines(f[4], True):
            x, y = ring.T
            hole = (x[:-1] * y[1:] - x[1:] * y[:-1]).sum() < 0
            ImageDraw.Draw(mask).polygon([tuple(p) for p in (ring * (1024 / extent)).tolist()], fill=0 if hole else 1)
    return None if mask is None else np.asarray(mask)


def parse(content, tx, ty):
    """Traits praticables d'une tuile, coupés à son bord : (segments, niveau, bouts, gêne, nature)."""
    content = _plain(content)
    parts, levels, ends, weights, kinds, graves = [], [], [], [], [], None
    for number, layer in _fields(memoryview(content)):
        if number != 3:
            continue
        name, keys, values, features, extent = "", [], [], [], EXTENT
        for k, v in _fields(layer):
            if k == 1:
                name = bytes(v).decode("utf-8", "replace")
                if name not in ("transportation", "landuse"):
                    break
            elif k == 2:
                features.append(v)
            elif k == 3:
                keys.append(bytes(v).decode("utf-8", "replace"))
            elif k == 4:
                values.append(_value(v))
            elif k == 5:
                extent = v
        if name == "landuse":
            graves = _cemeteries(layer, extent)
        if name != "transportation":
            continue
        for feature in features:
            f = dict(_fields(feature))
            if f.get(3) not in (2, 3) or 4 not in f:
                continue
            pairs = _packed(f.get(2, b"")).tolist()
            props = {keys[a]: values[b] for a, b in zip(pairs[::2], pairs[1::2])}
            tags = _tags(props)
            weight, kind = penalty(tags), nature(tags)
            if weight is None or (f[3] == 3 and props.get("class") != "path"):
                continue
            for line in _lines(f[4], f[3] == 3):
                line = line * (EXTENT / extent)
                n = len(line) - 1
                parts.append(np.c_[line[:-1], line[1:]])
                end = np.zeros(n, dtype=np.uint8)
                end[0] |= 1
                end[-1] |= 2
                ends.append(end)
                levels.append(np.full(n, _level(props), dtype=np.int8))
                weights.append(np.full(n, weight, dtype=np.float32))
                kinds.append(np.full(n, kind, dtype=np.uint8))
    if not parts:
        return np.empty((0, 4)), np.empty(0, np.int8), np.empty(0, np.uint8), np.empty(0, np.float32), np.empty(0, np.uint8)
    seg, level, end, weight, kind = (np.concatenate(v) for v in (parts, levels, ends, weights, kinds))
    if graves is not None:  # leurs allées ne sont ni des rues ni des chemins à découvrir
        col, row = ((seg[:, :2] + seg[:, 2:]) / 2 * (1024 / EXTENT)).astype(int).clip(0, 1023).T
        kind = np.where(graves[row, col], MINOR, kind).astype(np.uint8)
    # les tuiles débordent un peu les unes sur les autres : chacune s'arrête à son bord
    d = seg[:, 2:] - seg[:, :2]
    t0, t1 = np.zeros(len(seg)), np.ones(len(seg))
    inside = np.ones(len(seg), dtype=bool)
    for axis in (0, 1):
        flat = d[:, axis] == 0
        inside &= ~flat | ((seg[:, axis] >= 0) & (seg[:, axis] <= EXTENT))
        step = np.where(flat, 1, d[:, axis])
        a, b = -seg[:, axis] / step, (EXTENT - seg[:, axis]) / step
        t0 = np.where(flat, t0, np.maximum(t0, np.minimum(a, b)))
        t1 = np.where(flat, t1, np.minimum(t1, np.maximum(a, b)))
    inside &= t1 > t0
    end = np.where(t0 > 0, end | 1, end) | np.where(t1 < 1, 2, 0)
    seg = np.c_[seg[:, :2] + t0[:, None] * d, seg[:, :2] + t1[:, None] * d] + np.tile([tx * EXTENT, ty * EXTENT], 2)
    return seg[inside], level[inside], end[inside].astype(np.uint8), weight[inside], kind[inside]


# ---------- zone ----------

def _to_world(lat, lon):
    s = np.sin(np.radians(lat))
    size = 2 ** ZOOM * EXTENT
    return (np.asarray(lon) + 180) / 360 * size, (0.5 - np.log((1 + s) / (1 - s)) / (4 * np.pi)) * size


def _to_degrees(x, y):
    size = 2 ** ZOOM * EXTENT
    return np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * y / size)))), x / size * 360 - 180


class VectorPaths:
    """Même usage que osm.OsmPaths : load() rend (lat, lon, arêtes, gêne, nature) d'une zone."""

    def __init__(self, folder, planarize, url=DEFAULT_URL):
        self.folder = Path(folder)
        self.planarize = planarize
        self.url = url
        self._lock = threading.Lock()
        self._source = (0.0, None)

    def load(self, south, west, north, east, progress):
        x0, y0 = _to_world(north, west)
        x1, y1 = _to_world(south, east)
        tiles = [(x, y) for x in range(int(x0) // EXTENT, int(x1) // EXTENT + 1) for y in range(int(y0) // EXTENT, int(y1) // EXTENT + 1)]
        if len(tiles) > MAX_TILES:
            raise AreaTooLarge("zone trop étendue")
        progress.phase("paths", len(tiles))
        with self._lock:
            parts = self._tiles(tiles, progress)
        seg, level, ends, weight, kind = (np.concatenate(v) for v in zip(*parts))
        margin = 200 / 0.4  # les croisements juste hors cadre comptent aussi
        keep = ((np.maximum(seg[:, 0], seg[:, 2]) >= x0 - margin) & (np.minimum(seg[:, 0], seg[:, 2]) <= x1 + margin)
                & (np.maximum(seg[:, 1], seg[:, 3]) >= y0 - margin) & (np.minimum(seg[:, 1], seg[:, 3]) <= y1 + margin))
        nodes, edges, source = self.planarize(seg[keep], level[keep], ends[keep], TOUCH)
        weight, kind = weight[keep][source], kind[keep][source]
        lat, lon = _to_degrees(nodes[:, 0], nodes[:, 1])
        edges = np.sort(edges, axis=1)
        order = np.argsort(weight, kind="stable")  # deux voies confondues : la plus agréable
        edges, first = np.unique(edges[order], axis=0, return_index=True)
        return lat, lon, edges.reshape(-1, 2).astype(np.int64), weight[order][first], kind[order][first]

    def _path(self, tile):
        return self.folder / f"v{FORMAT}_{tile[0]}_{tile[1]}.npz"

    def _tiles(self, tiles, progress):
        found, missing = {}, []
        for t in tiles:
            path = self._path(t)
            try:
                fresh = time.time() - path.stat().st_mtime < MAX_AGE_S
                with np.load(path) as f:
                    found[t] = tuple(f[k] for k in ("seg", "level", "ends", "weight", "kind"))
                if not fresh:
                    missing.append(t)
                else:
                    progress.advance()
            except FileNotFoundError:
                missing.append(t)
            except Exception:
                log.warning("Tuile de rues illisible, retéléchargée : %s", path.name)
                missing.append(t)
        if missing:
            try:
                template = self._template(progress)
                budget = {"bytes": 0, "until": time.monotonic() + LIMIT_S}
                with ThreadPoolExecutor(WORKERS) as pool:
                    jobs = [pool.submit(self._download, template, t, progress, budget) for t in missing]
                    try:
                        for t, job in zip(missing, jobs):
                            found[t] = job.result()
                            progress.advance()
                    except BaseException:
                        for job in jobs:
                            job.cancel()
                        raise
            except OsmError as e:
                if any(t not in found for t in tiles):
                    raise
                log.warning("Rues non actualisées, anciennes gardées : %s", e)
            self._prune()
        return [found[t] for t in tiles]

    def _template(self, progress):
        when, template = self._source
        if template is None or time.monotonic() - when > SOURCE_AGE_S:
            content = self._get(self.url, progress)
            try:
                template = json.loads(_plain(content))["tiles"][0]
                if not all(k in template for k in ("{z}", "{x}", "{y}")) or not template.startswith(("http://", "https://")):
                    raise ValueError
            except (ValueError, KeyError, IndexError, TypeError, OSError, EOFError, zlib.error):
                raise OsmError("description des tuiles illisible")
            self._source = (time.monotonic(), template)
        return template

    def _download(self, template, tile, progress, budget):
        if time.monotonic() > budget["until"]:
            raise OsmError("téléchargement trop lent")
        url = template.replace("{z}", str(ZOOM)).replace("{x}", str(tile[0])).replace("{y}", str(tile[1]))
        content = self._get(url, progress)
        budget["bytes"] += len(content)
        if budget["bytes"] > MAX_TOTAL:
            raise AreaTooLarge("zone trop volumineuse")
        try:
            found = parse(content, *tile)
        except (ValueError, IndexError, EOFError, OSError, zlib.error) as e:
            raise OsmError(f"tuile de rues illisible ({e})")
        if not content:  # pleine mer, ou adresse des tuiles périmée : on redemandera
            self._source = (0.0, None)
            return found
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self._path(tile)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "wb") as f:
            np.savez_compressed(f, **dict(zip(("seg", "level", "ends", "weight", "kind"), found)))
        os.replace(tmp, path)
        return found

    @staticmethod
    def _get(url, progress):
        reason = ""
        for attempt in range(TRIES):
            if attempt:
                time.sleep(attempt)
            progress.check_cancel()
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_S) as r:
                    content = r.read(MAX_BYTES + 1)
                    if len(content) > MAX_BYTES:
                        raise OsmError("tuile trop volumineuse")
                    return content
            except urllib.error.HTTPError as e:
                e.close()
                if e.code in (204, 404):  # pleine mer
                    return b""
                reason = f"réponse {e.code}"
            except (OSError, EOFError, zlib.error) as e:
                reason = str(getattr(e, "reason", e))
        log.warning("Rues (%s) : %s", urllib.parse.urlsplit(url).hostname, reason)
        raise OsmError(reason)

    def _prune(self):
        files = sorted(self.folder.glob("*.npz"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files[KEEP_TILES:]:
            p.unlink(missing_ok=True)
