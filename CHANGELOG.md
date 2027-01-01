# Changelog

## 1.7.2 — 2027-01-01

### Fixes
- **Explore › Streets**: a street counts as taken only when a track runs along it. Short blocks between two streets you know used to count without your ever going there, so the percentage of a town drops a little.
- Cemetery paths are no longer streets or trails to discover.

## 1.7.1 — 2027-01-01

### Fixes
- **Never been there + quiet streets** shows many more streets: faint ones are now looked for in the detailed Strava tiles, where they are clear, instead of the overview where they fade away.
- **Never been there**, with or without quiet streets: when zoomed in, a street that crosses one of your tracks is no longer cut 35 m on each side. Only streets running along a track count as known at that distance; short blocks between two streets you know no longer disappear.

## 1.7.0 — 2027-01-01

### Features
- **Climb**: discovery loops aim for the climb you choose, and every route shows its climb and elevation profile. Elevations are written in the GPX.
- **Trails or paved**: a preference for both discovery loops and drawings, with the share of trails of each route.
- **Points to go through**: up to 3 points a discovery loop must visit.
- **Saved routes**: keep a route, find it again, and see when you have run it.
- **Send to Garmin**: a route is saved in Garmin Connect and pushed to your watch, with the account already connected in the admin.
- **Share a route** with a link or a QR code, without giving access to your map.
- **Explore**: share of the streets of a town already taken, with its progress over the years and the streets left (France); squares visited; A4 poster of a year.
- **Tap the map**, then *See the activities*, to list those that went there and show their tracks.

### Fixes
- *Create a route* could stay on a full progress bar when an answer got lost on a phone (screen off, change of network): the page now asks again.

### Upgrading
- Nothing to change. Streets already downloaded are fetched again once, as they now include the kind of path.

## 1.6.1 — 2027-01-01

### Fixes
- **Create a route** no longer hangs while fetching streets and paths. They now come from OpenFreeMap tiles (OpenStreetMap data) instead of the public Overpass servers, which are overloaded and could keep a search waiting for many minutes. If the service does not answer, the page says so within about two minutes.
- A cancelled search no longer blocks the next one.

`OVERPASS_URL` still works for those who set it.

## 1.6.0 — 2027-01-01

### Features
- **Discovery loops**: *Create a route* on the map page now suggests loops of the distance you want, through as many streets and paths you have never taken as possible. New and known parts are told apart on the map, and each loop downloads as GPX. With the Strava heatmap set up, streets other runners choose are preferred.
- **Not taken for 1, 2, 3 or 5 years**: a new kind of layer on the map page, with the paths you have not been back to. Also served as `/tiles/forgotten-2/...`. Discovery loops can count them as new.
- **Tap the map** to see how many of your activities went there, the first and the last one, by sport and by year. Nothing shows inside a hidden zone.

## 1.5.3 — 2027-01-01

### Improvements
- **Never been there** no longer misses moderately popular streets, nor cuts them next to busier ones: streets are now recognized by their shape on the Strava heatmap, not only by their brightness. Colors are brighter.
- New choice **Never been there + quiet streets** on the map page, also served as `/tiles/strava-unseen-all/...`.

## 1.5.2 — 2027-01-01

### Fixes
- **Never been there** shows the same paths at every zoom. Zoomed out, your own tracks no longer hide nearby streets and lines are thicker; zoomed in, moderately popular streets no longer disappear.

## 1.5.1 — 2027-01-01

### Improvements
- **Never been there** displays much faster: working out which paths you already know takes about 25 times less computing per tile.
- The map page shows the progress of the Strava heatmap while it loads.
- A new button under the zoom controls centers the map on your current position.
- The display settings of the map page can be folded into a single button. They start folded on phones, then stay as you left them.

## 1.5.0 — 2026-12-28

### Features
- **Draw a route: text.** Up to 4 letters, digits or ♥ (`LOVE`, `2027`, `J♥M`), drawn in one continuous line.
- **One way or loop**, for text and freehand drawings. A one-way route shows its finish, and how far it is from the start.
- **15 more shapes**: rabbit, duck, whale, butterfly, dinosaur, flower, clover, mushroom, snowman, lightning, house, boat, rocket, crown and infinity.
- **Easier freehand drawing**: larger pad, adjustable smoothing, strokes that carry on after lifting the finger, a tap to add a point, undo.

## 1.4.0 — 2026-12-27

### Features
- **Draw a route** on the map page: pick a start, a shape (heart, star, cat, fish, tree, moon, or your own freehand drawing) and a distance from 2 to 25 km. The server returns up to five real loops that draw it, ready to download as GPX. It can prefer streets popular on Strava, or those you have never taken.
- Streets and paths come from OpenStreetMap, through a public Overpass server, and are kept on disk (`osm` folder, next to the database).

### Upgrading
- Nothing to change. The feature shows up when the map is protected by a token (or with `ROUTES_PUBLIC=1`).

## 1.3.0 — 2026-12-27

### Features
- **Strava global heatmap** (optional): an overlay on the map page, under your own tracks. Its tile address (a [strava-heatmap-proxy](https://github.com/patrickziegler/strava-heatmap-proxy) or equivalent) is set and tested in the admin's *Layers* tab.
- **Never been there**: the popular paths of that heatmap, minus everything within 35 m of your tracks. Both are also served as tiles, `/tiles/strava/...` and `/tiles/strava-unseen/...`.

## 1.2.1 — unreleased

### Features
- **On foot**: `heatmap-foot` brings running, trail running, walking and hiking together, their passes adding up. It has its own gradient, like every layer.
- **Animation of the year** on the map page, on demand: tracks appear day by day, with play/pause, speed and a slider. It follows the selected layer (a sport, or everything) and the year picked in the player.

### Fixes
- Map page: when tracks were spread too widely to fit at the minimum zoom, it opened on an empty map. It now opens on the busiest area.

### Upgrading
- The tiles of `heatmap-foot` are computed once at the first startup; activities are not read again.

## 1.2.0 — 2026-12-26

### Fixes
- **Garmin sync could leave permanent gaps**: it stopped after 20 known activities, even when an earlier sync had been interrupted before the end of the history, when a download had failed, or when the history depth had been increased. It now stops early only once the whole history has been walked through, and failed downloads are retried.
- **Tracks without tiles after a restart during an import**: tiles still to compute are now recorded together with the tracks and finished later. An interrupted full recompute is resumed at startup too.
- `GetCapabilities` announced the example address (`http://ton-nas:8088`) when `BASE_URL` was not set: the address of the request is used instead, and the admin says so.

### Privacy
- **Access token** for the map and its tiles, in the address (`/t/<token>/...`) so that any map app can use it. Set from the admin or with `MAP_TOKEN`; off by default, existing addresses keep working.
- **Hidden zones** (home, work...): tracks are removed from every layer before rendering, in a hole shifted and larger than the zone.

### Features
- **One heatmap per sport**: `heatmap-run`, `-trail`, `-ride`, `-hike`, `-snow`, `-water`.
- **New paths**: `heatmap-new`, what was covered this year and never before.
- **Map page** (`/map`): layers, new paths overlay, dark basemap, shareable view.
- **XYZ addresses** (`/tiles/<layer>/{z}/{x}/{y}.png`), **512 px tiles** (`@2x`, computed on demand) and TileJSON.
- **Duplicates**: an activity present twice (Garmin and Strava exports) counts once. If the kept file is removed, the other takes over. `ingest.skip_duplicates: false` disables it.

### Changes
- Tiles are cached 5 minutes by clients before being revalidated (`server.tile_cache_seconds`).
- `/admin/api/layers` returns `key` instead of `year`.

### Upgrading
- Activities already imported are read again once at the first startup (*Reading activity dates and sports* task), duplicates are dropped and the new layers computed. Sport layers take about as much disk space again as the all-years layer.
- Run *Recompute tiles* once, to restore tiles an earlier version may have lost.
- The next Garmin sync walks through the whole history: activities whose `.gpx` was deleted by hand are downloaded again.

## 1.1.0 — 2026-11-20

### Features
- **One heatmap per year**: besides `heatmap` (all years), every year with activities gets its own WMTS layer (`heatmap-2024`, `heatmap-2025`...), plus `heatmap-current`, a stable address for the current year that moves on by itself on January 1st. All of them are listed in `GetCapabilities`. A new activity only recomputes its own year and the all-years layer.
- **Gradient presets**: eight ready-made gradients (Ice, Fire, Orange, Green, Violet, Viridis, White, Graphite). Each year layer takes one in a click, or keeps the all-years gradient; `year_gradients` in `config.yaml` sets them too. Changing a year's gradient only recomputes that year.
- The year of an activity is read from its GPX timestamps; Garmin activities recovered through the TCX fallback now carry their start date. Files without any date only appear in the all-years layer.

### Admin
- New **Layers** tab: every published layer with its activity count, a map of its tiles, clickable gradient swatches per year, and the URL syntax ready to copy (tile URL, GetCapabilities, GetTile, Leaflet).
- **Render** tab: start the all-years gradient from a preset in one click.

### Upgrading
- Activities imported by an earlier version get their year at the first startup (*Reading activity dates* task, which then computes the year layers); no reindex needed. Year layers take about as much disk space again as the all-years layer.

## 1.0.8 — 2026-10-29

### Performance
- **Tiles saved as palette PNGs**: a tile only holds the 256 colors of the gradient, so it is now written with 1 byte per pixel instead of 4, pixel-identical (transparency included). PNG encoding is ~10 times faster and dense tiles ~2 times smaller (12 % less disk on the demo data, where many tiles are mostly transparent). Full recompute of the demo data: 31.9 s -> 19.6 s.
- **Large recomputes on several processes** (`performance.render_workers`, `0` = auto): each process renders a tile and all its descendants, reading the points from a shared memory-mapped file (no copy per process). Auto mode uses the available cores (at most 4) and no more processes than free memory allows (~80 MB each while computing); small updates (fewer than 256 tiles) stay in the main process. Demo data on a 2-vCPU machine: 19.6 s -> 16.6 s; more on a NAS with 4 real cores.

## 1.0.7 — 2026-10-29

### Performance
- Much lower memory peaks, which could exhaust the RAM of a small NAS on a large history (measured with 2 M points):
  - **Import**: GPX files read in a batch (first Garmin sync, reindex...) are kept as compact numpy arrays and inserted into the database as a stream, instead of Python lists of tuples: peak memory down from ~284 to ~49 bytes per imported point.
  - **Startup**: points are loaded in chunks into pre-allocated arrays instead of one Python tuple per point: peak down from 359 MB to 77 MB for 46 MB of points.
  - **Admin preview**: the point selection cache is now limited to 64 MB instead of a number of entries, which could reach several hundred MB on a large database.
- Points take half the memory: coordinates are kept as 32-bit integers in microdegrees (~11 cm precision) and track ids / point indices as 32-bit integers, i.e. 12 bytes per point instead of 24 (the database still stores full-precision coordinates).
- **Tracks are simplified on import** (Douglas-Peucker): points closer than `ingest.simplify_tolerance_m` (1 m by default) to the simplified line are dropped, with no visible change in the rendering. Typically 4 to 10 times fewer points for a GPS watch (only ~1.3x for very noisy raw GPS), so less memory and faster rendering. `0` keeps every point. **Run *Reindex everything* once** to simplify tracks imported by earlier versions.

## 1.0.6 — 2026-10-29

### Admin
- The admin interface is available in English and French: it follows the browser language, and a FR / EN switch in the top bar remembers the choice. Task labels, phases and results sent by the server are translated too; error messages coming from the server stay in French.

## 1.0.5 — 2026-10-29

### Fixes
- Single passes rendered dull and semi-transparent whatever the contrast setting: the blur spreads the line and lowered its peak intensity (to ~0.38 with a 2 px line and a blur of 2), so `color_saturation` passes never actually reached the top of the gradient. Intensities are now normalized so that one isolated pass counts as 1 after the blur. **Tiles look brighter: run a full tile recompute after upgrading** (or lower `color_saturation` / `contrast_boost` to keep the previous look). The contrast slider now goes up to 200.

### Admin
- Render preview: much faster when moving the map or changing a setting (point selections are cached per tile and filtered from the parent tile, as for regular rendering), and a banner on the map shows tiles being computed (`n/total`) or that the current zoom is outside the rendered range.

## 1.0.4 — 2026-10-28

### Performance
- Tile rendering about 3 times faster (measured on a full recompute): each tile now filters the points of its parent tile at the previous zoom instead of all the points of its region, so densely ridden areas no longer slow the computation down at high zooms; PNG tiles are compressed in a single pass (`compress_level=6` instead of `optimize=True`, ~3 % larger files).

## 1.0.3 — 2026-10-28

### Fixes
- Image publication workflow: run the tests on Python 3.12 (the 1.0.2 run failed before building, so no 1.0.2 image was published).

## 1.0.2 — 2026-10-28

### Changes
- Docker image published on GitHub Container Registry for amd64 and arm64 (`ghcr.io/georgieboyfr/wmts-gpx-heatmap`), built and tested automatically for each version tag. `docker-compose.yml` now uses it: no source code or git needed on the host.
- `config.yaml` is optional: without a mounted file, the defaults shipped in the image are used, and the public URL is set with the `BASE_URL` environment variable.

## 1.0.1 — 2026-10-28

### Fixes
- Docker image build failing with `failed to parse Dockerfile: Syntax error - can't find = in "\n"` (malformed `LABEL` line in 1.0.0).

## 1.0.0 — 2026-10-28

First versioned release.

### Administration interface (`/admin`)
- Web admin protected by `ADMIN_TOKEN` (session cookie, CSRF-safe): dashboard, Garmin, data, render and logs tabs.
- Background tasks for rescan, reindex, tile recompute and Garmin sync, with live per-phase progress, ETA, cancellation and history.
- Garmin Connect account connected from the admin, MFA code included; choice to remember the password on the server or not; status, last/next sync, disconnect.
- GPX upload by drag & drop, file list with errors and retry.
- Render settings and color gradient editable live, with an on-the-fly preview map; settings stored as overrides of `config.yaml`.
- Live, filterable application log.

### Fixes
- Duplicate tracks when the watcher and the Garmin sync ingested the same file; segment ids colliding under concurrent ingestion.
- Files copied slowly ingested truncated and then ignored forever.
- Segments crossing a tile without a point in it were not drawn; out-and-back tracks counted twice where their visible parts overlapped.
- Half-written tiles could be served; tiles disappeared during a full recompute.
- Admin endpoints exposed without authentication (CSRF from any web page).

### Changes
- Deleted or modified GPX files are removed/updated on the map; database migrated automatically.
- Watcher waits for files to be stable and ingests them in batches; startup import runs in the background.
- WMTS: case-insensitive KVP parameters, escaped capabilities, `ETag`/`304` on tiles.
- Container runs as a non-root user (`PUID`/`PGID`), with a health check; dependencies pinned; test suite added.
