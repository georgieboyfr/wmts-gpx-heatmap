"""
Chemins praticables à pied d'OpenStreetMap, téléchargés par carrés de carte auprès d'un serveur
Overpass puis gardés sur le disque. Les serveurs publics sont partagés et souvent chargés : on
s'identifie, on ne demande qu'un carré à la fois, et jamais deux fois le même avant des mois.
"""
import gzip
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np

from . import __version__

log = logging.getLogger("osm")

USER_AGENT = f"wmts-gpx-heatmap/{__version__} (+https://github.com/georgieboyfr/wmts-gpx-heatmap)"
CELL_LAT, CELL_LON = 0.06, 0.08  # carré d'environ 6,5 km
MAX_CELLS = 16  # par recherche
MAX_AGE_S = 180 * 86400
KEEP_CELLS = 60  # gardés sur le disque
QUERY_TIMEOUT_S = 90
MAX_BYTES = 250 * 1024 * 1024
RETRY_WAIT_S = 12
FORMAT = 2
MINOR, STREET, TRAIL = 0, 1, 2  # trottoir, piste ou allée ; rue ; chemin non revêtu

WALKABLE = {"primary", "secondary", "tertiary", "residential", "living_street", "unclassified", "service", "track",
            "footway", "path", "pedestrian", "steps", "cycleway", "bridleway", "road"}
PENALTY = {"steps": 1.35, "primary": 1.2, "secondary": 1.1, "service": 1.1, "track": 1.05}
STREETS = {"primary", "secondary", "tertiary", "residential", "living_street", "unclassified", "pedestrian", "road"}
UNPAVED = {"unpaved", "gravel", "fine_gravel", "compacted", "dirt", "earth", "ground", "grass", "sand", "mud", "rock", "pebblestone", "woodchips"}
ALPINE = {"alpine_hiking", "demanding_alpine_hiking", "difficult_alpine_hiking"}


class OsmError(Exception):
    pass


def urls_from_env(value):
    urls = tuple(u for u in re.split(r"[\s,]+", (value or "").strip()) if u)
    for u in urls:
        if not u.startswith(("http://", "https://")):
            raise ValueError("OVERPASS_URL invalide : adresse(s) http(s)://… attendue(s)")
    return urls


def penalty(tags):
    """Coefficient de gêne d'une voie pour un coureur, None si elle est exclue."""
    kind = tags.get("highway", "").removesuffix("_link")
    foot = tags.get("foot")
    if foot in ("no", "private") or (foot is None and tags.get("access") in ("no", "private")):
        return None
    if kind not in WALKABLE and foot not in ("yes", "designated", "permissive"):
        return None
    if kind in ("motorway", "trunk", "construction", "proposed") or tags.get("sac_scale") in ALPINE \
            or tags.get("oneway:foot") in ("yes", "-1"):
        return None
    p = PENALTY.get(kind, 1.0)
    if foot == "use_sidepath" or tags.get("service") in ("driveway", "parking_aisle"):
        p *= 1.25
    return p


def nature(tags):
    """Rue, chemin ou simple accès : pour préférer les sentiers, et compter les rues d'une commune."""
    kind, surface = tags.get("highway", "").removesuffix("_link"), tags.get("surface")
    if surface in UNPAVED or (surface is None and kind in ("path", "track", "bridleway")):
        return TRAIL
    return STREET if kind in STREETS else MINOR


def parse(data):
    """Réponse Overpass -> (identifiants, lat, lon, arêtes (indices), gêne, nature)."""
    ids, lat, lon, a, b, w, kinds = [], [], [], [], [], [], []
    for el in data["elements"]:
        if el["type"] == "node":
            ids.append(el["id"])
            lat.append(el["lat"])
            lon.append(el["lon"])
        elif el["type"] == "way":
            p = penalty(el.get("tags") or {})
            if p is not None:
                nodes = el.get("nodes") or []
                a += nodes[:-1]
                b += nodes[1:]
                w += [p] * (len(nodes) - 1)
                kinds += [nature(el.get("tags") or {})] * (len(nodes) - 1)
    ids = np.array(ids, dtype=np.int64)
    order = np.argsort(ids)
    ids, lat, lon = ids[order], np.array(lat, dtype=np.float64)[order], np.array(lon, dtype=np.float64)[order]
    ends = np.array([a, b], dtype=np.int64).reshape(2, -1)
    w, kinds = np.array(w, dtype=np.float32), np.array(kinds, dtype=np.uint8)
    if len(ids):
        pos = np.minimum(np.searchsorted(ids, ends), len(ids) - 1)
        ok = (ids[pos] == ends).all(axis=0) & (ends[0] != ends[1])
        pos, w, kinds = pos[:, ok], w[ok], kinds[ok]
    else:
        pos, w, kinds = np.empty((2, 0), dtype=np.int64), w[:0], kinds[:0]
    used = np.zeros(len(ids), dtype=bool)
    used[pos.ravel()] = True
    new = np.cumsum(used) - 1
    return ids[used], lat[used], lon[used], new[pos].T.astype(np.int32), w, kinds


class AreaTooLarge(OsmError):
    pass


class OsmPaths:
    def __init__(self, folder, urls):
        self.folder = Path(folder)
        self.urls = urls
        self._lock = threading.Lock()

    @staticmethod
    def cells(south, west, north, east):
        rows = range(math.floor(south / CELL_LAT), math.floor(north / CELL_LAT) + 1)
        cols = range(math.floor(west / CELL_LON), math.floor(east / CELL_LON) + 1)
        return [(r, c) for r in rows for c in cols]

    def load(self, south, west, north, east, progress):
        """Réseau couvrant la zone, réduit à elle : (lat, lon, arêtes, gêne, nature)."""
        cells = self.cells(south, west, north, east)
        if len(cells) > MAX_CELLS:
            raise AreaTooLarge("zone trop étendue")
        with self._lock:
            progress.phase("paths", len(cells))
            parts = []
            for cell in cells:
                parts.append(self._cell(cell, progress))
                progress.advance()
            self._prune()
        # les voies à cheval sur deux carrés sont dans les deux : on fusionne par identifiant
        ids, first = np.unique(np.concatenate([p["ids"] for p in parts]), return_index=True)
        lat = np.concatenate([p["lat"] for p in parts])[first]
        lon = np.concatenate([p["lon"] for p in parts])[first]
        edges = np.concatenate([np.searchsorted(ids, p["ids"][p["edges"]]).reshape(-1, 2) for p in parts])
        weight, kind = (np.concatenate([p[k] for p in parts]) for k in ("weight", "kind"))
        inside = (lat >= south) & (lat <= north) & (lon >= west) & (lon <= east)
        keep = inside[edges].any(axis=1)
        edges, weight, kind = np.sort(edges[keep], axis=1), weight[keep], kind[keep]
        edges, first = np.unique(edges, axis=0, return_index=True)
        return lat, lon, edges, weight[first], kind[first]

    def _path(self, cell):
        return self.folder / f"{FORMAT}_{cell[0]}_{cell[1]}.npz"

    @staticmethod
    def _read(path):
        with np.load(path) as f:
            return {k: f[k] for k in ("ids", "lat", "lon", "edges", "weight", "kind")}

    def _cell(self, cell, progress):
        path = self._path(cell)
        old = None
        if path.exists():
            try:
                old = self._read(path)
                if time.time() - path.stat().st_mtime < MAX_AGE_S:
                    return old
            except Exception:
                log.warning("Carré OpenStreetMap illisible, retéléchargé : %s", path.name)
        try:
            ids, lat, lon, edges, weight, kind = parse(self._download(cell, progress))
        except OsmError:
            if old is not None:  # mieux vaut des chemins anciens que rien
                return old
            raise
        found = {"ids": ids, "lat": lat, "lon": lon, "edges": edges, "weight": weight, "kind": kind}
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "wb") as f:
            np.savez_compressed(f, **found)
        os.replace(tmp, path)
        return found

    def _download(self, cell, progress):
        s, w = cell[0] * CELL_LAT, cell[1] * CELL_LON
        box = f"{s:.5f},{w:.5f},{s + CELL_LAT:.5f},{w + CELL_LON:.5f}"
        query = (f'[out:json][timeout:{QUERY_TIMEOUT_S}];way["highway"]["highway"!~"^(motorway|trunk)(_link)?$"]'
                 f"({box});out body;>;out skel qt;")
        reason = ""
        for attempt in range(2):
            for url in self.urls:
                progress.check_cancel()
                try:
                    return self._fetch(url, query)
                except OsmError as e:
                    reason = str(e)
                    log.warning("Overpass (%s) : %s", urllib.parse.urlsplit(url).hostname, reason)
            if attempt == 0:
                for _ in range(RETRY_WAIT_S):
                    progress.check_cancel()
                    time.sleep(1)
        raise OsmError(reason)

    @staticmethod
    def _fetch(url, query):
        request = urllib.request.Request(url, data=urllib.parse.urlencode({"data": query}).encode(),
                                         headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=QUERY_TIMEOUT_S + 15) as r:
                raw = gzip.GzipFile(fileobj=r) if r.headers.get("Content-Encoding") == "gzip" else r
                body = raw.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as e:
            e.close()
            raise OsmError(f"réponse {e.code}")
        except (OSError, EOFError) as e:
            raise OsmError(str(getattr(e, "reason", e)))
        if len(body) > MAX_BYTES:
            raise OsmError("réponse trop volumineuse")
        try:
            data = json.loads(body)
            data["elements"]
        except (ValueError, KeyError, TypeError):
            raise OsmError("serveur occupé (réponse illisible)")
        if "error" in str(data.get("remark", "")).lower():  # réponse interrompue, donc incomplète
            raise OsmError("serveur occupé")
        return data

    def _prune(self):
        files = sorted(self.folder.glob("*.npz"), key=lambda p: p.stat().st_mtime, reverse=True) if self.folder.exists() else []
        for p in files[KEEP_CELLS:]:
            p.unlink(missing_ok=True)
