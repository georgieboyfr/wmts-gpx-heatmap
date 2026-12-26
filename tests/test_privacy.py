"""Zones masquées, jeton d'accès, adresses publiques."""
import math

import mercantile
import numpy as np
import pytest

from app import privacy
from app.heatmap import HeatmapEngine

from .conftest import make_config, write_gpx
from .test_main import AUTH, client, main, wait_job  # noqa: F401 (fixtures)

LAT, LON = 48.85, 2.0
T0 = "2024-05-01T08:00:00Z"


def zone(lat=LAT, lon=LON, radius=300):
    return privacy.validate_zones([{"name": "Maison", "lat": lat, "lon": lon, "radius_m": radius}])


def distance(lat, lon, lat0, lon0):
    return np.hypot((lon - lon0) * 111_320 * math.cos(math.radians(lat0)), (lat - lat0) * 110_574)


def min_distance_to_lines(pts, lat0, lon0):
    """Plus courte distance entre un point et les tronçons (pas seulement les points)."""
    best = np.inf
    for s in np.unique(pts.seg):
        m = pts.seg == s
        la, lo = pts.lat[m] / 1e6, pts.lon[m] / 1e6
        for i in range(len(la) - 1):
            t = np.linspace(0, 1, 400)
            best = min(best, distance(la[i] + t * (la[i + 1] - la[i]), lo[i] + t * (lo[i + 1] - lo[i]), lat0, lon0).min())
    return best


def test_hidden_disc_covers_the_zone_without_being_centered_on_it():
    for _ in range(50):
        z, = zone()
        lat, lon, radius = z["hidden"]
        shift = distance(lat, lon, LAT, LON)
        assert 50 < shift < 190 and radius >= shift + 300


def test_unchanged_zone_keeps_its_disc():
    first = zone()
    again = privacy.validate_zones([{**first[0], "name": "Domicile"}], first)
    assert again[0]["hidden"] == first[0]["hidden"] and again[0]["name"] == "Domicile"


@pytest.mark.parametrize("bad", ["x", [1], [{"lat": 91, "lon": 0, "radius_m": 100}], [{"lat": 1, "lon": 0}],
                                 [{"lat": 1, "lon": 0, "radius_m": 10}], [{"lat": True, "lon": 0, "radius_m": 100}],
                                 [{"lat": float("nan"), "lon": 0, "radius_m": 100}]])
def test_invalid_zones(bad):
    with pytest.raises(ValueError):
        privacy.validate_zones(bad)


def test_nothing_visible_inside_a_zone(engine, gpx_dir):
    engine.zones = tuple(zone())
    rng = np.random.default_rng(0)
    loop = [(LAT + 0.004 * math.sin(a), LON + 0.006 * math.sin(2 * a)) for a in np.linspace(0, 6.28, 60)]
    noisy = [(LAT + float(a), LON + float(b)) for a, b in rng.normal(0, 0.004, (80, 2))]
    engine.bulk_ingest([
        write_gpx(gpx_dir / "through.gpx", [(LAT, LON - 0.05), (LAT, LON + 0.05)], time=T0),  # traverse sans point dedans
        write_gpx(gpx_dir / "loop.gpx", loop), write_gpx(gpx_dir / "noisy.gpx", noisy),
        write_gpx(gpx_dir / "inside.gpx", [(LAT, LON), (LAT + 0.0001, LON)]),
        write_gpx(gpx_dir / "far.gpx", [(LAT + 0.1, LON), (LAT + 0.1, LON + 0.01)])])
    pts = engine.visible_points()
    assert min_distance_to_lines(pts, LAT, LON) > 299
    lat, lon, radius = engine.zones[0]["hidden"]
    assert min_distance_to_lines(pts, lat, lon) > radius - 1
    # le reste est intact
    assert pts.lon.min() == round((LON - 0.05) * 1e6) and pts.lon.max() == round((LON + 0.05) * 1e6)
    assert pts.lat.max() == round((LAT + 0.1) * 1e6)
    assert engine.point_count > len(pts) - 100 and len(engine.pts) == engine.point_count
    assert set(np.unique(pts.year)) == {0, 2024}


def test_changing_zones_matches_a_full_recompute_and_is_reversible(tmp_path, gpx_dir):
    def tiles(e):
        return {p.relative_to(e.tiles_dir): p.read_bytes() for p in e.tiles_dir.rglob("*.png")}
    engine = HeatmapEngine(make_config(tmp_path))
    engine.bulk_ingest([write_gpx(gpx_dir / "a.gpx", [(LAT, LON - 0.03), (LAT, LON + 0.03)], time=T0, sport="running")])
    before = tiles(engine)
    t = mercantile.tile(LON, LAT, 14)
    engine.hd_tile(14, t.x, t.y)
    assert engine.set_zones(zone())
    # effacé tout de suite, avant même le recalcul
    assert not engine.tile_path(14, t.x, t.y).exists() and not engine.tile_path(14, t.x, t.y, "run").exists()
    assert engine.hd_tile(14, t.x, t.y) is None
    zones = engine.zones
    engine.close()
    engine = HeatmapEngine({**make_config(tmp_path), "privacy_zones": list(zones)})  # redémarrage avant le recalcul
    assert engine.pending_rerender.boxes
    engine.render_zones()
    assert not engine.pending_rerender.boxes
    masked = {k: v for k, v in tiles(engine).items() if k.parts[0] != "hd"}
    assert masked != before
    engine.rerender_all()
    assert tiles(engine) == masked
    assert not engine.set_zones(zones)  # rien de changé
    engine.set_zones([])
    engine.render_zones()
    assert tiles(engine) == before
    engine.close()


# ---------- accès ----------

TILE = mercantile.tile(2.005, LAT, 14)
XYZ = f"/tiles/heatmap/14/{TILE.x}/{TILE.y}.png"
WMTS = f"/wmts/1.0.0/heatmap/default/GoogleMapsCompatible/14/{TILE.y}/{TILE.x}.png"


@pytest.fixture
def track(main, tmp_path):  # noqa: F811
    main.engine.bulk_ingest([write_gpx(tmp_path / "gpx" / "a.gpx", [(LAT, 2.0), (LAT, 2.01)], time=T0, sport="running")])


def test_xyz_wmts_and_hd_tiles(client, track):  # noqa: F811
    r = client.get(XYZ)
    assert r.status_code == 200 and r.content == client.get(WMTS).content
    assert r.headers["cache-control"] == "public, max-age=300"
    hd = client.get(XYZ.replace(".png", "@2x.png"))
    assert hd.status_code == 200 and hd.content != r.content and hd.headers["etag"] != r.headers["etag"]
    assert client.get(XYZ, headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    assert client.get(XYZ.replace("heatmap", "heatmap-run")).headers["etag"] != '"empty"'
    assert client.get(XYZ.replace("heatmap", "heatmap-nope")).status_code == 404
    assert client.get(WMTS.replace("heatmap", "autre")).status_code == 200  # clients WMTS tolérés
    info = client.get("/tiles/heatmap-run.json").json()
    assert info["tiles"] == ["http://testserver/tiles/heatmap-run/{z}/{x}/{y}.png"] and info["maxzoom"] == 14
    assert client.get("/tiles/nope.json").status_code == 404
    assert client.get("/map").status_code == 200
    assert [lay["id"] for lay in client.get("/map.json").json()["layers"]] == [
        "heatmap", "heatmap-current", "heatmap-2024", "heatmap-foot", "heatmap-run"]


def test_token_protects_everything_public(client, track):  # noqa: F811
    r = client.post("/admin/api/privacy/token", json={"protected": True}, headers=AUTH).json()
    prefix = r["map_url"].removeprefix("http://testserver").removesuffix("/map")
    assert prefix.startswith("/t/") and len(prefix) > 20
    caps = "/wmts?REQUEST=GetCapabilities"
    paths = [XYZ, XYZ.replace(".png", "@2x.png"), WMTS, caps, "/map", "/map.json", "/tiles/heatmap.json",
             "/map/timeline/2024.json"]
    for path in paths:
        assert client.get(path).status_code == 403, path
        assert client.get(prefix + path).status_code == 200, path
        assert client.get("/t/faux" + path).status_code == 404, path
    assert client.get(prefix + XYZ).headers["cache-control"].startswith("private")
    # les adresses annoncées portent le jeton
    assert f"http://testserver{prefix}/wmts/1.0.0/heatmap/" in client.get(prefix + caps).text
    assert client.get("/admin/api/layers", headers=AUTH).json()["base_url"] == f"http://testserver{prefix}"
    # le jeton de la carte n'ouvre pas l'admin, qui reste joignable à son adresse
    assert client.get(prefix + "/admin").status_code == 404
    assert client.get(prefix + "/admin/api/status").status_code == 404
    assert client.get("/admin").status_code == 200 and client.get("/health").status_code == 200
    assert "map_token" not in client.get("/admin/api/settings", headers=AUTH).text

    renewed = client.post("/admin/api/privacy/token", json={"protected": True}, headers=AUTH).json()["map_url"]
    assert prefix not in renewed and client.get(prefix + XYZ).status_code == 404
    client.post("/admin/api/privacy/token", json={"protected": False}, headers=AUTH)
    assert client.get(XYZ).status_code == 200 and client.get(prefix + XYZ).status_code == 404
    assert client.post("/admin/api/privacy/token", json={"protected": True}).status_code == 401


def test_token_from_environment(main, client, track, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "ENV_MAP_TOKEN", "jeton-fixe")
    assert client.get(XYZ).status_code == 403 and client.get("/t/jeton-fixe" + XYZ).status_code == 200
    assert client.post("/admin/api/privacy/token", json={"protected": False}, headers=AUTH).status_code == 400


def test_zones_from_the_admin(main, client, track):  # noqa: F811
    assert client.get("/admin/api/privacy").status_code == 401
    zones = [{"name": "Maison", "lat": LAT, "lon": 2.005, "radius_m": 500}]
    r = client.put("/admin/api/privacy/zones", json=zones, headers=AUTH)
    assert r.status_code == 200 and r.json()["zones"] == zones  # le disque réel n'est pas renvoyé
    assert wait_job(main, r).status == "done"
    assert client.get(XYZ).headers["etag"] == '"empty"'
    assert client.put("/admin/api/privacy/zones", json=zones, headers=AUTH).json()["job"] is None
    assert client.put("/admin/api/privacy/zones", json=[{"lat": 1}], headers=AUTH).status_code == 400
    wait_job(main, client.put("/admin/api/privacy/zones", json=[], headers=AUTH))
    assert client.get(XYZ).headers["etag"] != '"empty"'


def test_example_base_url_is_replaced_by_the_request_address(main, client, monkeypatch):  # noqa: F811
    headers = {"Host": "heatmap.exemple.fr", "X-Forwarded-Proto": "https"}
    caps = client.get("/wmts?REQUEST=GetCapabilities", headers=headers).text
    assert "https://heatmap.exemple.fr/wmts/1.0.0/heatmap/" in caps
    evil = client.get("/wmts?REQUEST=GetCapabilities", headers={"Host": 'x"><script>'}).text
    assert "<script>" not in evil
    assert client.get("/admin/api/status", headers=AUTH).json()["service"]["base_url_is_placeholder"]
    monkeypatch.setattr(main, "BASE_URL_IS_PLACEHOLDER", False)
    monkeypatch.setattr(main, "BASE_URL", "https://carte.exemple.fr")
    assert "https://carte.exemple.fr/wmts/1.0.0/" in client.get("/wmts?REQUEST=GetCapabilities", headers=headers).text


def test_timeline_route(client, track):  # noqa: F811
    r = client.get("/map/timeline/2024.json")
    assert r.headers["content-encoding"] == "gzip" and len(r.json()["tracks"]) == 1
    assert client.get("/map/timeline/1999.json").status_code == 404


def test_missing_foot_layer_is_computed_at_startup(main, client, track):  # noqa: F811
    import shutil
    shutil.rmtree(main.engine.layer_dir("foot"))
    main.resume_interrupted()
    job, = main.jobs.active("rerender-layers") or [main.jobs.get(1)]
    assert job.wait(15) and job.status == "done"
    assert client.get(XYZ.replace("heatmap", "heatmap-foot")).headers["etag"] != '"empty"'
