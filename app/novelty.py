"""
Nouveaux chemins : les portions parcourues cette année qui ne passent près d'aucune trace
des années précédentes.

Les anciennes traces sont rééchantillonnées sur une grille de ~20 m ; un point de l'année
est « connu » si sa cellule ou l'une des 8 voisines a déjà été visitée (soit une tolérance
de 20 à 40 m environ, plus large que l'erreur d'un GPS). Une activité sans date compte
comme ancienne : mieux vaut oublier un nouveau chemin que d'en inventer un.
"""
import numpy as np

CELL_M = 30.0  # en mètres Mercator, soit ~20 m réels vers 45-48° de latitude
STEP_M = 10.0
MIN_SAMPLES = 8  # portion plus courte (~50 m) : écart du GPS, pas un nouveau chemin
CHUNK = 200_000  # segments élémentaires traités à la fois
R = 6378137.0


def _mercator(lat_e6, lon_e6):
    lat = np.radians(np.clip(np.asarray(lat_e6) / 1e6, -85.05, 85.05))
    return np.radians(np.asarray(lon_e6) / 1e6) * R, np.log(np.tan(np.pi / 4 + lat / 2)) * R


def _to_e6(x, y):
    lon = np.degrees(x / R)
    lat = np.degrees(2 * np.arctan(np.exp(y / R)) - np.pi / 2)
    return np.round(lat * 1e6).astype(np.int32), np.round(lon * 1e6).astype(np.int32)


def _cells(x, y, dx=0, dy=0):
    return ((np.floor(x / CELL_M).astype(np.int64) + dx) << 32) + np.floor(y / CELL_M).astype(np.int64) + dy


def _resample(seg, lat, lon):
    """(numéro de segment, x, y) le long des traces, au plus tous les STEP_M, par blocs."""
    n = len(seg)
    for a in range(0, n, CHUNK):
        b = min(a + CHUNK, n)
        x, y = _mercator(lat[a:b + 1], lon[a:b + 1])
        m = b - a
        count = np.ones(m, dtype=np.int64)  # échantillons entre un point (inclus) et le suivant (exclu)
        linked = seg[a:b][:len(x) - 1] == seg[a + 1:b + 1]
        k = len(linked)
        dx, dy = np.zeros(m), np.zeros(m)
        dx[:k], dy[:k] = np.where(linked, np.diff(x), 0), np.where(linked, np.diff(y), 0)
        count = np.maximum(np.ceil(np.hypot(dx, dy) / STEP_M).astype(np.int64), 1)
        src = np.repeat(np.arange(m), count)
        t = (np.arange(len(src)) - np.repeat(np.cumsum(count) - count, count)) / count[src]
        yield seg[a:b][src], x[src] + t * dx[src], y[src] + t * dy[src]


def new_paths(seg, lat, lon, is_new):
    """Portions nouvelles, sous forme de (segments, lat, lon) en microdegrés. `is_new` :
    masque des points de l'année en cours ; tous les autres forment l'historique."""
    empty = tuple(np.empty(0, dtype=np.int32) for _ in range(3))
    if not is_new.any():
        return empty
    known = [np.unique(_cells(x, y)) for _, x, y in _resample(seg[~is_new], lat[~is_new], lon[~is_new])]
    known = np.unique(np.concatenate(known)) if known else np.empty(0, dtype=np.int64)

    out, next_id = [], 0
    parts = list(_resample(seg[is_new], lat[is_new], lon[is_new]))
    s, x, y = (np.concatenate([p[i] for p in parts]) for i in range(3))
    seen = np.zeros(len(s), dtype=bool)
    if len(known):
        for ddx in (-1, 0, 1):
            for ddy in (-1, 0, 1):
                c = _cells(x, y, ddx, ddy)
                pos = np.minimum(np.searchsorted(known, c), len(known) - 1)
                seen |= known[pos] == c
    # portions continues : même segment et même état
    limits = np.flatnonzero((np.diff(s) != 0) | (np.diff(seen.astype(np.int8)) != 0)) + 1
    starts = np.concatenate([[0], limits])
    ends = np.concatenate([limits, [len(s)]])
    for a, b in zip(starts.tolist(), ends.tolist()):
        if not seen[a] and b - a >= MIN_SAMPLES:
            la, lo = _to_e6(x[a:b], y[a:b])
            out.append((np.full(b - a, next_id, dtype=np.int32), la, lo))
            next_id += 1
    if not out:
        return empty
    return tuple(np.concatenate([o[i] for o in out]) for i in range(3))
