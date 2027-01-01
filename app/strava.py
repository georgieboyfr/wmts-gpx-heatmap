"""
Heatmap globale Strava, relayée depuis une adresse de tuiles choisie dans l'admin (un
strava-heatmap-proxy, https://github.com/patrickziegler/strava-heatmap-proxy, ou tout service
équivalent), et couche « jamais parcouru » : ce qui y est fréquenté, moins ses propres traces.

Le relais passe par le serveur plutôt que par le navigateur : l'adresse reste privée, un proxy
peut rester sur le réseau local, et le jeton de la carte protège aussi ces tuiles.
"""
import io
import logging
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from urllib.parse import urlsplit

import numpy as np
from PIL import Image
from scipy import ndimage

from . import __version__

log = logging.getLogger("strava")

LAYER = "strava"
UNSEEN_LAYER = "strava-unseen"
QUIET_LAYER = "strava-unseen-all"  # rues calmes comprises
ZOOM = (3, 15)
REF_ZOOM = 12  # zoom où l'on juge si un chemin est fréquenté (voir unseen_detail)
# adresse réduite à un hôte : chemins de strava-heatmap-proxy. Chez Strava, « run » regroupe
# course, trail, marche et randonnée (sport_Run : la course seule)
DEFAULT_PATH = "/identified/globalheat/run/hot/{z}/{x}/{y}.png?v=19"
MAX_URL_LENGTH = 1000
TIMEOUT_S = 10
MAX_TILE_BYTES = 5 * 1024 * 1024
CACHE_TILES = 200  # quelques dizaines de Ko chacune
CACHE_S = 6 * 3600

UNSEEN_RADIUS_M = 35.0  # plus près que ça d'une de ses traces, un chemin est connu (écarts du GPS)
MIN_HEAT = 0.5  # éclat d'un pixel sous lequel il ne s'agit que de quelques passages isolés
LEAST = 0.34  # et sous lequel une rue n'est pas retenue, même bien dessinée
LEAST_QUIET = 0.15  # idem quand on demande aussi les rues calmes
CLOSE = 0.4  # en part de UNSEEN_RADIUS_M : si près d'une trace, un chemin est connu quel que soit son sens
ALONGSIDE = 0.6  # plus loin, il ne l'est que s'il longe la trace (cosinus) : une rue qui la croise reste nouvelle
RIDGE = 0.12  # relief minimal d'un axe, en proportion de la fréquentation
FAINT, FAINT_RIDGE = 0.1, 0.05  # rue calme vue de près : éclat et relief minimaux de son axe, lissé
MIN_PIXELS = 40  # morceaux plus petits (tuile de 512 px) : restes en bordure d'un chemin connu


class StravaError(Exception):
    pass


def normalize_url(value) -> str:
    """Adresse de tuiles vérifiée et complétée, vide si la couche est désactivée."""
    if not isinstance(value, str):
        raise ValueError("Adresse Strava invalide")
    url = value.strip()
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        valid = parts.scheme in ("http", "https") and parts.hostname and (parts.port or True)
    except ValueError:
        valid = False
    if not valid or len(url) > MAX_URL_LENGTH or any(c.isspace() or ord(c) < 33 or ord(c) > 126 for c in url):
        raise ValueError("Adresse Strava invalide : http(s)://… attendu")
    if parts.path in ("", "/") and not parts.query:
        url = f"{parts.scheme}://{parts.netloc}{DEFAULT_PATH}"
    if not all(k in url for k in ("{z}", "{x}", "{y}")):
        raise ValueError("Adresse Strava invalide : elle doit contenir {z}, {x} et {y}")
    return url


class StravaRelay:
    def __init__(self, url=""):
        self._lock = threading.Lock()
        self._cache = OrderedDict()  # {adresse: (échéance, contenu, type)}
        self._last_log = None
        self._fetching = {}  # {adresse: verrou} : une seule demande à la fois par tuile
        self.url = normalize_url(url)

    @property
    def enabled(self):
        return bool(self.url)

    def tile(self, z: int, x: int, y: int):
        """Image de la tuile (contenu, type), None si la source n'en a pas (404)."""
        url = self.url.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))
        with self._lock:
            hit = self._cache.get(url)
            if hit and hit[0] > time.monotonic():
                self._cache.move_to_end(url)
                return hit[1:]
            turn, waiting, failed = self._fetching.get(url, (threading.Lock(), 0, []))
            self._fetching[url] = (turn, waiting + 1, failed)
        try:
            with turn:
                with self._lock:
                    hit = self._cache.get(url)
                if hit and hit[0] > time.monotonic():
                    return hit[1:]
                if failed:  # ceux qui attendaient n'ont pas à subir le même délai chacun à leur tour
                    raise StravaError(failed[0])
                try:
                    return self._fetch_and_keep(url)
                except StravaError as e:
                    failed.append(str(e))
                    raise
        finally:
            with self._lock:
                turn, waiting, failed = self._fetching.pop(url)
                if waiting > 1:
                    self._fetching[url] = (turn, waiting - 1, failed)

    def _fetch_and_keep(self, url):
        found = self._fetch(url)
        if found:
            with self._lock:
                self._cache[url] = (time.monotonic() + CACHE_S, *found)
                self._cache.move_to_end(url)
                while len(self._cache) > CACHE_TILES:
                    self._cache.popitem(last=False)
        return found

    def _fetch(self, url):
        request = urllib.request.Request(url, headers={"User-Agent": f"wmts-gpx-heatmap/{__version__}"})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_S) as r:
                kind = r.headers.get_content_type()
                if kind not in ("image/png", "image/webp", "image/jpeg"):
                    raise StravaError(f"réponse inattendue ({kind})")
                return r.read(MAX_TILE_BYTES), kind
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 404:
                return None
            reason = f"réponse {e.code}"
        except urllib.error.URLError as e:
            reason = str(e.reason)
        except (StravaError, OSError, ValueError) as e:
            reason = str(e)
        # une carte demande des dizaines de tuiles à la fois : un seul message par minute, sans
        # l'adresse complète (elle peut contenir une clé)
        if self._last_log is None or time.monotonic() - self._last_log > 60:
            self._last_log = time.monotonic()
            log.warning("Heatmap Strava (%s) : %s", urlsplit(url).hostname, reason)
        raise StravaError(reason)


def _rgba(content):
    try:
        tile = np.array(Image.open(io.BytesIO(content)).convert("RGBA"))
    except Exception as e:
        raise StravaError(f"image illisible ({e})")
    scale = max(tile.shape[0] // 256, 1)
    if tile.shape[:2] != (256 * scale, 256 * scale) or scale > 4:
        raise StravaError(f"taille de tuile inattendue ({tile.shape[1]}×{tile.shape[0]})")
    return tile, scale


def _heat(tile):
    """Fréquentation de 0 à 1 : les palettes de Strava vont du sombre au clair."""
    return tile[..., :3].max(axis=2) / 255.0 * (tile[..., 3] / 255.0)


def _ridges(heat, sigma, relief=RIDGE):
    """Axes des traits, clairs ou sombres : là où la fréquentation forme une crête, jugée en
    proportion de sa propre hauteur. Une rue calme reste ainsi visible à côté d'un boulevard."""
    xx, yy, xy = (ndimage.gaussian_filter(heat, sigma, order=o) for o in ((0, 2), (2, 0), (1, 1)))
    across = (xx + yy) / 2 - np.sqrt(((xx - yy) / 2) ** 2 + xy ** 2)  # courbure en travers du trait
    return -across * sigma ** 2 > relief * ndimage.gaussian_filter(heat, sigma) + 0.004


def _across(heat, sigma):
    """Direction (y, x) en travers des traits."""
    xx, yy, xy = (ndimage.gaussian_filter(heat, sigma, order=o) for o in ((0, 2), (2, 0), (1, 1)))
    angle = np.arctan2(2 * xy, xx - yy) / 2 + np.pi / 2  # axe de la courbure la plus négative
    return np.sin(angle), np.cos(angle)


def _popular(heat, least):
    """Chemins fréquentés d'une tuile : ce qui brille, et les axes des rues au-dessus de `least`."""
    return (heat >= MIN_HEAT) | ((heat >= least) & _ridges(heat, 1.0))


def _brighter(color):
    """Couleurs remontées à un éclat lisible sur un fond sombre comme sur un fond clair."""
    top = color.max(axis=2, keepdims=True).astype(np.float32)
    return np.clip(color * np.maximum(1, 215 / np.maximum(top, 1)), 0, 255).astype(np.uint8)


def _without_crumbs(keep, smallest):
    labels, count = ndimage.label(keep, structure=np.ones((3, 3)))
    if not count:
        return keep
    big = np.bincount(labels.ravel()) >= smallest
    # un morceau coupé par le bord continue sur la tuile voisine : toujours gardé
    big[np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))] = True
    big[0] = False
    return big[labels]


def _png(tile):
    out = io.BytesIO()
    Image.fromarray(tile).save(out, "PNG", compress_level=3)
    return out.getvalue()


def unseen(content: bytes, known_mask, least=LEAST) -> bytes:
    """PNG de la tuile réduite aux chemins fréquentés jamais parcourus, jusqu'au zoom REF_ZOOM.
    `known_mask(échelle)` rend les pixels proches de ses propres traces, ou None.

    De loin, un chemin fréquenté est dessiné bien plus large que les 35 m qui décident s'il est
    connu. On ne juge donc que son axe, puis tout le trait suit le sort de l'axe le plus proche."""
    tile, scale = _rgba(content)
    heat = _heat(tile)
    hot = _popular(heat, least)
    axis = hot & _ridges(heat, 1.0)
    known = known_mask(scale)
    fresh = axis if known is None else axis & ~known
    fresh = _without_crumbs(fresh, 7 * scale)
    if not fresh.any():
        return _png(np.zeros_like(tile))
    nearest = ndimage.distance_transform_edt(~axis, return_distances=False, return_indices=True)
    keep = hot & fresh[tuple(nearest)]
    # trait épaissi d'un pixel : un chemin d'un pixel de large se perd sur le fond de carte
    gap, source = ndimage.distance_transform_edt(~fresh, return_indices=True)
    keep |= gap <= 0.5 * scale
    out = tile[tuple(source)]
    out[..., :3] = _brighter(out[..., :3])
    out[..., 3] = 255
    out[~keep] = 0
    return _png(out)


def unseen_detail(content: bytes, near_tracks, overview: bytes, column: int, row: int, parts: int, least=LEAST) -> bytes:
    """Même chose au-delà de REF_ZOOM. `overview` est la tuile de REF_ZOOM qui contient celle-ci,
    à la case (column, row) d'un découpage en parts × parts. Strava étale ses couleurs selon le
    zoom : une même rue, orange de loin, devient sombre de près. La fréquentation et la couleur
    sont donc lues dans la vue d'ensemble, et seul le tracé précis vient de la tuile. Les rues
    calmes, elles, se perdent dans la vue d'ensemble : on les cherche dans la tuile même.

    `near_tracks(échelle)` : voir HeatmapEngine.near_tracks, avec directions."""
    tile, scale = _rgba(content)
    whole, _ = _rgba(overview)
    size, step = tile.shape[0], whole.shape[0] // parts
    # un peu plus large que la case, pour ne pas couper les chemins au bord
    pad = 2
    wide = np.pad(whole, ((pad, pad), (pad, pad), (0, 0)), mode="edge")
    crop = wide[row * step:(row + 1) * step + 2 * pad, column * step:(column + 1) * step + 2 * pad]
    hot = _without_crumbs(_popular(_heat(crop), least), 8)  # bouts de rue juste au seuil
    quiet = least < LEAST
    if not hot.any() and not quiet:
        return _png(np.zeros_like(tile))
    color = crop.copy()
    if hot.any():
        color = crop[tuple(ndimage.distance_transform_edt(~hot, return_distances=False, return_indices=True))].copy()
    color[..., 3] = ndimage.binary_dilation(hot) * 255

    def enlarge(a, how):
        ratio = size / step
        edge = round(pad * ratio)
        big = Image.fromarray(a).resize((round(a.shape[1] * ratio), round(a.shape[0] * ratio)), how)
        return np.array(big)[edge:edge + size, edge:edge + size]
    popular = enlarge(color[..., 3], Image.NEAREST) > 0
    heat = _heat(tile)
    line = (heat >= MIN_HEAT) | ((heat >= 0.1) & _ridges(heat, 1.25 * scale))
    keep = line & popular
    if quiet:  # lissé : une rue est un trait large, un passage isolé ne fait qu'un pixel
        smooth = ndimage.gaussian_filter(heat, scale)
        keep |= (smooth >= FAINT) & _ridges(smooth, 1.25 * scale, FAINT_RIDGE)
    found = near_tracks(scale)
    if found is not None:
        near, gap, dy, dx = found
        across_y, across_x = _across(heat, 1.5 * scale)
        keep &= ~(near & ((gap <= CLOSE) | (np.abs(dy * across_y + dx * across_x) > ALONGSIDE)))
    keep = _without_crumbs(keep, MIN_PIXELS * scale * scale / 4)
    shade = np.where(popular[..., None], enlarge(color[..., :3], Image.BILINEAR), tile[..., :3])
    out = np.dstack([_brighter(shade), np.full((size, size), 255, dtype=np.uint8)])
    out[~keep] = 0
    return _png(out)
