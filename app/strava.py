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
ZOOM = (3, 15)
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


def unseen(content: bytes, known_mask) -> bytes:
    """PNG de la tuile réduite aux chemins fréquentés jamais parcourus. `known_mask(échelle)`
    rend les pixels proches de ses propres traces (ou None) ; échelle 2 = tuile de 512 px."""
    try:
        tile = np.array(Image.open(io.BytesIO(content)).convert("RGBA"))
    except Exception as e:
        raise StravaError(f"image illisible ({e})")
    scale = max(tile.shape[0] // 256, 1)
    if tile.shape[:2] != (256 * scale, 256 * scale) or scale > 4:
        raise StravaError(f"taille de tuile inattendue ({tile.shape[1]}×{tile.shape[0]})")
    # les palettes de Strava vont du sombre au clair : l'éclat donne la fréquentation
    heat = tile[..., :3].max(axis=2) / 255.0 * (tile[..., 3] / 255.0)
    keep = heat >= MIN_HEAT
    known = known_mask(scale)
    if known is not None:
        keep &= ~known
    labels, count = ndimage.label(keep, structure=np.ones((3, 3)))
    if count:
        sizes = np.bincount(labels.ravel())
        # un morceau coupé par le bord continue sur la tuile voisine : toujours gardé
        edge = np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))
        big = sizes >= MIN_PIXELS * scale * scale / 4
        big[edge] = True
        big[0] = False
        keep = big[labels]
    tile[~keep] = 0
    out = io.BytesIO()
    Image.fromarray(tile).save(out, "PNG", compress_level=3)
    return out.getvalue()
