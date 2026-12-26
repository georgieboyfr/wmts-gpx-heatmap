"""Extraction des traces d'un fichier GPX, groupées par segment continu
(tracks/routes) et par waypoints isolés.

On ne renvoie plus des points "à plat" : chaque segment garde ses points
dans l'ordre, pour pouvoir être dessiné comme une ligne continue plutôt que
d'accumuler point par point.
"""
import math
import os
from dataclasses import dataclass
from typing import Optional

import gpxpy

from . import sports

MIN_YEAR, MAX_YEAR = 1980, 2200  # en dehors : date manifestement fausse, ignorée


def normalize_path(path) -> str:
    """Forme canonique d'un chemin, pour qu'un même fichier ait toujours la même clé
    en base, qu'il vienne de watchdog, d'un glob ou de la sync Garmin."""
    return os.path.normpath(os.path.abspath(str(path)))


def is_gpx(path) -> bool:
    return str(path).lower().endswith(".gpx")


def _read(path):
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return gpxpy.parse(f)


@dataclass(frozen=True)
class Activity:
    """Ce qui range une activité dans ses couches et permet de reconnaître un doublon."""
    year: int  # 0 si le fichier n'est pas daté
    sport: str  # famille de sport (voir sports.py), "" si inconnue
    start_ts: Optional[float]
    start: Optional[tuple]  # (lat, lon) du premier point
    length_m: float


def _start_time(gpx):
    """Heure du premier point horodaté, sinon celle des métadonnées du fichier (None si le
    fichier n'est pas daté ou l'est manifestement mal)."""
    times = (p.time for track in gpx.tracks for seg in track.segments for p in seg.points)
    times = (t for t in times if t is not None)
    first = next(times, None) or next((p.time for r in gpx.routes for p in r.points if p.time), None) or gpx.time
    if first is None or not MIN_YEAR <= first.year <= MAX_YEAR:
        return None
    return first


def _length_m(segments):
    total = 0.0
    for seg in segments:
        for (lat1, lon1), (lat2, lon2) in zip(seg, seg[1:]):
            kx = 111_320.0 * math.cos(math.radians(lat1))
            total += math.hypot((lon2 - lon1) * kx, (lat2 - lat1) * 110_574.0)
    return total


def _describe(gpx, segments) -> Activity:
    first = _start_time(gpx)
    sport = next((s for s in (sports.classify(t.type) for t in gpx.tracks) if s), "")
    return Activity(first.year if first else 0, sport, first.timestamp() if first else None,
                    segments[0][0] if segments else None, _length_m(segments))


def _segments(gpx):
    lines = [seg.points for track in gpx.tracks for seg in track.segments] + [r.points for r in gpx.routes]
    return [[(p.latitude, p.longitude) for p in pts] for pts in lines if pts]


def parse_activity(path: str):
    """Retourne (segments, waypoints, Activity), voir parse_gpx."""
    gpx = _read(path)
    segments = _segments(gpx)
    return segments, [(wp.latitude, wp.longitude) for wp in gpx.waypoints], _describe(gpx, segments)


def parse_gpx(path: str):
    """Retourne (segments, waypoints, année).
    segments : liste de listes de (lat, lon), une par trace/route continue
               (un segment d'un seul point est dessiné comme un point isolé).
    waypoints : liste de (lat, lon) isolés.
    année : année de l'activité, 0 si le fichier n'est pas daté.
    """
    segments, waypoints, activity = parse_activity(path)
    return segments, waypoints, activity.year


def parse_gpx_segments(path: str):
    """Retourne (segments, waypoints), voir parse_gpx."""
    segments, waypoints, _ = parse_gpx(path)
    return segments, waypoints


def read_activity(path: str) -> Activity:
    """Date, sport et mesures d'un fichier GPX, sans garder ses points."""
    return parse_activity(path)[2]


def read_year(path: str) -> int:
    """Année de l'activité d'un fichier GPX (0 si non daté)."""
    return read_activity(path).year
