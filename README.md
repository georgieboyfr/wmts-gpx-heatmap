# WMTS GPX Heatmap

A lightweight, self-hosted server that turns a collection of GPX tracks into a Strava-style heatmap, exposed as a standard **OGC WMTS 1.0.0** feed — compatible with QGIS, Leaflet, OpenLayers, MapLibre GL, and most GIS/outdoor apps.

Built to run on modest hardware (a home NAS such as Synology, a Raspberry Pi...): a single Docker container, no heavy database, no external GIS engine.

## Features

- **One heatmap per year**: besides the all-years heatmap, one layer per year of history and one for the current year (`heatmap-current`, which follows the calendar on its own). Each year gets its color gradient in one click among ready-made presets.
- **One heatmap per sport** (running, trail, cycling, hiking...) and a **new paths** layer: what you covered this year and never before.
- **Private when you want it**: an access token in the map address, and hidden zones around home or work.
- **Map page** (`/map`), ready for phones: no GIS client needed to look at your heatmap, and an animation of the year on demand.
- **Discovery loops**: pick a start and a distance, get loops through as many streets and paths you have never taken as possible.
- **Not taken for N years**: the paths you have not been back to for 1, 2, 3 or 5 years (`/tiles/forgotten-2/{z}/{x}/{y}.png`), on the map and for discovery loops.
- **Tap the map** to see how many times you went there, when first and when last, then the list of those activities and their tracks.
- **Climb, trails and points to go through**: choose how much you want to climb, mostly trails or paved, and up to 3 points the loop must go through. Each route shows its elevation profile.
- **Saved routes**: keep the ones you like, see which ones you have run, share one with a link or QR code, or send it to your Garmin watch.
- **Explore**: share of the streets of a town you have taken (France), squares visited, and a printable poster of a year.
- **Draw a route** (GPS art): a heart, a star or your own drawing, turned into real loops of the distance you want, ready to download as GPX.
- **Heatmap rendering** by accumulating tracks (each track is drawn as a line, not a point cloud), with a gaussian "glow" blur and a fully customizable color gradient.
- **Automatic folder watching**: drop a `.gpx` file, it's on the map within seconds. Deleting or replacing a file removes or updates its track too. An activity present twice (Garmin and Strava exports) counts once.
- **Optimized batch import**: files are always ingested in batches (at startup, and when many files land at once while running) — each affected tile is rendered once per batch, not once per file.
- **Automatic Garmin Connect sync** (optional): fetches and ingests your activities with no manual step, with an automatic fallback to the TCX export when Garmin's GPX export is incomplete.
- **Standard WMTS feed**: GetCapabilities + GetTile, both KVP and RESTful encodings, open CORS for web apps.
- **Everything is configurable without touching the code**: colors, line width, saturation threshold, contrast, zoom range, folders, Garmin sync frequency.

## Preview

<p align="center">
  <img src="docs/heatmap.jpg" alt="Heatmap rendered over an OpenStreetMap basemap" width="460">
</p>

<table align="center">
  <tr>
    <td align="center"><a href="docs/admin-dashboard.jpg"><img src="docs/admin-dashboard.jpg" alt="Admin dashboard with a tile recompute in progress" width="340"></a><br><sub>Admin — dashboard and background tasks</sub></td>
    <td align="center"><a href="docs/admin-render.jpg"><img src="docs/admin-render.jpg" alt="Admin render settings with the live preview map" width="340"></a><br><sub>Admin — render settings with live preview</sub></td>
  </tr>
</table>

<p align="center"><sub>Demo data: synthetic tracks. Click a screenshot to enlarge it.</sub></p>


## Architecture at a glance

A single Python container (FastAPI + numpy/scipy/Pillow):
- GPX tracks are stored as continuous polylines (SQLite for persistence, compact numpy arrays in memory for computation: 12 bytes per point), simplified on import (points within 1 m of the line are dropped, typically 4-10x fewer points for a GPS watch);
- tiles are pre-rendered as palette PNGs (1 byte per pixel, pixel-identical to full-color output) and served as static files (no on-the-fly rendering per request); large recomputes are spread over several processes;
- only the tiles actually affected by a new track are (re)computed — never the whole pyramid;
- tiles are written atomically, so a client never receives a half-written tile, and are served with an `ETag` (cheap `304` revalidation).

## Requirements

- Docker + Docker Compose (v2, `docker compose` command) on the host machine (NAS, server, Raspberry Pi...).
- Outbound network access if you use Garmin Connect sync.

## Installation

A ready-to-use image is published for Intel/AMD and ARM machines: **`ghcr.io/georgieboyfr/wmts-gpx-heatmap`**. All you need is a compose file — no source code, no `git`, no build. This also works as-is as a *project* in Synology Container Manager or Portainer.

```yaml
services:
  wmts-gpx-heatmap:
    image: ghcr.io/georgieboyfr/wmts-gpx-heatmap:1.7.2
    container_name: wmts-gpx-heatmap
    restart: unless-stopped
    user: "1000:1000"                    # owner of the data folders (`id` on the host; often 1026:100 on Synology)
    ports:
      - "8088:8088"
    volumes:
      - /volume1/docker/wmts-gpx-heatmap/gpx:/data/gpx
      - /volume1/docker/wmts-gpx-heatmap/tiles:/data/tiles
      - /volume1/docker/wmts-gpx-heatmap/db:/data/db
      - /volume1/docker/wmts-gpx-heatmap/garmin_tokens:/data/garmin_tokens
    environment:
      - BASE_URL=https://heatmap.example.com   # public URL, used in GetCapabilities
      - ADMIN_TOKEN=a-long-random-string        # password of the /admin interface
      - GARMIN_TOKEN_STORE=/data/garmin_tokens
```

1. Create the four data folders, writable by the `user:` above.
2. Start the stack (`docker compose up -d`, or *Build* in Container Manager).
3. Open `http://<host>:8088/admin` and sign in with `ADMIN_TOKEN`.

The repository's [`docker-compose.yml`](docker-compose.yml) is the same file, reading its values from a `.env` (copy [`.env.example`](.env.example)). `config.yaml` is optional: the defaults shipped in the image are used, render and Garmin settings are changed from the admin, and a custom file can still be mounted on `/config/config.yaml`.

**Updating:** change the version in `image:` (see the [changelog](CHANGELOG.md)) and recreate the container (`docker compose pull && docker compose up -d`). The `latest`, `1` and `1.0` tags are also published.

**Building from source** instead: clone the repository, replace `image:` with `build: .` and run `docker compose up -d --build`.

## Administration (`/admin`)

Open **`http://<nas>:8088/admin`** and sign in with the `ADMIN_TOKEN` from `.env` (the admin is disabled when it is not set). The interface is available in English and French (it follows the browser language; the FR / EN switch in the top bar keeps your choice). Everything is done from there, no manual `POST` needed:

- **Dashboard** — files, points, tiles, Garmin status; one-click *Rescan folder*, *Recompute tiles*, *Sync Garmin*, *Reindex everything*. Every long operation runs as a background **task** with live progress per phase (files read, tiles computed, ETA), a **Cancel** button and a history.
- **Garmin** — connect your account (email + password, then the **MFA code** if Garmin asks for one), see its status, last/next sync, sync now, disconnect. When connecting you choose whether the password is **remembered** (stored on the server, so the session can be renewed on its own) or **not** (recommended: only the session token is kept; reconnect from the admin if it ever expires). Auto-sync on/off, interval, history depth and batch size are editable live.
- **Data** — drag & drop `.gpx` files to upload them; searchable list of imported files with their status, errors on unreadable files, and *Retry*.
- **Render** — line width, blur, saturation, contrast, zoom range and color gradient (start from a preset in one click, then fine-tune it), with a **live preview map** computed on the fly from the form; *Apply* saves and recomputes every tile.
- **Layers** — every published layer (all years, current year, one per year, one per sport, new paths) with its number of activities, a map of its tiles, and its **URL syntax** ready to copy (tile URL, GetCapabilities, GetTile, Leaflet snippet). Click a gradient swatch to color a layer: only that layer is recomputed.
- **Privacy** — protect the map with a token, and hide zones (see *Privacy* below).
- **Logs** — the application log, live, filterable by level.

Settings changed in the admin are stored as overrides in `settings.json` next to the database (`/data/db`), on top of `config.yaml`; *Back to config.yaml* removes them. The map basemap of the Render tab is loaded from OpenStreetMap (internet access needed for it only).

## Available URLs

| URL | Method | Description |
|---|---|---|
| `/wmts?SERVICE=WMTS&REQUEST=GetCapabilities` | GET | WMTS capabilities (feed this to QGIS, OpenLayers, etc.) |
| `/wmts?SERVICE=WMTS&REQUEST=GetTile&LAYER=heatmap&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}` | GET | PNG tile, KVP encoding |
| `/wmts/1.0.0/heatmap/default/GoogleMapsCompatible/{z}/{y}/{x}.png` | GET | PNG tile, RESTful encoding (works as a plain tile source in Leaflet/MapLibre) |
| `/wmts/1.0.0/heatmap-current/default/GoogleMapsCompatible/{z}/{y}/{x}.png` | GET | Same, current year only (see *Layers* below) |
| `/wmts/1.0.0/heatmap-2024/default/GoogleMapsCompatible/{z}/{y}/{x}.png` | GET | Same, a given year only |
| `/tiles/heatmap/{z}/{x}/{y}.png` | GET | Same tiles in the usual XYZ order: the address for most mobile and web apps. Works with every layer name |
| `/tiles/heatmap/{z}/{x}/{y}@2x.png` | GET | 512 px version, sharper on phones; computed on first request, then kept |
| `/tiles/heatmap.json` | GET | TileJSON (address, zooms, bounds) |
| `/map` | GET | Map page with layer selection; the address keeps the view, ready to share. *Animate the year* plays a year day by day, for the selected sport if any |
| `/map/timeline/2024.json` | GET | Tracks of a year, simplified (5 m) and ordered by day: the data of the animation. Hidden zones apply |
| `/health` | GET | Confirms the service is up, returns the number of points currently in memory |
| `/admin` | GET | Administration interface (see above) |

For scripts, the admin API accepts the token as a bearer token. The historical endpoints still exist and now start a background task (`202`, with the task in the response): `POST /admin/rerender`, `/admin/bulk-import` (rescan), `/admin/reindex`, `/admin/garmin-sync`, and `GET /admin/config-status`. The admin's own API lives under `/admin/api/` (e.g. `POST /admin/api/actions/{rescan|rerender|reindex|garmin-sync}`, `GET /admin/api/status`).
```bash
curl -X POST -H "Authorization: Bearer $ADMIN_TOKEN" http://<nas>:8088/admin/api/actions/rescan
```

Replace `<nas>` / the hostname and port with your own deployment in every example below.

### Layers

These layers are published, all listed in `GetCapabilities` (`heatmap` is `server.layer_name`):

| Layer | Content |
|---|---|
| `heatmap` | every activity, all years |
| `heatmap-current` | the current year; moves on to the next year by itself on January 1st, so a map using it never needs updating |
| `heatmap-2025`, `heatmap-2024`… | one layer per year of history (only years with at least one activity) |
| `heatmap-run`, `heatmap-trail`, `heatmap-ride`, `heatmap-hike`, `heatmap-snow`, `heatmap-water` | one layer per sport present, from the `<type>` of the GPX (Garmin and Strava both write it). An activity without a known type only shows in the other layers |
| `heatmap-foot` | running, trail running, walking and hiking together: their passes add up |
| `heatmap-new` | paths covered this year that no earlier (or undated) activity passes within ~20-40 m of; meant to be laid over another layer |

```
http://<nas>:8088/wmts/1.0.0/heatmap-current/default/GoogleMapsCompatible/{z}/{y}/{x}.png
http://<nas>:8088/wmts/1.0.0/heatmap-2024/default/GoogleMapsCompatible/{z}/{y}/{x}.png
http://<nas>:8088/wmts?SERVICE=WMTS&REQUEST=GetTile&LAYER=heatmap-2024&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}
```

The admin's **Layers** tab shows these URLs for each layer, ready to copy.

- An activity's year is the date of its first GPS point (or the file's date when points have no time). GPX files without any date only appear in `heatmap`.
- A new activity only recomputes its own year, its sport, the new paths around it and the all-years layer: year layers cost about as much disk and CPU again as the all-years one, and so do sport layers.
- **Colors per layer**: in the **Layers** tab, click one of the presets (Ice, Fire, Orange, Green, Violet, Viridis, White for a dark basemap, Graphite for a light one) or *Same as "All years"*. Line width, blur and saturation are shared by every layer. Choices can also be set in `config.yaml` (`year_gradients`, see below).
- When upgrading from 1.1.0 or earlier, the date and sport of activities already imported are read once at startup (*Reading activity dates and sports* task); no reindex needed.

### Privacy

By default, anyone who knows the address can read the map. If the service is reachable from the internet, use the admin's **Privacy** tab:

- **Protect the map** adds a random token to every address: `https://heatmap.example.com/t/<token>/tiles/heatmap/{z}/{x}/{y}.png`, `/t/<token>/map`, `/t/<token>/wmts?...`. It works in any app that takes a tile address, since nothing else has to be sent. Addresses without the token then answer `403`; copy the new ones from the *Layers* tab. Changing the token revokes the old addresses at once. `MAP_TOKEN` in the environment sets a fixed one instead.
- **Hidden zones** remove the tracks around chosen places from every layer *before* tiles are computed. The hole is shifted at random and larger than the zone, so that it does not point at its center. GPX files and the database keep the full tracks: removing the zone brings them back. Tiles of a new zone are erased immediately, then recomputed; a client may keep its own copy for up to 5 minutes (`tile_cache_seconds`).

The token appears in the address, hence in the access logs of the container and of a reverse proxy: treat such an address like a password.

### Strava global heatmap (optional)

In the admin's **Layers** tab, *Strava heatmap* takes a tile address: either a full one with `{z}`, `{x}` and `{y}`, or just the address of a [strava-heatmap-proxy](https://github.com/patrickziegler/strava-heatmap-proxy) running with your Strava cookies (e.g. `http://192.168.1.50:9192`). The `STRAVA_URL` environment variable sets a default. `/map` then offers two overlays, under your own tracks:

- **All of Strava** (`/tiles/strava/{z}/{x}/{y}.png`, zoom 3 to 15).
- **Never been there** (`/tiles/strava-unseen/{z}/{x}/{y}.png`): paths regularly taken on Strava, away from your tracks (within 14 m, or within 35 m when they run alongside). Computed on request, so it follows your imports. Popularity is read from the brightness of the colors: use a palette going from dark to bright (`hot`, `red`...).

- **Never been there + quiet streets** (`/tiles/strava-unseen-all/{z}/{x}/{y}.png`): the same, including little-used streets. Isolated passages stay out.

In the address, the activity `run` covers everything on foot (run, trail run, walk, hike); `sport_Run` is running only. A strava-heatmap-proxy must run with its default `--target`, not the personal heatmap one. Tiles go through this server: the proxy can stay on the local network, needs no `--allow-origins`, and its address is not shown to visitors. If it uses your own Strava session, protect the map with a token when it is reachable from the internet.

### Create a route: discovery loops and GPS art

On `/map`, **Create a route** has two modes. *Discovery* returns loops through as many streets and paths you have never taken as possible (more than about 30 m away from your tracks). *Drawing* looks for real routes shaped like a drawing: tap the map to place the start, pick one of the 21 shapes, type up to 4 characters (letters, digits, ♥) or draw your own, set the distance (2 to 25 km), and compare up to five proposals before downloading a GPX.

- **Who can use it**: a search keeps the server busy for a while and downloads street data, so it is only offered when the map is protected by a token (*Privacy* tab). `ROUTES_PUBLIC=1` opens it on a public map. One search runs at a time.
- **Streets and paths** come from OpenStreetMap (© contributors, ODbL) through the vector tiles of [OpenFreeMap](https://openfreemap.org) (© [OpenMapTiles](https://www.openmaptiles.org/)). Only the area of the search is downloaded, usually within seconds, then kept for six months. To use an [Overpass](https://wiki.openstreetmap.org/wiki/Overpass_API) server of your own instead, set `OVERPASS_URL` (one or more addresses, separated by spaces); public ones are often overloaded.
- **Loop or one way**: text and freehand drawings can end away from the start. As a loop, a word is underlined on the way back. Allow about 3 km per character for the text to read well.
- **Preference**: streets popular on Strava (if its heatmap is set up), or those you have never taken.
- **Climb** (discovery): the total climb you want, estimated from [Terrain Tiles](https://registry.opendata.aws/terrain-tiles/) (about 30 m resolution; only the area searched is downloaded, then kept). Expect differences with your watch, especially on steep paths.
- **Ground**: trails are unpaved ways according to OpenStreetMap. It is a preference, not a guarantee.
- **Saved routes** are stored in the `routes` folder next to the database. A route is marked as run when an activity follows at least 85% of it. Saving, sharing and sending to Garmin need the map to be protected by a token.
- **Sharing** creates a separate address (`/r/...`) that shows that route only, start included, without giving access to the map. It can be revoked at any time.
- **Garmin**: with the account connected in the admin, a route is saved as a private course in Garmin Connect, then pushed to the last watch used. This relies on unofficial Garmin Connect endpoints. **Anyone with the map address (token included) can send a course to your account.**
- **Limits**: drawings work best in towns, where streets are dense. Some passages may be closed: check the route before you go.

### Explore

- **Streets**: for the town at the center of the map, the share of streets and trails already taken, year by year, and those left. Sidewalks, cycle tracks, service ways and cemetery paths are not counted; running on the sidewalk counts for its street. A section counts when a track runs along three quarters of it, within about 20 m: crossing it is not enough. Town limits come from the French [API Géo](https://geo.api.gouv.fr), so this works in France only.
- **Squares**: zoom 14 map squares (about 1.7 km) you went through, the largest full square and the largest cluster.
- **Poster**: a year of tracks in A4 at 300 dpi (PNG), as wide as the map on screen. Hidden zones stay hidden.

### Connecting from your client

**QGIS / desktop GIS software**: *Layer > Add Layer > WMS/WMTS Layer* → paste the `GetCapabilities` URL → connect → check the `heatmap` layer.

**Leaflet**
```js
L.tileLayer('http://<nas>:8088/tiles/heatmap/{z}/{x}/{y}{r}.png', {
  minZoom: 8, maxZoom: 16, opacity: 0.85
}).addTo(map);
```

**MapLibre GL JS**
```js
map.addSource('heatmap', {
  type: 'raster',
  tiles: ['http://<nas>:8088/tiles/heatmap/{z}/{x}/{y}@2x.png'],   // 512 px images covering 256 px tiles
  tileSize: 256
});
map.addLayer({ id: 'heatmap-layer', type: 'raster', source: 'heatmap', paint: { 'raster-opacity': 0.85 } });
```

**OpenLayers** (parses the actual `GetCapabilities`)
```js
import WMTSCapabilities from 'ol/format/WMTSCapabilities';
import { optionsFromCapabilities } from 'ol/source/WMTS';

const resp = await fetch('http://<nas>:8088/wmts?SERVICE=WMTS&REQUEST=GetCapabilities');
const caps = new WMTSCapabilities().read(await resp.text());
const options = optionsFromCapabilities(caps, { layer: 'heatmap', matrixSet: 'GoogleMapsCompatible' });
```

**Mobile apps** (Locus Map, OruxMaps, Gaia GPS, IGN Rando...): add a custom tile source (XYZ) with `http://<nas>:8088/tiles/heatmap/{z}/{x}/{y}.png`, or the `@2x` address if the app supports 512 px tiles.

## Configuration (`config.yaml`)

Only read **at container startup** — after any change, `docker compose restart`. The `render`, `color_gradient` and `garmin` sections are the **defaults**: they can be changed live from the admin, which then takes precedence for the values it changed (*Back to config.yaml* in the admin restores them).

```yaml
paths:
  gpx_watch: /data/gpx      # folder watched for new .gpx files
  tiles: /data/tiles        # generated PNG tile cache
  db: /data/db/points.sqlite3

render:
  min_zoom: 8
  max_zoom: 16
  line_width_px: 3            # line thickness before blur
  blur_sigma_px: 4            # gaussian blur strength (the "glow" effect)
  color_saturation: 6.0       # number of overlapping passes needed to reach full-intensity color
  contrast_boost: 9.0         # boosts the visibility of low densities (e.g. a single pass) without
                               # touching the saturation threshold; try 20-40+ to make a single track stand out more

ingest:
  simplify_tolerance_m: 1.0   # track simplification on import: points closer than this to the simplified
                               # line are dropped (rendering unchanged); 0 = keep every point.
                               # Run "Reindex everything" afterwards to apply it to tracks already imported
  skip_duplicates: true       # count an activity present twice only once: same start (30 s, 300 m) and same
                               # length (5 %). Duplicates are listed in the admin's Data tab

performance:
  render_workers: 0           # processes used for large recomputes (reindex, new render settings, first import):
                               # 0 = auto (available cores, at most 4, and no more than free memory allows).
                               # Each process takes ~80 MB while computing: set 1 on a machine short on RAM

color_gradient:                # [position 0-1, [R, G, B, Alpha]] - fully free gradient, as many stops as you want
  - [0.00, [10, 15, 40, 0]]
  - [0.15, [15, 40, 95, 130]]
  - [0.40, [25, 110, 210, 190]]
  - [0.65, [80, 190, 255, 225]]
  - [0.85, [190, 235, 255, 245]]
  - [1.00, [255, 255, 255, 255]]

year_gradients:               # gradient of each layer (year, sport or `new`), among the presets: ice, fire, orange, green,
  2024: fire                   # violet, viridis, white, graphite. A layer not listed uses color_gradient.
  2025: green                  # Usually chosen from the admin's Layers tab instead.

server:
  base_url: "http://your-nas:8088"   # public URL used inside GetCapabilities
  layer_name: "heatmap"
  layer_title: "Heatmap GPX"
  tile_cache_seconds: 300            # how long clients keep a tile before asking again (0 = always revalidate)

garmin:
  enabled: false                    # true to enable Garmin Connect sync
  sync_interval_minutes: 60         # how often to check for new activities
  lookback_days_first_sync: 1825    # max history depth on the very first sync
  ingest_batch_size: 0              # 0 = a single batch ingest once the whole download finishes
                                     # >0 = ingest progressively, in batches of this size
  # account: connected from the admin (Garmin tab), not here
```

### Tuning the visual rendering

- **A single pass too faint?** Raise `contrast_boost` (e.g. 20-40) rather than lowering `color_saturation` — this keeps the distinction between lightly and heavily traveled areas.
- **Everything saturates to red/white too fast?** Raise `color_saturation`.
- **Gradient**: fully customizable (colors, transparency, number of stops). Example included: a "Strava-style" blue gradient, best viewed over a dark basemap.
- Easiest: tune it in the admin's **Render** tab with the live preview, then *Apply* (tiles are recomputed automatically). After editing `config.yaml` instead, restart and run *Recompute tiles*.

## Bulk import (hundreds of GPX files)

- **At startup**: the database is aligned with `gpx/` in a single batch — new or modified files are imported, tracks of files deleted while the service was stopped are removed. This runs in the background: the server answers right away and tiles appear as soon as the batch is done.
- **While running**: the watcher waits until a file has stopped changing (slow network copies are handled), then ingests every file ready at that moment as one batch. Dropping hundreds of files at once is therefore processed in a few batches, not one by one.
- **From the admin**: drop files in the *Data* tab, or click *Rescan folder* if file events were missed (some network shares don't report them). Progress is shown live on the dashboard.

**Time estimate** (measured, extrapolated for an entry/mid-range NAS CPU such as a Celeron): roughly 480-500 ms per file in batch mode for a ~1h track at 1 point/second, default zoom range — so **~20-30 minutes for 600 files**. Longer if your tracks are longer or the zoom range wider; shorter if you reduce `max_zoom`.

## Automatic sync from Garmin Connect

Uses the unofficial [`garminconnect`](https://github.com/cyberjunky/python-garminconnect) library, which replicates the mobile app's authentication flow — **this is not a Garmin-sanctioned public API**. It can break if Garmin changes their auth flow, and automating it is at your own risk with respect to their terms of service (personal use only, similar in spirit to other community tools like GarminDB).

**Setup** — all from the admin's **Garmin** tab:

1. Enter your Garmin Connect email and password, and choose whether the password is remembered (see *Administration* above). If Garmin asks for a verification code (MFA), a field appears to type it (it must be entered within 5 minutes).
2. Turn on **automatic sync** and adjust the interval if needed. The first sync starts right away; then new activities are checked every interval, downloaded, and ingested automatically.
3. *Sync now* triggers an immediate sync; its progress shows on the dashboard.

The session token is stored in the `garmin_tokens` volume (a remembered password too, in `credentials.json`, readable only by the service user). Alternatives still supported: `GARMIN_EMAIL` / `GARMIN_PASSWORD` in `.env` act as a remembered password, and `docker exec -it wmts-gpx-heatmap python -m app.garmin_login` performs the login from a terminal.

**Specific behaviors:**
- Automatic fallback to the **TCX** export when Garmin's GPX export is empty (a metadata-only "shell" with no GPS points, which can happen even for a legitimate outdoor activity — a known Garmin quirk).
- A corrupted GPX file or a GPS-less activity doesn't interrupt the rest of the batch; files already downloaded are ingested even if the sync stops on an error.
- An interrupted sync resumes where it stopped: the early stop on known activities only applies once the whole history has been walked through. A failed download is retried at the next sync (once a day after 10 attempts).
- Files are written atomically and ingested by the sync itself, in batches of `ingest_batch_size` (the watcher leaves them alone).
- If the session expires (rare) and cannot be renewed on its own, the Garmin tab shows **Reconnection needed**: reconnect from there.

## Troubleshooting

- **A `config.yaml` change seems to have no effect** → config is only read at startup, and a value changed in the admin takes precedence over it (the admin says "modified from the admin"; *Back to config.yaml* restores the file's values).
- **`No module named app.xxx` when running `docker exec`** → the running image predates the code currently on disk: `docker compose down && docker compose up -d --build`.
- **`no such service` with `docker compose`** → the command isn't run from the folder containing `docker-compose.yml` (`cd` into the project folder, check with `docker compose config --services`).
- **The admin says it is disabled / `403` on `/admin/*`** → `ADMIN_TOKEN` isn't set in `.env` (restart after setting it). `401` from a script → send `Authorization: Bearer <ADMIN_TOKEN>`.
- **`Permission denied` / `readonly database` in the logs** → the data folders aren't writable by `PUID:PGID` (see *Upgrading* below).
- **The container exits on startup with `Configuration invalide`** → a `render` / `color_gradient` value in `config.yaml` is out of range; the message says which one.

## Upgrading from an earlier version

- **From 1.1.0 or earlier**: existing addresses keep working. Run *Recompute tiles* once: an earlier version stopped in the middle of an import may have left tracks without tiles. The first Garmin sync walks through the whole history to fill possible gaps; **Garmin activities whose `.gpx` you deleted by hand are downloaded again** if they are within the history depth.
- **From 1.0.6 or earlier**: tracks imported before 1.0.7 are not simplified. Run *Reindex everything* once to simplify them too (memory and rendering time drop accordingly).
- Switch the compose file to the published image (see *Installation*): replace `build: .` with `image: ghcr.io/georgieboyfr/wmts-gpx-heatmap:<version>`. If you had a customized `config.yaml`, keep mounting it (`./config.yaml:/config/config.yaml:ro`); otherwise set `BASE_URL`.
- The container no longer runs as root. Either give the data folders to the default user (`sudo chown -R 1000:1000 /volume1/docker/wmts-gpx-heatmap`) or set `PUID`/`PGID` in `.env` to their current owner.
- Set `ADMIN_TOKEN` in `.env` (the admin is disabled without it).
- The existing database is migrated automatically and nothing is re-imported. Run *Reindex everything* once from the admin so that deleting or modifying files imported before the upgrade is also handled — and to clean up possible duplicate tracks left by older versions.
- An existing Garmin session (token from `garmin_login`) keeps working; `garmin.enabled` from `config.yaml` is still honored until changed in the admin.

## Known limitations

- Point-to-tile filtering uses numpy, narrowed per parent tile at `min_zoom` (fast up to a few million points; beyond that, a real spatial index would be worth adding).
- All points are kept in memory (12 bytes per point after simplification: ~20 MB for 5 years of activities from a GPS watch); peaks during import and startup stay within a few times that.
- Tiles are public unless the map is protected (see *Privacy*), and the admin is only protected by a shared token over plain HTTP (the session cookie is marked `Secure` automatically behind HTTPS) — put this behind a reverse proxy with TLS and restricted access if exposed to the internet.
- CORS is open to any origin (`*`), read-only — restrict `allow_origins` in `app/main.py` if the service leaves your local network.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Ideas for future work, with the measurements behind them, are collected in [docs/ROADMAP.md](docs/ROADMAP.md).

## License

MIT — see [LICENSE](LICENSE).
