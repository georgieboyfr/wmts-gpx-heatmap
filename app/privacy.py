"""
Confidentialité : zones masquées (domicile, travail...) et jeton d'accès à la carte.

Une zone retire des traces tout ce qui passe dans un disque AVANT le rendu : rien n'en
reste dans les tuiles. Le disque réellement masqué est plus grand que celui demandé et
décalé au hasard (une fois, à la création) : sinon le centre du trou désignerait l'adresse
qu'il est censé cacher. La base garde les traces complètes : retirer la zone les rétablit.
"""
import math
import re
import secrets

import numpy as np

MIN_RADIUS_M, MAX_RADIUS_M = 50, 5000
MAX_ZONES = 20
M_PER_DEG_LAT, M_PER_DEG_LON = 110_574.0, 111_320.0
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{8,128}")


def new_token() -> str:
    return secrets.token_urlsafe(18)


def _number(value, low, high, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ValueError(f"{name} doit être un nombre entre {low} et {high}")
    return float(value)


def validate_zones(values, previous=()) -> list:
    """Zones demandées ({name, lat, lon, radius_m}), complétées du disque réellement masqué
    (hidden). Une zone inchangée garde le sien : le retirer au sort à chaque enregistrement
    finirait par trahir le centre."""
    if not isinstance(values, list) or len(values) > MAX_ZONES:
        raise ValueError(f"privacy_zones doit être une liste de {MAX_ZONES} zones au plus")
    kept = {(z["lat"], z["lon"], z["radius_m"]): z["hidden"] for z in previous}
    out = []
    for v in values:
        if not isinstance(v, dict):
            raise ValueError("zone de confidentialité invalide")
        lat = round(_number(v.get("lat"), -85, 85, "latitude"), 6)
        lon = round(_number(v.get("lon"), -180, 180, "longitude"), 6)
        radius = _number(v.get("radius_m"), MIN_RADIUS_M, MAX_RADIUS_M, "rayon")
        hidden = kept.get((lat, lon, radius)) or _hidden_disc(lat, lon, radius)
        out.append({"name": str(v.get("name") or "").strip()[:60], "lat": lat, "lon": lon,
                    "radius_m": radius, "hidden": hidden})
    return out


def _hidden_disc(lat, lon, radius):
    rng = secrets.SystemRandom()
    shift, angle = radius * rng.uniform(0.2, 0.6), rng.uniform(0, 2 * math.pi)
    return [round(lat + shift * math.sin(angle) / M_PER_DEG_LAT, 6),
            round(lon + shift * math.cos(angle) / (M_PER_DEG_LON * math.cos(math.radians(lat))), 6),
            round(radius + shift + 5, 1)]


def zone_bbox(zone):
    """(ouest, sud, est, nord) du disque masqué."""
    lat, lon, r = zone["hidden"]
    dlat = r / M_PER_DEG_LAT
    dlon = r / (M_PER_DEG_LON * math.cos(math.radians(lat)))
    return lon - dlon, lat - dlat, lon + dlon, lat + dlat


def cut_disc(seg, lat, lon, disc):
    """Retire un disque (lat, lon, rayon) de polylignes en microdegrés, en coupant les
    tronçons à son bord : un tronçon qui le traverse sans y avoir de point est coupé aussi.
    Retourne (seg, lat, lon, origine) : `origine` est l'indice du point d'où vient chaque
    point, et les morceaux séparés par le disque portent des numéros de segment distincts.
    Retourne None si rien ne passe dans le disque."""
    n = len(seg)
    if not n:
        return None
    lat0, lon0, radius = disc
    kx = M_PER_DEG_LON * math.cos(math.radians(lat0)) / 1e6
    ky = M_PER_DEG_LAT / 1e6
    x, y = (lon - lon0 * 1e6) * kx, (lat - lat0 * 1e6) * ky
    inside = x * x + y * y < radius * radius
    linked = seg[1:] == seg[:-1]
    ax, ay, dx, dy = x[:-1], y[:-1], np.diff(x), np.diff(y)
    # intersection de chaque tronçon a + t.d avec le cercle : t0 et t1
    qa = dx * dx + dy * dy
    qb = ax * dx + ay * dy
    disc_ = qb * qb - qa * (ax * ax + ay * ay - radius * radius)
    ok = linked & (disc_ > 0) & (qa > 0)
    root, safe = np.sqrt(np.where(ok, disc_, 0)), np.where(qa > 0, qa, 1)
    t0, t1 = (-qb - root) / safe, (-qb + root) / safe
    crossing = ok & (t0 < 1) & (t1 > 0)
    if not inside.any() and not crossing.any():
        return None

    limits = np.concatenate([[0], np.flatnonzero(~linked) + 1, [n]])
    touched = np.add.reduceat(inside.astype(np.int64), limits[:-1]) > 0
    hit = np.zeros(n, dtype=np.int64)
    hit[:-1] = crossing
    touched |= np.add.reduceat(hit, limits[:-1]) > 0

    next_id = int(seg.max()) + 1
    out = []  # (seg, lat, lon, origine)
    pending = 0  # début de la plage de segments intacts pas encore recopiée
    for i in np.flatnonzero(touched).tolist():
        a, b = int(limits[i]), int(limits[i + 1])
        if a > pending:
            s = slice(pending, a)
            out.append((seg[s], lat[s], lon[s], np.arange(pending, a)))
        pending = b

        def cut_point(j, t):
            return (int(round(lat[j] + t * (int(lat[j + 1]) - int(lat[j])))),
                    int(round(lon[j] + t * (int(lon[j + 1]) - int(lon[j])))), j)

        pieces, start, head = [], (a if not inside[a] else None), None
        for j in (np.flatnonzero(crossing[a:b - 1]) + a).tolist():
            if start is not None and not inside[j]:
                pieces.append((head, start, j + 1, cut_point(j, t0[j])))
            start, head = None, None
            if not inside[j + 1]:
                start, head = j + 1, cut_point(j, t1[j])
        if start is not None:
            pieces.append((head, start, b, None))
        for head, s, e, tail in pieces:
            la, lo, src = lat[s:e], lon[s:e], np.arange(s, e)
            for extra, front in ((head, True), (tail, False)):
                if extra:
                    p = [np.array([v], dtype=np.int32) for v in extra]
                    la, lo, src = (np.concatenate([q, w] if front else [w, q]) for q, w in zip(p, (la, lo, src)))
            out.append((np.full(len(la), next_id, dtype=np.int32), la, lo, src))
            next_id += 1
    if pending < n:
        s = slice(pending, n)
        out.append((seg[s], lat[s], lon[s], np.arange(pending, n)))
    if not out:
        return tuple(np.empty(0, dtype=np.int32) for _ in range(4))
    return tuple(np.concatenate([o[i] for o in out]) for i in range(4))
