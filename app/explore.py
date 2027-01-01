"""
Exploration : carrés parcourus (tuiles de zoom 14, le plus grand carré plein, le plus gros bloc)
et part des rues d'une commune déjà prises, année par année.
"""
import json
import logging
import math
import urllib.error
import urllib.parse
import urllib.request

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage
from scipy.spatial import cKDTree

from . import novelty, osm
from .gpsart import M_LAT, RouteError
from .heatmap import HeatmapEngine

log = logging.getLogger("explore")

SQUARE_ZOOM = 14
WORLD = 2 * math.pi * novelty.R
NEAR_M = 20.0  # une rue est prise si une trace passe à moins de tant de mètres…
SHARE = 0.75  # … sur au moins cette part du tronçon
SAMPLE_M = 15.0
HEADINGS, TURN = 12, 2  # directions de 15° ; une trace longe une rue à 2 crans près (30 à 45°)
TOWN_URL = "https://geo.api.gouv.fr/communes"
MAX_MISSING = 30_000


def squares(points):
    """{zoom, tiles, count, square: [x, y, côté], cluster} des carrés où passe une trace."""
    n = 2 ** SQUARE_ZOOM
    found = [np.empty(0, dtype=np.int64)]
    for _, x, y in novelty._resample(points.seg, points.lat, points.lon) if len(points) else ():
        tx, ty = (x / WORLD + .5) * n, (.5 - y / WORLD) * n
        found.append(np.unique(tx.astype(np.int64) * n + ty.astype(np.int64)))
    keys = np.unique(np.concatenate(found))
    xs, ys = keys // n, keys % n
    out = {"zoom": SQUARE_ZOOM, "tiles": np.c_[xs, ys].tolist(), "count": len(keys), "square": None, "cluster": 0}
    if not len(keys):
        return out
    have = set(keys.tolist())
    side, best = {}, (0, 0, 0)
    for k in keys.tolist():  # triées par x puis y : les voisins de gauche et du haut sont déjà faits
        side[k] = 1 + min(side.get(k - n, 0), side.get(k - 1, 0), side.get(k - n - 1, 0))
        if side[k] > best[0]:
            best = (side[k], k // n, k % n)
    out["square"] = [best[1] - best[0] + 1, best[2] - best[0] + 1, best[0]]
    # bloc : carrés entourés de leurs quatre voisins, d'un seul tenant
    inner = {k for k in have if all(k + d in have for d in (1, -1, n, -n))}
    while inner:
        stack, size = [inner.pop()], 0
        while stack:
            k = stack.pop()
            size += 1
            for d in (1, -1, n, -n):
                if k + d in inner:
                    inner.remove(k + d)
                    stack.append(k + d)
        out["cluster"] = max(out["cluster"], size)
    return out


def _town(lat, lon):
    query = urllib.parse.urlencode({"lat": f"{lat:.5f}", "lon": f"{lon:.5f}", "fields": "nom,code,contour", "format": "json"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{TOWN_URL}?{query}", headers={"User-Agent": osm.USER_AGENT}), timeout=15) as r:
                found = json.loads(r.read(5_000_000))
            break
        except (OSError, ValueError, urllib.error.URLError) as e:
            log.warning("Contour de commune indisponible : %s", e)
    else:
        raise RouteError("town")
    if not found:
        raise RouteError("abroad")
    return found[0]


def _inside(contour, lat, lon, box):
    south, west, north, east = box
    polygons = contour["coordinates"] if contour["type"] == "MultiPolygon" else [contour["coordinates"]]
    size = 2400
    mask = Image.new("1", (size, size))
    draw = ImageDraw.Draw(mask)
    for rings in polygons:
        for i, ring in enumerate(rings):
            draw.polygon([((x - west) / (east - west) * (size - 1), (north - y) / (north - south) * (size - 1)) for x, y in ring], fill=0 if i else 1)
    col, row = (lon - west) / (east - west) * (size - 1), (north - lat) / (north - south) * (size - 1)
    ok = (col >= 0) & (row >= 0) & (col < size) & (row < size)
    out = np.zeros(len(lat), dtype=bool)
    out[ok] = np.asarray(mask)[row[ok].astype(int), col[ok].astype(int)]
    return out


def _heading(dx, dy):
    """Direction d'un trait, sans le sens, en crans de 180° / HEADINGS."""
    return np.round(np.arctan2(dy, dx) / math.pi * HEADINGS).astype(int) % HEADINGS


def _first_years(points, lat, lon, heading, box):
    """Année du premier passage le long de la rue en chaque point (0 : jamais ; non datée : la
    plus ancienne). Une trace qui ne fait que croiser la rue ne compte pas."""
    south, west, north, east = box
    margin = 0.002
    index = HeatmapEngine._select(points, np.arange(len(points)), west - margin, south - margin, east + margin, north + margin)
    first = np.zeros(len(lat), dtype=np.int32)
    if not len(index):
        return first
    breaks = np.cumsum(np.r_[0, (np.diff(index) != 1) | (np.diff(points.seg[index]) != 0)]).astype(np.int64)
    year = points.year[index].astype(np.int32)
    dated = year[year > 0]
    year[year == 0] = dated.min() if len(dated) else 1
    of = year[np.r_[0, np.flatnonzero(np.diff(breaks)) + 1]]
    parts = list(novelty._resample(breaks, points.lat[index], points.lon[index]))
    s, x, y = (np.concatenate([p[i] for p in parts]) for i in range(3))
    px, py = novelty._mercator(lat * 1e6, lon * 1e6)
    reach = NEAR_M / math.cos(math.radians((south + north) / 2))
    when = of[s]
    # direction sur une vingtaine de mètres, sans passer d'une trace à l'autre
    before, after = np.arange(len(s)) - 1, np.arange(len(s)) + 1
    before = np.where((before >= 0) & (s[before] == s), before, before + 1)
    after = np.where((after < len(s)) & (s[np.minimum(after, len(s) - 1)] == s), after, after - 1)
    toward = _heading(x[after] - x[before], y[after] - y[before])
    for y_ in np.unique(when):
        here = when == y_
        spots = np.unique(np.c_[np.round(x[here] / 6), np.round(y[here] / 6), toward[here]], axis=0)
        for h in range(HEADINGS):
            turn = np.abs(heading - h)
            todo = np.flatnonzero((first == 0) & (np.minimum(turn, HEADINGS - turn) <= TURN))
            along = spots[spots[:, 2] == h, :2] * 6
            if len(todo) and len(along):
                d, _ = cKDTree(along).query(np.c_[px[todo], py[todo]], distance_upper_bound=reach)
                first[todo[np.isfinite(d)]] = y_
    return first


def find_coverage(paths, lat, lon, points, threads, progress, state):
    """Rues et chemins d'une commune : part déjà prise, évolution, et ce qui reste."""
    progress.phase("town")
    town = _town(lat, lon)
    rings = town["contour"]["coordinates"]
    flat = np.array([p for poly in (rings if town["contour"]["type"] == "MultiPolygon" else [rings]) for ring in poly for p in ring])
    west, south = flat.min(axis=0).tolist()
    east, north = flat.max(axis=0).tolist()
    box = (south, west, north, east)
    try:
        nlat, nlon, edges, _, kind = paths.load(*box, progress)
    except osm.AreaTooLarge:
        raise RouteError("wide")
    except osm.OsmError as e:
        log.warning("Rues indisponibles : %s", e)
        raise RouteError("paths")
    progress.phase("coverage")
    a, b = edges.T
    keep = (kind != osm.MINOR) & _inside(town["contour"], (nlat[a] + nlat[b]) / 2, (nlon[a] + nlon[b]) / 2, box)
    a, b, kind = a[keep], b[keep], kind[keep]
    if not len(a):
        raise RouteError("nothing")
    m_lon = M_LAT * math.cos(math.radians((south + north) / 2))
    length = np.hypot((nlon[a] - nlon[b]) * m_lon, (nlat[a] - nlat[b]) * M_LAT)
    count = np.maximum(np.ceil(length / SAMPLE_M).astype(int), 1)
    edge = np.repeat(np.arange(len(a)), count)
    t = (np.arange(len(edge)) - np.repeat(np.cumsum(count) - count, count) + .5) / count[edge]
    heading = _heading((nlon[b] - nlon[a]) * m_lon, (nlat[b] - nlat[a]) * M_LAT)[edge]
    first = _first_years(points, nlat[a][edge] + t * (nlat[b] - nlat[a])[edge], nlon[a][edge] + t * (nlon[b] - nlon[a])[edge], heading, box)
    progress.check_cancel()
    years = np.unique(first[first > 0]).tolist()
    done = np.zeros(len(a), dtype=np.int32)  # année où le tronçon a été pris
    for y in years:
        share = np.bincount(edge, weights=(first > 0) & (first <= y), minlength=len(a)) / count
        done[(done == 0) & (share >= SHARE)] = y

    def part(which):
        total = length[which].sum()
        if not total:
            return None
        return {"total_km": round(total / 1000, 1), "km": round(length[which & (done > 0)].sum() / 1000, 1),
                "percent": round(100 * length[which & (done > 0)].sum() / total, 1)}
    street = kind == osm.STREET
    left = np.flatnonzero(done == 0)
    left = left[np.argsort(-length[left], kind="stable")][:MAX_MISSING]
    e5 = np.round(np.stack([nlat[a[left]], nlon[a[left]], nlat[b[left]], nlon[b[left]]], axis=1) * 1e5).astype(int)
    total = length[street].sum() or 1
    return {"kind": "coverage", "town": town["nom"], "streets": part(street), "trails": part(kind == osm.TRAIL),
            "years": [[y, round(100 * length[street & (done > 0) & (done <= y)].sum() / total, 1)] for y in years],
            "missing": e5.tolist(), "bounds": [south, west, north, east]}


def followed(points, path, since, hidden=()):
    """{jour (année*1000+jour): part du parcours suivie ce jour-là}, à partir du jour `since`. Ce
    qui tombe dans une zone masquée ne compte pas."""
    lat, lon = np.array(path, dtype=np.float64).T
    x, y = novelty._mercator(lat * 1e6, lon * 1e6)
    along = np.r_[0, np.cumsum(np.hypot(np.diff(x), np.diff(y)))]
    at = np.arange(0, along[-1], 30)
    x, y, lat, lon = (np.interp(at, along, v) for v in (x, y, lat, lon))
    seen = np.ones(len(at), dtype=bool)
    for h_lat, h_lon, radius in hidden:
        seen &= np.hypot((lat - h_lat) * M_LAT, (lon - h_lon) * M_LAT * math.cos(math.radians(h_lat))) > radius + 40
    x, y = x[seen], y[seen]
    recent = np.flatnonzero(points.year.astype(np.int64) * 1000 + points.day >= since)
    if not len(x) or not len(recent):
        return {}
    index = HeatmapEngine._select(points, recent, lon.min() - .001, lat.min() - .001, lon.max() + .001, lat.max() + .001)
    if len(index) < 2:
        return {}
    breaks = np.cumsum(np.r_[0, (np.diff(index) != 1) | (np.diff(points.seg[index]) != 0)]).astype(np.int64)
    first = index[np.r_[0, np.flatnonzero(np.diff(breaks)) + 1]]
    day = points.year[first].astype(np.int64) * 1000 + points.day[first]
    parts = list(novelty._resample(breaks, points.lat[index], points.lon[index]))
    s, px, py = (np.concatenate([p[i] for p in parts]) for i in range(3))
    reach, out = 30 / math.cos(math.radians(float(lat.mean()))), {}
    of = day[s]
    for when in np.unique(of).tolist():
        here = of == when
        d, _ = cKDTree(np.c_[px[here], py[here]]).query(np.c_[x, y], distance_upper_bound=reach)
        out[when] = float(np.isfinite(d).mean())
    return out


def poster(points, lut, box, size, title, lines, dark=True):
    """Affiche : les traces de `box` (sud, ouest, nord, est), un titre et quelques chiffres."""
    from PIL import ImageFont
    width, height = size
    unit = width / 1000
    margin, foot = int(60 * unit), int(230 * unit)
    w, h = width - 2 * margin, height - margin - foot
    south, west, north, east = box
    x, y = novelty._mercator(np.array([south, north]) * 1e6, np.array([west, east]) * 1e6)
    scale = w / (x[1] - x[0])  # même largeur que le cadre demandé ; la hauteur suit le format
    cx, cy = x.mean(), y.mean()
    half_lon = math.degrees(w / scale / 2 / novelty.R)
    edge = novelty._to_e6(np.zeros(2), np.array([cy - h / scale / 2, cy + h / scale / 2]))[0] / 1e6
    idx = HeatmapEngine._select(points, np.arange(len(points)), (west + east) / 2 - half_lon, float(edge[0]), (west + east) / 2 + half_lon, float(edge[1]))
    heat = np.zeros((h, w), dtype=np.float32)
    px, py = novelty._mercator(points.lat[idx], points.lon[idx])
    px, py = (px - cx) * scale + w / 2, h / 2 - (py - cy) * scale
    stroke, pad = max(1, round(2.8 * unit)), 4
    cuts = np.flatnonzero((np.diff(idx) != 1) | (np.diff(points.seg[idx]) != 0)) + 1 if len(idx) else []
    for run in np.split(np.arange(len(idx)), cuts):
        if len(run) < 2:
            continue
        x0, y0 = max(0, int(px[run].min()) - pad), max(0, int(py[run].min()) - pad)
        x1, y1 = min(w, int(px[run].max()) + pad), min(h, int(py[run].max()) + pad)
        if x1 <= x0 or y1 <= y0:
            continue
        one = Image.new("L", (x1 - x0, y1 - y0))
        ImageDraw.Draw(one).line(list(zip((px[run] - x0).tolist(), (py[run] - y0).tolist())), fill=255, width=stroke, joint="curve")
        heat[y0:y1, x0:x1] += np.asarray(one, dtype=np.float32) / 255
    sharp = ndimage.gaussian_filter(heat, .3 * unit)
    glow = ndimage.gaussian_filter(heat, 3 * unit)
    # un seul passage se voit déjà bien à l'impression ; une dizaine atteint la couleur la plus vive
    tone = np.maximum(np.clip(sharp, 0, 1) * (.62 + .38 * np.clip(np.log(np.maximum(sharp, 1)) / math.log(10), 0, 1)), np.clip(glow * .5, 0, .45))
    back, ink, soft = ((13, 17, 25), (240, 244, 250), (140, 152, 170)) if dark else ((250, 249, 246), (24, 30, 40), (110, 118, 130))
    sheet = Image.new("RGB", size, back)
    tracks = Image.fromarray(lut[(tone * 255).astype(np.uint8)], "RGBA")
    if not dark:  # les dégradés sont faits pour un fond sombre : ici, de l'encre
        ink_map = np.zeros((h, w, 4), dtype=np.uint8)
        ink_map[..., :3], ink_map[..., 3] = (24, 60, 130), (np.clip(tone * 1.3, 0, 1) * 255).astype(np.uint8)
        tracks = Image.fromarray(ink_map, "RGBA")
    sheet.paste(tracks, (margin, margin), tracks)
    draw = ImageDraw.Draw(sheet)
    base = height - foot + int(40 * unit)
    draw.text((margin, base), title, font=ImageFont.load_default(int(96 * unit)), fill=ink)
    font = ImageFont.load_default(int(26 * unit))
    for i, text in enumerate(lines):
        draw.text((width - margin, base + int((18 + 38 * i) * unit)), text, font=font, fill=soft, anchor="ra")
    return sheet
