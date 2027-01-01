import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Literal, Tuple
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

import mercantile
import segno
from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, elevation, explore, garmin_account, garmin_course, garmin_sync, gpsart, gradients, heatmap, lettering, osm, privacy, sports, strava, watcher
from .gpx_utils import is_gpx, normalize_path
from .jobs import JobCancelled, JobManager, LogBuffer
from .saved_routes import Full, SavedRoutes
from .settings import Settings, load_config

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("main")
LOG_BUFFER = LogBuffer()
logging.getLogger().addHandler(LOG_BUFFER)
# l'admin interroge l'API toutes les secondes : inutile d'en remplir les logs d'accès
logging.getLogger("uvicorn.access").addFilter(lambda record: "/admin/api/" not in record.getMessage())

CONFIG_PATH, CONFIG = load_config(
    os.environ.get("CONFIG_PATH", "/config/config.yaml"),
    Path(__file__).resolve().parent.parent / "config.yaml",
    os.environ.get("BASE_URL"),
)

LAYER = CONFIG["server"]["layer_name"]
TITLE = CONFIG["server"]["layer_title"]
BASE_URL = CONFIG["server"]["base_url"].rstrip("/")
WATCH_DIR = CONFIG["paths"]["gpx_watch"]
DATA_DIR = Path(CONFIG["paths"]["db"]).parent
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
STATIC_DIR = Path(__file__).parent / "static"
STARTED_AT = time.time()
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
SESSION_COOKIE = "wmts_admin"
SESSION_MAX_AGE = 30 * 24 * 3600
CURRENT = "current"  # suffixe de la couche de l'année en cours : <layer>-current
UNKNOWN = object()  # nom de couche inexistant
TILE_CACHE_S = int(CONFIG["server"].get("tile_cache_seconds", 300))
# adresses d'exemple : si BASE_URL n'a pas été réglée, l'adresse de la requête la remplace
PLACEHOLDER_HOSTS = {"ton-nas", "your-nas", "nas", "localhost", "127.0.0.1", "heatmap.example.com"}
BASE_URL_IS_PLACEHOLDER = (urlsplit(BASE_URL).hostname or "") in PLACEHOLDER_HOSTS
ENV_MAP_TOKEN = os.environ.get("MAP_TOKEN", "").strip()
if ENV_MAP_TOKEN and not privacy.TOKEN_RE.fullmatch(ENV_MAP_TOKEN):
    raise ValueError("MAP_TOKEN invalide : 8 à 128 caractères parmi A-Z a-z 0-9 _ -")

settings = Settings(CONFIG, CONFIG["paths"].get("settings") or DATA_DIR / "settings.json")
ENV_STRAVA_URL = strava.normalize_url(os.environ.get("STRAVA_URL", ""))


def _strava_url():
    """Adresse choisie dans l'admin (vide = désactivée), sinon celle de STRAVA_URL."""
    saved = settings.strava_url
    return ENV_STRAVA_URL if saved is None else saved


strava_relay = strava.StravaRelay(_strava_url())


def _make_engine():
    try:
        return heatmap.HeatmapEngine(settings.effective())
    except ValueError:
        if "render" not in settings.overrides():
            raise
        log.exception("Réglages de rendu de l'admin invalides : retour aux valeurs de config.yaml")
        settings.reset("render")
        return heatmap.HeatmapEngine(settings.effective())


engine = _make_engine()
account = garmin_account.GarminAccount(
    os.environ.get("GARMIN_TOKEN_STORE", "/data/garmin_tokens"),
    DATA_DIR / "garmin_state.json",
    env_email=os.environ.get("GARMIN_EMAIL"),
    env_password=os.environ.get("GARMIN_PASSWORD"),
)
garmin = garmin_sync.GarminSync(WATCH_DIR, DATA_DIR / "garmin_sync.json")
jobs = JobManager()
ground = elevation.Elevation(DATA_DIR / "elevation")
saved_routes = SavedRoutes(DATA_DIR / "routes")
route_finder = gpsart.RouteFinder(DATA_DIR / "osm", osm.urls_from_env(os.environ.get("OVERPASS_URL")),
                                  threads=max(1, min(4, heatmap._available_cpus() - 1)))

_garmin_wakeup = threading.Event()
_next_garmin_sync = None


# ---------- tâches ----------

def _rescan_job(job):
    r = engine.sync_folder(WATCH_DIR, progress=job)
    return {"fichiers importés": r["imported"], "fichiers retirés": r["removed"]}


def submit_rescan(label="Analyse du dossier surveillé"):
    return jobs.submit("rescan", label, _rescan_job, unique=True)


def submit_reindex():
    def run(job):
        r = engine.reindex(WATCH_DIR, progress=job)
        return {"fichiers importés": r["imported"], "points": engine.point_count}
    return jobs.submit("reindex", "Réindexation complète", run, unique=True)


def submit_rerender(label="Recalcul de toutes les tuiles"):
    def run(job):
        engine.rerender_all(progress=job)
        return {"tuiles": engine.tile_count(max_age=0)}
    engine.pending_rerender.add()
    return jobs.submit("rerender", label, run, unique=True)


def submit_layers_rerender(keys):
    keys = sorted(keys, key=str)

    def run(job):
        engine.rerender_all(progress=job, layers=keys, include_global=False)
        return {"tuiles": engine.tile_count(max_age=0)}
    engine.pending_rerender.add(keys)
    return jobs.submit("rerender-layers", f"Recalcul des tuiles {', '.join(map(str, keys))}", run)


def submit_zones():
    def run(job):
        engine.render_zones(progress=job)
        return {"tuiles": engine.tile_count(max_age=0)}
    return jobs.submit("zones", "Recalcul des tuiles autour des zones masquées", run)


def submit_backfill():
    def run(job):
        return {"fichiers lus": engine.backfill_activities(progress=job)}
    return jobs.submit("backfill", "Lecture des dates et des sports des activités", run, unique=True)


def resume_interrupted():
    """Reprend les recalculs qu'un arrêt du service a laissés en plan (les tuiles d'un import
    interrompu sont reprises par l'import initial)."""
    layers = engine.pending_rerender.layers
    if layers is None:
        submit_rerender("Reprise du recalcul interrompu")
    elif layers:
        submit_layers_rerender(layers)
    missing = [k for k in engine.missing_groups() if k not in (layers or [])] if layers is not None else []
    if missing:
        submit_layers_rerender(missing)
    if engine.pending_rerender.boxes:
        submit_zones()


def submit_retry(paths):
    def run(job):
        return {"fichiers retentés": engine.bulk_ingest(paths, force=True, progress=job)}
    return jobs.submit("retry", f"Nouvel essai de {len(paths)} fichier(s)", run)


def _garmin_job(job):
    cfg = settings.effective()["garmin"]
    client = account.client()
    ingested = set()

    def on_batch(paths):
        engine.bulk_ingest(paths, progress=job)
        ingested.update(paths)

    try:
        new_files = garmin.sync(client, on_batch=on_batch, ingest_batch_size=cfg["ingest_batch_size"],
                                lookback_days=cfg["lookback_days_first_sync"], progress=job)
    except BaseException as e:
        if not isinstance(e, JobCancelled):
            account.invalidate()
            account.record_error(e)
        if any(p not in ingested for p in garmin.downloaded):
            submit_rescan("Rattrapage après une sync Garmin interrompue")
        raise
    account.record_sync(len(new_files))
    return {"nouvelles activités": len(new_files)}


def submit_garmin_sync(label="Synchronisation Garmin"):
    return jobs.submit("garmin", label, _garmin_job, lane="garmin", unique=True)


_watch_lock = threading.Lock()
_watch_ingest, _watch_remove = set(), set()
_watch_job_queued = False


def _on_watch_ready(to_ingest, to_remove):
    """Fichiers prêts signalés par le watcher : regroupés dans une seule tâche tant
    qu'elle n'a pas démarré."""
    global _watch_job_queued
    with _watch_lock:
        _watch_ingest.difference_update(to_remove)
        _watch_remove.difference_update(to_ingest)
        _watch_ingest.update(to_ingest)
        _watch_remove.update(to_remove)
        if _watch_job_queued:
            return
        _watch_job_queued = True
    jobs.submit("watch", "Import automatique (dossier surveillé)", _watch_job)


def _watch_job(job):
    global _watch_job_queued
    with _watch_lock:
        ingest, remove = sorted(_watch_ingest), sorted(_watch_remove)
        _watch_ingest.clear()
        _watch_remove.clear()
        _watch_job_queued = False
    job.label = f"Import automatique : {len(ingest)} fichier(s)" + (f", {len(remove)} retiré(s)" if remove else "")
    removed = engine.remove_files(remove, progress=job) if remove else 0
    imported = engine.bulk_ingest(ingest, progress=job) if ingest else 0
    return {"fichiers importés": imported, "fichiers retirés": removed}


def _garmin_loop():
    """Sync automatique selon les réglages courants (relus à chaque réveil : activer la
    sync, changer l'intervalle ou connecter le compte depuis l'admin prend effet aussitôt)."""
    global _next_garmin_sync
    last_run = None
    while True:
        cfg = settings.effective()["garmin"]
        timeout = None
        if cfg["enabled"] and account.is_configured():
            interval = cfg["sync_interval_minutes"] * 60
            if last_run is None or time.time() >= last_run + interval:
                submit_garmin_sync("Synchronisation Garmin automatique")
                last_run = time.time()
            _next_garmin_sync = last_run + interval
            timeout = max(1.0, _next_garmin_sync - time.time())
        else:
            _next_garmin_sync = None
        _garmin_wakeup.wait(timeout)
        _garmin_wakeup.clear()


@asynccontextmanager
async def lifespan(app):
    # le watcher démarre AVANT l'import initial : rien de ce qui est déposé pendant
    # l'import n'est manqué (tout passe par la même file de tâches)
    observer = watcher.start_watcher(_on_watch_ready, WATCH_DIR, ignore=garmin.is_claimed)
    log.info("Watcher démarré sur %s", WATCH_DIR)
    submit_rescan("Import initial")
    if engine.needs_backfill():
        # base créée avant les couches par année ou par sport : chaque activité est relue une fois
        submit_backfill()
    resume_interrupted()
    if BASE_URL_IS_PLACEHOLDER:
        log.warning("BASE_URL non définie (%s) : l'adresse vue par le client est utilisée dans GetCapabilities. "
                    "Définir BASE_URL avec l'adresse publique du service.", BASE_URL)
    if not map_token():
        log.info("Carte accessible sans jeton : à protéger depuis l'admin (onglet Confidentialité) "
                 "si le service est ouvert sur internet.")
    threading.Thread(target=_garmin_loop, daemon=True, name="garmin-loop").start()
    if not ADMIN_TOKEN:
        log.warning("ADMIN_TOKEN non défini : l'administration (/admin) est désactivée.")
    yield
    observer.stop()
    observer.join(timeout=5)


app = FastAPI(title="WMTS GPX Heatmap", version=__version__, lifespan=lifespan)

# CORS ouvert en lecture seule (GET) : nécessaire pour que des applis web en JS
# (Leaflet, OpenLayers, MapLibre GL...) sur un autre domaine/port puissent charger
# les tuiles. Les actions d'administration exigent soit le jeton en en-tête
# Authorization, soit la session de l'admin ET un en-tête X-Requested-With : une page
# tierce ne peut envoyer ni l'un ni l'autre (requête préliminaire CORS refusée).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)


# ---------- accès à la carte ----------

def map_token() -> str:
    """Jeton exigé pour lire la carte et ses tuiles, vide si elle est publique."""
    return ENV_MAP_TOKEN or settings.map_token


PROTECTED = re.compile(r"/(wmts|tiles|map)(/|\.json$|$)")


class MapAccess:
    """Jeton d'accès placé dans l'adresse : /t/<jeton>/tiles/... Les applis de cartes ne
    savent envoyer ni en-tête ni cookie, mais acceptent toutes une adresse. Le préfixe est
    retiré avant le routage : les mêmes routes servent avec et sans jeton."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, prefix, token = scope["path"], "", map_token()
        if path.startswith("/t/"):
            supplied, _, rest = path[3:].partition("/")
            # sans jeton défini, une ancienne adresse avec préfixe ne donne pas accès
            if not token or not secrets.compare_digest(supplied.encode(), token.encode()) \
                    or not PROTECTED.match("/" + rest):
                return await Response(status_code=404)(scope, receive, send)
            prefix, path = f"/t/{token}", "/" + rest
            scope = {**scope, "path": path, "raw_path": path.encode()}
        elif token and PROTECTED.match(path):
            return await Response("Jeton d'accès requis", status_code=403)(scope, receive, send)
        await self.app({**scope, "map_prefix": prefix}, receive, send)


app.add_middleware(MapAccess)


def public_base(request: Request, prefix=None) -> str:
    """Adresse publique du service, avec le jeton de la requête s'il y en a un. Si BASE_URL
    est restée sur sa valeur d'exemple, c'est celle par laquelle le client est arrivé."""
    base = BASE_URL
    if BASE_URL_IS_PLACEHOLDER and request.headers.get("host"):
        proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
        host = request.headers.get("x-forwarded-host", request.headers["host"]).split(",")[0].strip()
        if proto in ("http", "https") and re.fullmatch(r"[\w.\-\[\]:]+", host):
            base = f"{proto}://{host}"
    return base + (request.scope.get("map_prefix", "") if prefix is None else prefix)


# ---------- WMTS ----------

def layer_key(name):
    """Couche servie sous un nom : None pour la couche « toutes années » (<layer>), l'année
    pour <layer>-2024 ou <layer>-current, l'identifiant pour <layer>-run, <layer>-new...
    UNKNOWN si le nom ne correspond à rien."""
    if name == LAYER:
        return None
    prefix, suffix = (name or "")[:len(LAYER) + 1], (name or "")[len(LAYER) + 1:]
    if prefix == LAYER + "-":
        if suffix == CURRENT:
            return heatmap.current_year()
        if len(suffix) == 4 and suffix.isascii() and suffix.isdigit():
            return int(suffix)
        if suffix in sports.SPORTS or suffix in sports.GROUPS or suffix == gradients.NEW:
            return suffix
    return UNKNOWN


def wmts_layer_key(name):
    # un autre nom sert la couche globale : des clients WMTS ignorent le nom de couche
    key = layer_key(name)
    return None if key is UNKNOWN else key


def layers():
    """Couches publiées : (identifiant, titre, clé, type), la globale d'abord, puis celle de
    l'année en cours, une par année d'historique, une par sport et les nouveaux chemins."""
    year = heatmap.current_year()
    out = [(LAYER, TITLE, None, "all"), (f"{LAYER}-{CURRENT}", f"{TITLE} — année en cours ({year})", year, CURRENT)]
    for key in engine.layer_keys():
        if key == gradients.NEW:
            out.append((f"{LAYER}-{key}", f"{TITLE} — nouveaux chemins ({year})", key, "new"))
        elif isinstance(key, str):
            out.append((f"{LAYER}-{key}", f"{TITLE} — {sports.TITLES[key]}", key, "sport"))
        else:
            out.append((f"{LAYER}-{key}", f"{TITLE} — {key}", key, "year"))
    return out


def _layer_xml(ident, title, base_url):
    ident = escape(ident, {'"': "&quot;"})
    return f"""
    <Layer>
      <ows:Title>{escape(title)}</ows:Title>
      <ows:WGS84BoundingBox>
        <ows:LowerCorner>-180 -85.051129</ows:LowerCorner>
        <ows:UpperCorner>180 85.051129</ows:UpperCorner>
      </ows:WGS84BoundingBox>
      <ows:Identifier>{ident}</ows:Identifier>
      <ows:BoundingBox crs="urn:ogc:def:crs:EPSG::3857">
        <ows:LowerCorner>-20037508.342789 -20037508.342789</ows:LowerCorner>
        <ows:UpperCorner>20037508.342789 20037508.342789</ows:UpperCorner>
      </ows:BoundingBox>
      <Style isDefault="true">
        <ows:Identifier>default</ows:Identifier>
      </Style>
      <Format>image/png</Format>
      <TileMatrixSetLink>
        <TileMatrixSet>GoogleMapsCompatible</TileMatrixSet>
      </TileMatrixSetLink>
      <ResourceURL format="image/png" resourceType="tile"
        template="{base_url}/wmts/1.0.0/{ident}/default/GoogleMapsCompatible/{{TileMatrix}}/{{TileRow}}/{{TileCol}}.png"/>
    </Layer>"""


def build_capabilities(base_url) -> str:
    params = engine.params
    base_url = escape(base_url, {'"': "&quot;"})
    origin_x, origin_y = -20037508.342789244, 20037508.342789244
    matrices = []
    for z in range(params.min_zoom, params.max_zoom + 1):
        scale_denom = 559082264.028717 / (2 ** z)
        matrix_wh = 2 ** z
        matrices.append(f"""
      <TileMatrix>
        <ows:Identifier>{z}</ows:Identifier>
        <ScaleDenominator>{scale_denom:.6f}</ScaleDenominator>
        <TopLeftCorner>{origin_x} {origin_y}</TopLeftCorner>
        <TileWidth>256</TileWidth>
        <TileHeight>256</TileHeight>
        <MatrixWidth>{matrix_wh}</MatrixWidth>
        <MatrixHeight>{matrix_wh}</MatrixHeight>
      </TileMatrix>""")
    matrices_xml = "".join(matrices)
    layers_xml = "".join(_layer_xml(ident, title, base_url) for ident, title, *_ in layers())

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Capabilities xmlns="http://www.opengis.net/wmts/1.0"
              xmlns:ows="http://www.opengis.net/ows/1.1"
              xmlns:xlink="http://www.w3.org/1999/xlink"
              xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
              version="1.0.0">
  <ows:ServiceIdentification>
    <ows:Title>{escape(TITLE)}</ows:Title>
    <ows:ServiceType>OGC WMTS</ows:ServiceType>
    <ows:ServiceTypeVersion>1.0.0</ows:ServiceTypeVersion>
  </ows:ServiceIdentification>
  <Contents>{layers_xml}
    <TileMatrixSet>
      <ows:Identifier>GoogleMapsCompatible</ows:Identifier>
      <ows:SupportedCRS>urn:ogc:def:crs:EPSG::3857</ows:SupportedCRS>{matrices_xml}
    </TileMatrixSet>
  </Contents>
  <ServiceMetadataURL xlink:href="{base_url}/wmts?SERVICE=WMTS&amp;REQUEST=GetCapabilities"/>
</Capabilities>"""


_transparent_png = None


def transparent_png() -> bytes:
    global _transparent_png
    if _transparent_png is None:
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGBA", (256, 256), (0, 0, 0, 0)).save(buf, format="PNG")
        _transparent_png = buf.getvalue()
    return _transparent_png


def tile_headers():
    # une tuile change à chaque import touchant sa zone : gardée quelques minutes sans rien
    # redemander (déplacements de la carte), puis revalidée (réponse 304 sans contenu si son
    # ETag est toujours valable). `private` : un cache partagé ne la garde pas si elle est protégée
    scope = "private" if map_token() else "public"
    return {"Cache-Control": f"{scope}, max-age={TILE_CACHE_S}" if TILE_CACHE_S > 0 else "no-cache"}


def serve_tile(z: int, x: int, y: int, request: Request, key=None, hd=False) -> Response:
    try:
        path = engine.hd_tile(z, x, y, key) if hd else engine.tile_path(z, x, y, key)
        if path is None:
            raise FileNotFoundError
        with open(path, "rb") as f:
            content = f.read()
            st = os.fstat(f.fileno())
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
    except (FileNotFoundError, NotADirectoryError):
        content, etag = transparent_png(), '"empty"'

    headers = {**tile_headers(), "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=content, media_type="image/png", headers=headers)


@app.get("/wmts")
def wmts_kvp(request: Request):
    # les noms de paramètres KVP sont insensibles à la casse (norme OGC)
    params = {k.upper(): v for k, v in request.query_params.items()}
    req = params.get("REQUEST", "").upper()
    if req == "GETCAPABILITIES":
        return Response(content=build_capabilities(public_base(request)), media_type="application/xml")
    if req == "GETTILE":
        try:
            # TileMatrix vaut normalement "12", mais certains clients envoient "EPSG:3857:12"
            z = int(params["TILEMATRIX"].rsplit(":", 1)[-1])
            y = int(params["TILEROW"])
            x = int(params["TILECOL"])
        except (KeyError, ValueError):
            return Response(status_code=400, content="Paramètres TILEMATRIX / TILEROW / TILECOL manquants ou invalides")
        return serve_tile(z, x, y, request, wmts_layer_key(params.get("LAYER")))
    return Response(status_code=400, content="REQUEST non supportée (GetCapabilities / GetTile)")


@app.get("/wmts/1.0.0/{layer}/default/GoogleMapsCompatible/{z}/{y}/{x}.png")
def wmts_restful(layer: str, z: int, y: int, x: int, request: Request):
    return serve_tile(z, x, y, request, wmts_layer_key(layer))


# ---------- tuiles XYZ et page de la carte ----------

def _xyz(layer, z, x, y, request, hd):
    key = layer_key(layer)
    if key is UNKNOWN:
        raise HTTPException(404, "Couche inconnue")
    return serve_tile(z, x, y, request, key, hd)


def strava_zoom(unseen=False):
    """Zooms servis. Hors de ceux des traces, rien ne dit ce qui a déjà été parcouru."""
    lo, hi = strava.ZOOM
    return [max(lo, engine.params.min_zoom), min(hi, engine.params.max_zoom)] if unseen else [lo, hi]


def _strava_tile(z, x, y, least=None):
    """`least` : fréquentation à partir de laquelle un chemin inconnu est montré, None pour tout Strava."""
    unseen = least is not None
    lo, hi = strava_zoom(unseen)
    if not strava_relay.enabled or not lo <= z <= hi or x >= 2 ** z or y >= 2 ** z:
        raise HTTPException(404, "Tuile Strava indisponible")
    try:
        tile = strava_relay.tile(z, x, y)
        if tile and unseen:
            def known(scale, directions=False):
                return engine.near_tracks(z, x, y, scale, strava.UNSEEN_RADIUS_M, directions)
            up = z - strava.REF_ZOOM
            try:
                overview = strava_relay.tile(strava.REF_ZOOM, x >> up, y >> up) if up > 0 else None
            except strava.StravaError:
                overview = None  # à défaut, on juge sur la tuile seule
            tile = (strava.unseen_detail(tile[0], lambda scale: known(scale, True), overview[0], x % 2 ** up, y % 2 ** up, 2 ** up, least) if overview
                    else strava.unseen(tile[0], known, least)), "image/png"
    except strava.StravaError:
        return Response("Heatmap Strava injoignable", status_code=502, headers={"Cache-Control": "no-store"})
    if tile is None:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    # « jamais parcouru » change à chaque activité importée, la heatmap Strava de loin en loin
    age = TILE_CACHE_S if unseen else 86400
    return Response(content=tile[0], media_type=tile[1], headers={"Cache-Control": f"private, max-age={age}"})


# déclarées avant les routes /tiles/{layer}/..., qui les captureraient
def _forgotten(years, z, x, y, scale):
    if years not in heatmap.FORGOTTEN_YEARS or x >= 2 ** z or y >= 2 ** z:
        raise HTTPException(404, "Tuile inconnue")
    content = engine.forgotten_tile(years, z, x, y, scale)
    return Response(transparent_png() if content is None else content, media_type="image/png", headers=tile_headers())


@app.get("/tiles/forgotten-{years:int}/{z:int}/{x:int}/{y:int}@2x.png")
def forgotten_hd_tile(years: int, z: int, x: int, y: int):
    return _forgotten(years, z, x, y, 2)


@app.get("/tiles/forgotten-{years:int}/{z:int}/{x:int}/{y:int}.png")
def forgotten_tile(years: int, z: int, x: int, y: int):
    """Ses chemins où l'on n'est pas repassé depuis `years` ans."""
    return _forgotten(years, z, x, y, 1)


@app.get(f"/tiles/{strava.LAYER}/{{z:int}}/{{x:int}}/{{y:int}}.png")
def strava_tile(z: int, x: int, y: int):
    """Heatmap globale Strava, relayée depuis l'adresse réglée dans l'admin."""
    return _strava_tile(z, x, y)


@app.get(f"/tiles/{strava.UNSEEN_LAYER}/{{z:int}}/{{x:int}}/{{y:int}}.png")
def strava_unseen_tile(z: int, x: int, y: int):
    """Chemins fréquentés sur Strava où aucune de ses traces ne passe."""
    return _strava_tile(z, x, y, strava.LEAST)


@app.get(f"/tiles/{strava.QUIET_LAYER}/{{z:int}}/{{x:int}}/{{y:int}}.png")
def strava_quiet_tile(z: int, x: int, y: int):
    """La même, rues calmes comprises."""
    return _strava_tile(z, x, y, strava.LEAST_QUIET)


@app.get("/tiles/{layer}/{z:int}/{x:int}/{y:int}@2x.png")
def xyz_tile_hd(layer: str, z: int, x: int, y: int, request: Request):
    return _xyz(layer, z, x, y, request, True)


@app.get("/tiles/{layer}/{z:int}/{x:int}/{y:int}.png")
def xyz_tile(layer: str, z: int, x: int, y: int, request: Request):
    return _xyz(layer, z, x, y, request, False)


@app.get("/tiles/{layer}.json")
def tilejson(layer: str, request: Request):
    """TileJSON : adresse, zooms et emprise d'une couche, lus par MapLibre, Mapbox, QGIS..."""
    title = next((t for ident, t, *_ in layers() if ident == layer), None)
    if title is None:
        raise HTTPException(404, "Couche inconnue")
    out = {"tilejson": "2.2.0", "name": title, "scheme": "xyz",
           "tiles": [f"{public_base(request)}/tiles/{layer}/{{z}}/{{x}}/{{y}}.png"],
           "minzoom": engine.params.min_zoom, "maxzoom": engine.params.max_zoom}
    bounds = engine.data_bounds()
    return {**out, "bounds": bounds} if bounds else out


@app.get("/map", include_in_schema=False)
def map_page():
    # le jeton est dans l'adresse : seul le domaine est transmis au fond de carte
    return FileResponse(STATIC_DIR / "map.html", headers={
        "Cache-Control": "no-cache", "Referrer-Policy": "strict-origin-when-cross-origin",
        "X-Robots-Tag": "noindex"})


@app.get("/map/passes")
def map_passes(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), radius: float = Query(default=20, ge=5, le=150)):
    """Historique d'un endroit : nombre d'activités qui y passent, première et dernière."""
    return Response(json.dumps(engine.passes(lat, lon, radius)), media_type="application/json", headers={"Cache-Control": "no-store"})


@app.get("/map/timeline/{year:int}.json")
def map_timeline(year: int, request: Request):
    """Traces d'une année, pour l'animer sur la carte."""
    if year not in engine.pts.years():
        raise HTTPException(404, "Aucune activité cette année-là")
    content = json.dumps(engine.timeline(year), separators=(",", ":")).encode()
    headers = {**tile_headers(), "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        content = gzip.compress(content, 5)
        headers["Content-Encoding"] = "gzip"
    return Response(content=content, media_type="application/json", headers=headers)


@app.get("/map.json")
def map_info():
    return {"title": TITLE, "zoom": [engine.params.min_zoom, engine.params.max_zoom],
            "bounds": engine.data_bounds(), "home": engine.home(), "groups": sports.GROUPS,
            "forgotten": engine.forgotten_years(),
            "strava": [{"id": strava.LAYER, "zoom": strava_zoom()}, {"id": strava.UNSEEN_LAYER, "zoom": strava_zoom(True)},
                       {"id": strava.QUIET_LAYER, "zoom": strava_zoom(True)}]
            if strava_relay.enabled else [],
            "routes": {"km": gpsart.KM, "chars": lettering.MAX_CHARS, "shapes": {k: v.round(3).tolist() for k, v in gpsart.SHAPES.items()},
                       "terrains": gpsart.TERRAINS, "via": gpsart.MAX_VIA, "keep": bool(map_token()), "garmin": bool(map_token()) and account.is_configured(),
                       "prefer": [p for p in gpsart.PREFERENCES if p != "popular" or strava_relay.enabled]} if routes_enabled() else None,
            "layers": [{"id": ident, "key": key, "kind": kind} for ident, _, key, kind in layers()]}


# --- parcours en forme de dessin ---

def routes_enabled():
    """Une recherche occupe le serveur et interroge OpenStreetMap : réservée aux cartes protégées
    par un jeton, sauf si ROUTES_PUBLIC l'ouvre à tous."""
    return bool(map_token() or os.environ.get("ROUTES_PUBLIC", "").lower() in ("1", "true", "yes")) and gpsart.available()


class RouteBody(BaseModel):
    lat: float = Field(ge=-75, le=75)
    lon: float = Field(ge=-180, le=180)
    km: float = Field(ge=gpsart.KM[0], le=gpsart.KM[1])
    discover: bool = False  # boucle passant par le plus de chemins nouveaux, sans dessin
    since: Literal[1, 2, 3, 5] | None = None  # découverte : un chemin pas repris depuis tant d'années compte comme nouveau
    climb: int = Field(default=0, ge=gpsart.CLIMB[0], le=gpsart.CLIMB[1])  # découverte : dénivelé voulu, 0 = peu importe
    terrain: Literal["any", "trail", "road"] = "any"
    via: List[Tuple[float, float]] = Field(default=[], max_length=gpsart.MAX_VIA)  # découverte : points où passer
    shape: str | None = None
    text: str | None = Field(default=None, max_length=20)
    drawing: List[List[float]] | None = Field(default=None, max_length=2000)
    closed: bool = True  # boucle, ou aller simple (texte et dessin)
    prefer: Literal["popular", "unseen", "none"] = "popular"
    name: str = Field(default="", max_length=60)


@app.post("/map/routes")
def start_route_search(body: RouteBody):
    if not routes_enabled():
        raise HTTPException(404, "Dessin de parcours désactivé")
    common = dict(lat=body.lat, lon=body.lon, km=body.km, points=engine.visible_points(), relay=strava_relay, ground=ground, terrain=body.terrain)
    if body.discover:
        if body.since:
            common["points"] = engine.recent_points(body.since)
        return _started(route_finder.submit(body.name.strip() or "Découverte", find=gpsart.find_loops, climb=body.climb, via=body.via, **common))
    try:
        closed, retraced, rotation = body.closed or bool(body.shape), 0.0, gpsart.ROTATION
        if body.shape:
            shape = gpsart.SHAPES[body.shape]
        elif body.text is not None:
            shape, retraced = lettering.outline(body.text, closed)
            rotation = gpsart.TEXT_ROTATION  # un mot penché se lit mal
        else:
            shape = gpsart.from_drawing(body.drawing or [], closed)
    except (KeyError, ValueError) as e:
        raise HTTPException(400, str(e))
    job = route_finder.submit(body.name.strip() or "GPS art", shape=shape, closed=closed, retraced=retraced, rotation=rotation,
                              prefer=body.prefer, **common)
    return _started(job)


def _started(job):
    if job is None:
        raise HTTPException(409, "Une recherche est déjà en cours")
    return job.to_dict()


def _route_job(job_id):
    job = route_finder.get(job_id) if routes_enabled() else None
    if job is None:
        raise HTTPException(404, "Recherche inconnue")
    return job


@app.get("/map/routes/{job_id}")
def route_search(job_id: str):
    return Response(json.dumps(_route_job(job_id).to_dict()), media_type="application/json", headers={"Cache-Control": "no-store"})


@app.delete("/map/routes/{job_id}")
def cancel_route_search(job_id: str):
    _route_job(job_id).cancel()
    return {"cancelled": True}


@app.get("/map/routes/{job_id}/{number}.gpx")
def route_gpx(job_id: str, number: int):
    job, route = _found_route(job_id, number)
    return _gpx_file(job.name, route, f"-{number}")


def _found_route(job_id, number):
    job = _route_job(job_id)
    routes = (job.result or {}).get("routes", [])
    if not 1 <= number <= len(routes):
        raise HTTPException(404, "Parcours inconnu")
    return job, routes[number - 1]


def _course_name(name, route):
    return f"{name} {route['km']:.1f} km"


def _gpx_file(name, route, suffix=""):
    slug = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", name.replace("œ", "oe").replace("Œ", "Oe")).encode("ascii", "ignore").decode().lower()).strip("-") or "gps-art"
    return Response(gpsart.gpx(route, _course_name(name, route)), media_type="application/gpx+xml",
                    headers={"Content-Disposition": f'attachment; filename="{slug}{suffix}.gpx"', "Cache-Control": "no-store"})


# --- parcours enregistrés, partagés, envoyés à la montre ---

def _may_keep():
    """Enregistrer et envoyer à Garmin agissent pour le compte du propriétaire : jamais sur une
    carte ouverte à tous."""
    if not map_token():
        raise HTTPException(404, "Réservé à une carte protégée par un jeton")


def _saved(route_id):
    _may_keep()
    route = saved_routes.get(route_id)
    if route is None:
        raise HTTPException(404, "Parcours inconnu")
    return route


_followed_cache = {}


def _run_on(route):
    """Jour où le parcours a été couru après son enregistrement (ISO), None sinon."""
    if route.get("run_on"):
        return route["run_on"]
    points = engine.visible_points()
    if _followed_cache.get(route["id"]) is points:
        return None
    made = datetime.fromtimestamp(route["created"])
    days = explore.followed(points, route["path"], made.year * 1000 + made.timetuple().tm_yday, [z["hidden"] for z in engine.zones])
    day = next((d for d, share in sorted(days.items()) if share >= 0.85), None)
    _followed_cache[route["id"]] = points
    if day is None:
        return None
    run_on = (datetime(day // 1000, 1, 1) + timedelta(days=day % 1000 - 1)).date().isoformat()
    saved_routes.update(route["id"], run_on=run_on)
    return run_on


def _shown(route, request, full=True):
    out = {k: v for k, v in route.items() if k not in ("source", "ele", "share") and (full or k not in ("path", "profile", "parts", "outline"))}
    return {**out, "run_on": _run_on(route), "share": f"{public_base(request, '')}/r/{route['share']}" if route.get("share") else None}


def _no_store(data):
    return Response(json.dumps(data, ensure_ascii=False), media_type="application/json", headers={"Cache-Control": "no-store"})


class SaveBody(BaseModel):
    job: str
    number: int
    name: str = Field(default="", max_length=60)


@app.get("/map/saved")
def list_saved(request: Request):
    _may_keep()
    return _no_store([_shown(r, request, full=False) for r in saved_routes.list()])


@app.post("/map/saved")
def save_route(body: SaveBody, request: Request):
    _may_keep()
    job, route = _found_route(body.job, body.number)
    try:
        saved = saved_routes.add(body.name.strip() or job.name, job.result["kind"], job.result.get("closed", True), route, f"{job.id}/{body.number}")
    except Full:
        raise HTTPException(400, "Trop de parcours enregistrés : supprimes-en d'abord.")
    return _shown(saved, request)


@app.get("/map/saved/{route_id}.gpx")
def saved_gpx(route_id: str):
    route = _saved(route_id)
    return _gpx_file(route["name"], route)


@app.get("/map/saved/{route_id}")
def saved_route(route_id: str, request: Request):
    return _no_store(_shown(_saved(route_id), request))


@app.delete("/map/saved/{route_id}")
def delete_saved(route_id: str):
    _saved(route_id)
    return {"removed": saved_routes.remove(route_id)}


@app.post("/map/saved/{route_id}/share")
def share_route(route_id: str, request: Request):
    route = _saved(route_id)
    return _shown(route if route.get("share") else saved_routes.update(route_id, share=secrets.token_urlsafe(12)), request, full=False)


@app.delete("/map/saved/{route_id}/share")
def unshare_route(route_id: str, request: Request):
    _saved(route_id)
    return _shown(saved_routes.update(route_id, share=None), request, full=False)


@app.get("/map/saved/{route_id}/qr.svg")
def share_code(route_id: str, request: Request):
    link = _shown(_saved(route_id), request, full=False)["share"]
    if not link:
        raise HTTPException(404, "Parcours non partagé")
    out = io.BytesIO()
    segno.make(link, error="m").save(out, kind="svg", scale=6, border=3, light="#ffffff")
    return Response(out.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


_garmin_sending = threading.Lock()


@app.post("/map/saved/{route_id}/garmin")
def send_to_garmin(route_id: str, request: Request):
    """Enregistre le parcours dans Garmin Connect et le pousse vers la montre."""
    route = _saved(route_id)
    if not account.is_configured():
        raise HTTPException(409, "Compte Garmin non connecté : connecte-le depuis l'admin.")
    with _garmin_sending:  # deux appuis de suite n'en font pas deux exemplaires
        route = saved_routes.get(route_id) or route
        if route.get("garmin"):
            return {"garmin": route["garmin"], "already": True}
        name = _course_name(route["name"], route)
        try:
            sent = garmin_course.send(account.client(), gpsart.gpx(route, name), name, "trail_running" if route.get("trail", 0) > 0.5 else "running")
        except Exception as e:
            log.warning("Envoi du parcours à Garmin : %s", e)
            if garmin_account._is_auth_error(e):
                account.record_error(e)
                raise HTTPException(409, "Session Garmin expirée : reconnecte le compte depuis l'admin.")
            raise HTTPException(502, "Garmin a refusé le parcours ou ne répond pas. Réessaie, ou télécharge le GPX.")
        saved_routes.update(route_id, garmin=sent)
        return {"garmin": sent, "already": False}


@app.get("/r/{share_id}", include_in_schema=False)
def shared_page(share_id: str):
    _shared(share_id)
    return FileResponse(STATIC_DIR / "share.html", headers={"Cache-Control": "no-cache", "Referrer-Policy": "strict-origin-when-cross-origin", "X-Robots-Tag": "noindex"})


def _shared(share_id):
    route = saved_routes.shared(share_id)
    if route is None:
        raise HTTPException(404, "Ce parcours n'est pas ou plus partagé.")
    return route


@app.get("/r/{share_id}/route.json")
def shared_route(share_id: str):
    route = _shared(share_id)
    return _no_store({k: route[k] for k in ("name", "km", "climb", "trail", "path", "profile", "closed") if k in route})


@app.get("/r/{share_id}/route.gpx")
def shared_gpx(share_id: str):
    route = _shared(share_id)
    return _gpx_file(route["name"], route)


# --- exploration ---

class CoverageBody(BaseModel):
    lat: float = Field(ge=-75, le=75)
    lon: float = Field(ge=-180, le=180)


@app.post("/map/coverage")
def start_coverage(body: CoverageBody):
    """Part des rues de la commune d'un point déjà prises (suivi et résultat : /map/routes/<id>)."""
    if not routes_enabled():
        raise HTTPException(404, "Exploration désactivée")
    return _started(route_finder.submit("coverage", find=explore.find_coverage, lat=body.lat, lon=body.lon, points=engine.visible_points()))


_squares = (None, None)


@app.get("/map/squares.json")
def map_squares():
    global _squares
    points = engine.visible_points()
    known, found = _squares
    if known is not points:
        found = explore.squares(points)
        _squares = (points, found)
    return _no_store(found)


@app.get("/map/track/{seg_id:int}.json")
def map_track(seg_id: int):
    lines = engine.track(seg_id)
    if lines is None:
        raise HTTPException(404, "Activité inconnue")
    return _no_store({"lines": lines})


_poster_slot = threading.Semaphore(1)


@app.get("/map/poster/{year:int}.png")
def map_poster(year: int, south: float = Query(ge=-85, le=85), west: float = Query(ge=-180, le=180), north: float = Query(ge=-85, le=85),
               east: float = Query(ge=-180, le=180), width: int = Query(default=2480, ge=300, le=3508), dark: bool = True,
               title: str = Query(default="", max_length=40), lang: Literal["fr", "en"] = "fr"):
    """Affiche d'une année au format A4 (2480 x 3508 = 300 points par pouce)."""
    if year not in engine.pts.years():
        raise HTTPException(404, "Aucune activité cette année-là")
    if north - south < 1e-4 or east - west < 1e-4:
        raise HTTPException(400, "Cadre vide")
    count, meters = engine.year_totals(year)
    km = f"{meters / 1000:,.0f}".replace(",", " " if lang == "fr" else ",")
    word = ("sorties" if count > 1 else "sortie") if lang == "fr" else ("activities" if count != 1 else "activity")
    lines = [f"{count} {word}", f"{km} km"]
    with _poster_slot:
        sheet = explore.poster(engine._layer_points(engine.visible_points(), year), engine.layer_params(year).lut, (south, west, north, east),
                               (width, round(width * 3508 / 2480)), title.strip() or str(year), lines, dark)
    out = io.BytesIO()
    sheet.save(out, "PNG", dpi=(300, 300))
    return Response(out.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store", "Content-Disposition": f'inline; filename="heatmap-{year}.png"'})


@app.get("/health")
def health():
    return {"status": "ok", "version": __version__, "points": engine.point_count}


# ---------- authentification de l'admin ----------

def _session_value() -> str:
    # dérivée du jeton : survit aux redémarrages, et changer ADMIN_TOKEN ferme les sessions
    return hmac.new(ADMIN_TOKEN.encode(), b"wmts-gpx-heatmap admin session", hashlib.sha256).hexdigest()


def _has_session(request: Request) -> bool:
    cookie = request.cookies.get(SESSION_COOKIE, "")
    return bool(ADMIN_TOKEN) and secrets.compare_digest(cookie.encode(), _session_value().encode())


def require_admin(request: Request, authorization: str = Header(None)):
    if not ADMIN_TOKEN:
        raise HTTPException(403, "Administration désactivée : définir ADMIN_TOKEN (voir README).")
    scheme, _, supplied = (authorization or "").partition(" ")
    if scheme.lower() == "bearer" and secrets.compare_digest(supplied.encode(), ADMIN_TOKEN.encode()):
        return
    if _has_session(request):
        if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "admin-ui":
            raise HTTPException(403, "En-tête X-Requested-With manquant")
        return
    raise HTTPException(401, "Authentification requise", headers={"WWW-Authenticate": "Bearer"})


public_admin = APIRouter(prefix="/admin")
admin = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


class LoginBody(BaseModel):
    token: str


@app.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(STATIC_DIR / "admin.html", headers={"Cache-Control": "no-cache"})


@app.get("/admin/", include_in_schema=False)
def admin_page_slash():
    return RedirectResponse("/admin")


@public_admin.get("/api/session")
def admin_session(request: Request):
    return {"admin_enabled": bool(ADMIN_TOKEN), "authenticated": _has_session(request)}


@public_admin.post("/api/login")
def admin_login(body: LoginBody, request: Request, response: Response):
    if not ADMIN_TOKEN:
        raise HTTPException(403, "Administration désactivée : définir ADMIN_TOKEN (voir README).")
    if not secrets.compare_digest(body.token.encode(), ADMIN_TOKEN.encode()):
        time.sleep(1)  # freine les essais en rafale
        raise HTTPException(401, "Jeton invalide")
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(SESSION_COOKIE, _session_value(), max_age=SESSION_MAX_AGE, httponly=True,
                        samesite="strict", secure=secure, path="/admin")
    return {"authenticated": True}


@public_admin.post("/api/logout")
def admin_logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/admin")
    return {"authenticated": False}


# ---------- API d'administration ----------

def _job_response(submitted):
    job, created = submitted
    return {"job": job.to_dict(), "created": created}


def _garmin_status():
    cfg = settings.effective()["garmin"]
    active = jobs.active("garmin")
    return {**account.status(), "enabled": cfg["enabled"], "next_sync_at": _next_garmin_sync,
            "sync_job": active[0].to_dict() if active else None}


@admin.get("/api/status")
def api_status():
    params = engine.params
    return {
        "service": {
            "version": __version__,
            "uptime_s": round(time.time() - STARTED_AT),
            "watch_dir": WATCH_DIR,
            "base_url": BASE_URL,
            "base_url_is_placeholder": BASE_URL_IS_PLACEHOLDER,
            "map_prefix": f"/t/{map_token()}" if map_token() else "",
            "layer": LAYER,
            "config_path": CONFIG_PATH,
            "zoom": [params.min_zoom, params.max_zoom],
        },
        "stats": engine.stats(),
        "garmin": _garmin_status(),
        "jobs": jobs.list(30),
    }


@admin.get("/api/jobs")
def api_jobs(limit: int = 50):
    return jobs.list(min(max(limit, 1), 100))


@admin.post("/api/jobs/{job_id}/cancel")
def api_cancel_job(job_id: int):
    if not jobs.cancel(job_id):
        raise HTTPException(404, "Tâche introuvable ou déjà terminée")
    return {"cancelled": True}


ACTIONS = {
    "rescan": submit_rescan,
    "reindex": submit_reindex,
    "rerender": submit_rerender,
    "garmin-sync": submit_garmin_sync,
}


@admin.post("/api/actions/{action}", status_code=202)
def api_action(action: str):
    if action not in ACTIONS:
        raise HTTPException(404, "Action inconnue")
    if action == "garmin-sync" and not account.is_configured():
        raise HTTPException(400, "Compte Garmin non connecté")
    return _job_response(ACTIONS[action]())


@admin.get("/api/files")
def api_files(q: str = "", status: str = "all", offset: int = 0, limit: int = 50):
    return engine.list_files(q, status, max(offset, 0), min(max(limit, 1), 500))


class RetryBody(BaseModel):
    paths: List[str] = []
    all_failed: bool = False


@admin.post("/api/files/retry", status_code=202)
def api_retry(body: RetryBody):
    watch = normalize_path(WATCH_DIR)
    paths = engine.failed_files() if body.all_failed else body.paths
    paths = [p for p in (normalize_path(p) for p in paths) if os.path.dirname(p) == watch]
    if not paths:
        raise HTTPException(400, "Aucun fichier à retenter")
    return _job_response(submit_retry(paths))


@admin.put("/api/files/upload")
async def api_upload(request: Request, name: str):
    """Dépose un GPX dans le dossier surveillé (corps de la requête = contenu du fichier) ;
    le watcher l'importe ensuite comme n'importe quel fichier déposé."""
    filename = os.path.basename(name.replace("\\", "/")).strip()
    if not is_gpx(filename) or filename.startswith(".") or len(filename) > 200 \
            or any(ord(c) < 32 for c in filename):
        raise HTTPException(400, "Nom de fichier invalide (fichier .gpx attendu)")
    if int(request.headers.get("content-length") or 0) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Fichier trop volumineux (50 Mo max)")
    data = await request.body()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Fichier trop volumineux (50 Mo max)")

    def write():
        target = Path(WATCH_DIR) / filename
        existed = target.exists()
        tmp = target.with_name(target.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        return existed

    replaced = await run_in_threadpool(write)
    log.info("Fichier envoyé depuis l'admin : %s%s", filename, " (remplacé)" if replaced else "")
    return {"name": filename, "replaced": replaced}


@admin.get("/api/settings")
def api_settings():
    eff = settings.effective()
    return {
        "effective": {"render": eff["render"], "color_gradient": eff["color_gradient"], "garmin": eff["garmin"]},
        "overrides": {k: v for k, v in settings.overrides().items() if k not in ("map_token", "privacy_zones", "strava_url")},
        "defaults": {"render": CONFIG["render"], "color_gradient": CONFIG["color_gradient"],
                     "garmin": CONFIG.get("garmin") or {}},
        "presets": gradients.PRESETS,
    }


class RenderBody(BaseModel):
    render: dict
    color_gradient: list


@admin.put("/api/settings/render", status_code=202)
def api_set_render(body: RenderBody):
    render = {**settings.effective()["render"], **body.render}
    try:
        engine.set_render_params(render, body.color_gradient)
    except ValueError as e:
        raise HTTPException(400, str(e))
    settings.set_render(render, body.color_gradient)
    log.info("Réglages de rendu modifiés depuis l'admin")
    return _job_response(submit_rerender("Recalcul des tuiles (nouveaux réglages de rendu)"))


@admin.delete("/api/settings/render", status_code=202)
def api_reset_render():
    settings.reset("render")
    eff = settings.effective()
    engine.set_render_params(eff["render"], eff["color_gradient"])
    log.info("Réglages de rendu remis aux valeurs de config.yaml")
    return _job_response(submit_rerender("Recalcul des tuiles (réglages de config.yaml)"))


@admin.put("/api/settings/garmin")
def api_set_garmin(values: dict = Body(...)):
    try:
        settings.set_garmin(values)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _garmin_wakeup.set()
    return settings.effective()["garmin"]


@admin.delete("/api/settings/garmin")
def api_reset_garmin():
    settings.reset("garmin")
    _garmin_wakeup.set()
    return settings.effective()["garmin"]


@admin.get("/api/preview/{z}/{x}/{y}.png")
def api_preview(z: int, x: int, y: int, s: str):
    """Tuile rendue avec des réglages candidats (aperçu en direct de l'onglet Rendu)."""
    try:
        candidate = json.loads(s)
        params = heatmap.RenderParams.from_config(candidate["render"], candidate["color_gradient"])
    except (ValueError, KeyError, TypeError) as e:
        raise HTTPException(400, str(e))
    content = engine.render_preview(z, x, y, params) or transparent_png()
    return Response(content=content, media_type="image/png", headers={"Cache-Control": "no-store"})


@admin.get("/api/layers")
def api_layers(request: Request):
    """Couches publiées, avec le dégradé de chacune et de quoi écrire leurs URL."""
    counts = engine.year_stats()
    by_sport = engine.sport_stats()
    out = []
    for ident, title, key, kind in layers():
        files = sum(counts.values()) if key is None else None if kind == "new" \
            else sum(by_sport.get(s, 0) for s in sports.GROUPS.get(key, (key,))) if kind == "sport" else counts.get(key, 0)
        out.append({"id": ident, "title": title, "key": key, "kind": kind, "files": files,
                    "gradient": engine.gradient_of(key) if key is not None else None})
    prefix = f"/t/{map_token()}" if map_token() else ""
    return {
        "base_url": public_base(request, prefix),
        "prefix": prefix,
        "layer": LAYER,
        "current_year": heatmap.current_year(),
        "presets": gradients.PRESETS,
        "color_gradient": settings.effective()["color_gradient"],
        "zoom": [engine.params.min_zoom, engine.params.max_zoom],
        "undated": counts.get(0, 0),
        "unread": by_sport.get(None, 0),
        "layers": out,
    }


@admin.put("/api/layers/gradients")
def api_set_year_gradients(request: Request, values: dict = Body(...)):
    """{année, sport ou "new": identifiant de dégradé, ou null pour reprendre celui de la
    couche globale}. Seules les couches dont le dégradé change sont recalculées."""
    try:
        settings.set_year_gradients(values)
    except ValueError as e:
        raise HTTPException(400, str(e))
    changed = engine.set_year_gradients(settings.effective()["year_gradients"])
    changed &= set(engine.layer_keys())
    log.info("Dégradés des couches modifiés depuis l'admin")
    job = submit_layers_rerender(changed)[0].to_dict() if changed else None
    return {**api_layers(request), "job": job}


# --- heatmap Strava ---

def _strava_status(request):
    prefix = f"/t/{map_token()}" if map_token() else ""
    base = public_base(request, prefix)
    return {"url": strava_relay.url, "from_env": bool(ENV_STRAVA_URL) and settings.strava_url is None,
            "tiles": {ident: f"{base}/tiles/{ident}/{{z}}/{{x}}/{{y}}.png"
                      for ident in (strava.LAYER, strava.UNSEEN_LAYER, strava.QUIET_LAYER)}}


@admin.get("/api/strava")
def api_strava(request: Request):
    return _strava_status(request)


class StravaBody(BaseModel):
    url: str


@admin.put("/api/strava")
def api_set_strava(body: StravaBody, request: Request):
    """Enregistre l'adresse (vide = désactivée) après l'avoir essayée sur une tuile de la région
    la plus fréquentée. Gardée même si l'essai échoue : le proxy est peut-être arrêté."""
    global strava_relay
    try:
        relay = strava.StravaRelay(body.url)
    except ValueError as e:
        raise HTTPException(400, str(e))
    settings.set_strava_url(relay.url)
    strava_relay = relay
    log.info("Heatmap Strava %s depuis l'admin", "réglée" if relay.enabled else "désactivée")
    error = None
    if relay.enabled:
        lat, lon = engine.home() or (48.86, 2.35)
        t = mercantile.tile(lon, lat, 10)
        try:
            if relay.tile(t.z, t.x, t.y) is None:
                error = "réponse 404"
        except strava.StravaError as e:
            error = str(e)
    return {**_strava_status(request), "error": error}


# --- confidentialité ---

@admin.get("/api/privacy")
def api_privacy(request: Request):
    token = map_token()
    prefix = f"/t/{token}" if token else ""
    return {
        "protected": bool(token),
        "from_env": bool(ENV_MAP_TOKEN),
        "map_url": f"{public_base(request, prefix)}/map",
        "zones": [{k: z[k] for k in ("name", "lat", "lon", "radius_m")} for z in settings.effective()["privacy_zones"]],
        "bounds": engine.data_bounds(),
    }


class ProtectBody(BaseModel):
    protected: bool


@admin.post("/api/privacy/token")
def api_set_token(body: ProtectBody, request: Request):
    """Protège la carte par un nouveau jeton (l'ancien cesse aussitôt de fonctionner), ou la
    rend publique."""
    if ENV_MAP_TOKEN:
        raise HTTPException(400, "Jeton défini par la variable MAP_TOKEN : le modifier dans le fichier compose")
    settings.set_map_token(privacy.new_token() if body.protected else "")
    log.info("Accès à la carte : %s", "nouveau jeton" if body.protected else "public")
    return api_privacy(request)


@admin.put("/api/privacy/zones")
def api_set_zones(request: Request, zones: list = Body(...)):
    try:
        zones = settings.set_zones(zones)
    except ValueError as e:
        raise HTTPException(400, str(e))
    job = submit_zones()[0].to_dict() if engine.set_zones(zones) else None
    log.info("Zones de confidentialité modifiées : %d zone(s)", len(zones))
    return {**api_privacy(request), "job": job}


@admin.get("/api/garmin")
def api_garmin():
    return _garmin_status()


class GarminLoginBody(BaseModel):
    email: str
    password: str
    remember: bool = False


def _garmin_call(fn, *args):
    try:
        return fn(*args)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        name = e.__class__.__name__
        log.warning("Connexion Garmin refusée : %s: %s", name, e)
        status = 429 if "TooManyRequests" in name else 400
        raise HTTPException(status, f"Garmin a refusé la connexion : {e}")


@admin.post("/api/garmin/login")
def api_garmin_login(body: GarminLoginBody):
    result = _garmin_call(account.start_login, body.email.strip(), body.password, body.remember)
    if result["state"] == "connected":
        _garmin_wakeup.set()  # première sync aussitôt si la sync automatique est activée
    return _garmin_status()


class MfaBody(BaseModel):
    code: str


@admin.post("/api/garmin/mfa")
def api_garmin_mfa(body: MfaBody):
    _garmin_call(account.submit_mfa, body.code)
    _garmin_wakeup.set()
    return _garmin_status()


@admin.post("/api/garmin/mfa/cancel")
def api_garmin_mfa_cancel():
    account.cancel_login()
    return _garmin_status()


@admin.post("/api/garmin/logout")
def api_garmin_logout():
    account.logout()
    _garmin_wakeup.set()
    return _garmin_status()


@admin.post("/api/garmin/forget-password")
def api_garmin_forget_password():
    account.forget_password()
    return _garmin_status()


@admin.get("/api/logs")
def api_logs(after: int = 0, level: str = "INFO"):
    return LOG_BUFFER.since(after, level.upper())


# --- compatibilité : anciens endpoints, désormais des tâches de fond ---

@admin.post("/rerender", status_code=202)
def admin_rerender():
    return _job_response(submit_rerender())


@admin.post("/bulk-import", status_code=202)
def admin_bulk_import():
    return _job_response(submit_rescan())


@admin.post("/reindex", status_code=202)
def admin_reindex():
    return _job_response(submit_reindex())


@admin.post("/garmin-sync", status_code=202)
def admin_garmin_sync():
    return api_action("garmin-sync")


@admin.get("/config-status")
def admin_config_status():
    """Configuration réellement utilisée par ce processus (config.yaml + réglages de l'admin)."""
    return {
        "config_path": CONFIG_PATH,
        **api_settings(),
        "garmin": _garmin_status(),
        "points_en_memoire": engine.point_count,
        "gpx_watch_dir": WATCH_DIR,
    }


class RevalidatedStaticFiles(StaticFiles):
    """Fichiers de l'admin toujours revalidés (ETag) : une mise à jour du conteneur est
    prise en compte sans vider le cache du navigateur."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.include_router(public_admin)
app.include_router(admin)
app.mount("/admin/static", RevalidatedStaticFiles(directory=STATIC_DIR), name="admin-static")
