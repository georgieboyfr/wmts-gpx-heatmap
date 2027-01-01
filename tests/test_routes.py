import json
import math
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import numpy as np
import pytest

from app import elevation, explore, garmin_course, gpsart, vectiles
from app.heatmap import Points
from app.saved_routes import SavedRoutes

from .conftest import write_gpx
from .test_gpsart import LAT, LON, TOKEN, ask, finished, grid, tiles  # noqa: F401
from .test_main import client, main  # noqa: F401

OFF = type("Relay", (), {"enabled": False})()


def loops(tmp_path, **options):
    job = gpsart.RouteJob("x")
    paths = vectiles.VectorPaths(tmp_path / "osm", gpsart.planarize)
    return gpsart.find_loops(paths, LAT, LON, 5, Points.empty(), OFF, 2, job, job.state, ground=elevation.Elevation(tmp_path / "ele"), **options)["routes"]


def test_climb_ignores_bumps():
    assert elevation.climb([100, 102, 100, 102, 100]) == 2
    assert elevation.climb([100, 150, 148, 200, 100, 130]) == 130
    assert elevation.climb([300, 200, 100]) == 0


def test_routes_carry_their_profile(tmp_path, tiles):  # noqa: F811
    for r in loops(tmp_path):
        north = max(p[0] for p in r["path"]) - min(p[0] for p in r["path"])
        assert r["climb"] >= 0.8 * north * 111_130 * 0.04  # au moins une fois la pente, du sud au nord
        assert r["profile"][0][0] == 0 and r["profile"][-1][0] == pytest.approx(r["km"], rel=0.01)
        assert len(r["ele"]) == len(r["path"]) and r["trail"] == 0
        text = gpsart.gpx(r, "a & b")
        assert len(ET.fromstring(text).findall(".//{*}ele")) == len(r["path"])
    assert list((tmp_path / "ele").glob("*.png"))


def test_wanted_climb(tmp_path, tiles):  # noqa: F811
    low, high = (np.mean([r["climb"] for r in loops(tmp_path, climb=c)]) for c in (30, 95))
    assert low < 50 and high > 78


def test_missing_terrain(tmp_path, tiles, monkeypatch):  # noqa: F811
    def down(url):
        raise elevation.ElevationError("panne")
    monkeypatch.setattr(elevation.Elevation, "_get", staticmethod(down))
    found = loops(tmp_path)
    assert found[0]["climb"] is None and "<ele>" not in gpsart.gpx(found[0], "x")
    with pytest.raises(gpsart.RouteError) as e:
        loops(tmp_path, climb=100)
    assert e.value.code == "elevation"


def test_points_to_go_through(tmp_path, tiles):  # noqa: F811
    via = [(LAT + 0.0073, LON + 0.0046), (LAT - 0.0041, LON + 0.0103)]
    for r in loops(tmp_path, via=via):
        assert r["km"] == pytest.approx(5, rel=0.15)
        for a, b in via:
            assert min(math.hypot((p[0] - a) * 111_130, (p[1] - b) * 78_400) for p in r["path"]) < 70
    for point, code in (((LAT + 0.05, LON), "far"), ((LAT + 0.0213, LON), "via")):
        with pytest.raises(gpsart.RouteError) as e:
            loops(tmp_path, via=[point])
        assert e.value.code == code


def test_trails_are_preferred(tmp_path, tiles, monkeypatch):  # noqa: F811
    from .streets import FakeTiles
    data = grid()
    real = FakeTiles(data)

    # une rue sur deux devient un chemin
    from . import streets
    made = streets.line
    count = iter(range(10 ** 6))
    monkeypatch.setattr(streets, "line", lambda p, **k: made(p, **({"class": "track"} if next(count) % 2 else k)))
    monkeypatch.setattr(vectiles.VectorPaths, "_get", staticmethod(real))
    share = {t: np.mean([r["trail"] for r in loops(tmp_path, terrain=t)]) for t in ("trail", "road")}
    assert share["trail"] > 0.6 > 0.4 > share["road"]


class FakeGarmin:
    garmin_connect_devicemessage_url = "/messages"

    def __init__(self, push=True):
        self.saved, self.messages, self.client, self.push = [], [], self, push

    def import_course(self, path):
        points = [{"latitude": float(p.get("lat")), "longitude": float(p.get("lon"))} for p in ET.parse(path).findall(".//{*}trkpt")]
        return {"courseId": None, "courseName": "x", "geoPoints": points, "startPoint": None, "sourceTypeId": None, "description": "x", "privacy": "public"}

    def get_activity_types(self):
        return [{"typeId": 1, "typeKey": "running"}, {"typeId": 6, "typeKey": "trail_running"}]

    def create_course(self, course):
        assert course["startPoint"] == course["geoPoints"][0] and course["sourceTypeId"] == 3 and course["rulePK"] == 2
        assert "privacy" not in course and "description" not in course
        self.saved.append(course)
        return {**course, "courseId": 77}

    def get_device_last_used(self):
        return {"userDeviceId": 5, "lastUsedDeviceName": "Fenix"}

    def post(self, domain, url, **k):
        if not self.push:
            raise RuntimeError("non")
        self.messages += k["json"]


def test_course_reaches_garmin_even_without_the_watch():
    route = {"path": [[45, 5], [45.01, 5]], "km": 1}
    client_ = FakeGarmin()
    assert garmin_course.send(client_, gpsart.gpx(route, "Été"), "Été", "trail_running") == {"id": 77, "watch": "Fenix"}
    assert client_.saved[0]["activityTypePk"] == 6 and client_.saved[0]["courseName"] == "Été"
    assert client_.messages[0]["metaDataId"] == 77
    assert garmin_course.send(FakeGarmin(push=False), gpsart.gpx(route, "x"), "x") == {"id": 77, "watch": None}


def test_saved_shared_and_sent(main, client, tiles, monkeypatch):  # noqa: F811
    assert client.get("/map/saved").status_code == 404  # carte ouverte à tous : rien à enregistrer
    main.settings.set_map_token(TOKEN)
    at = f"/t/{TOKEN}/map/saved"
    assert client.get("/map/saved").status_code == 403
    job = ask(client, shape=None, discover=True, name="Découverte", climb=100).json()
    done = finished(client, job["id"])
    assert done["status"] == "done", done
    saved = client.post(at, json={"job": job["id"], "number": 1}).json()
    assert client.post(at, json={"job": job["id"], "number": 1}).json()["id"] == saved["id"]  # pas de doublon
    assert client.post(at, json={"job": job["id"], "number": 9}).status_code == 404
    listed = client.get(at).json()
    assert [r["id"] for r in listed] == [saved["id"]] and "path" not in listed[0] and listed[0]["run_on"] is None
    assert client.get(f"{at}/{saved['id']}").json()["path"] == done["routes"][0]["path"]
    assert 'filename="decouverte.gpx"' in client.get(f"{at}/{saved['id']}.gpx").headers["content-disposition"]

    # partage : une adresse à part, sans le jeton de la carte
    assert client.get(f"{at}/{saved['id']}/qr.svg").status_code == 404
    link = client.post(f"{at}/{saved['id']}/share").json()["share"]
    path = "/r/" + link.split("/r/")[1]
    assert TOKEN not in link and client.get(path).status_code == 200
    shared = client.get(f"{path}/route.json").json()
    assert shared["path"] == done["routes"][0]["path"] and "id" not in shared and "share" not in shared
    assert client.get(f"{path}/route.gpx").status_code == 200
    assert client.get(f"{at}/{saved['id']}/qr.svg").headers["content-type"] == "image/svg+xml"
    client.delete(f"{at}/{saved['id']}/share")
    assert client.get(path).status_code == client.get(f"{path}/route.json").status_code == 404

    # Garmin
    assert client.post(f"{at}/{saved['id']}/garmin").status_code == 409
    garmin = FakeGarmin()
    monkeypatch.setattr(main.account, "is_configured", lambda: True)
    monkeypatch.setattr(main.account, "client", lambda: garmin)
    assert client.post(f"{at}/{saved['id']}/garmin").json() == {"garmin": {"id": 77, "watch": "Fenix"}, "already": False}
    assert client.post(f"{at}/{saved['id']}/garmin").json()["already"] is True and len(garmin.saved) == 1

    # couru : la trace suit le parcours
    route = [tuple(p) for p in done["routes"][0]["path"]]
    today = datetime.now()
    far = write_gpx(main.engine.db_path.parent / "half.gpx", route[:len(route) // 2], time=f"{today:%Y-%m-%d}T08:00:00Z", sport="running")
    main.engine.bulk_ingest([far])
    assert client.get(at).json()[0]["run_on"] is None
    main.engine.bulk_ingest([write_gpx(main.engine.db_path.parent / "full.gpx", route, time=f"{today:%Y-%m-%d}T09:00:00Z", sport="running")])
    assert client.get(at).json()[0]["run_on"] == f"{today:%Y-%m-%d}"
    assert SavedRoutes(main.DATA_DIR / "routes").list()[0]["run_on"]  # gardé sur le disque
    assert client.delete(f"{at}/{saved['id']}").json() == {"removed": True}
    assert client.get(at).json() == [] and client.delete(f"{at}/{saved['id']}").status_code == 404


def points_of(*lines, year=2024):
    seg = np.concatenate([np.full(len(p), i) for i, p in enumerate(lines)]).astype(np.int32)
    lat, lon = (np.round(np.concatenate([np.array(p)[:, k] for p in lines]) * 1e6).astype(np.int32) for k in (0, 1))
    years = np.concatenate([np.full(len(p), year + i) for i, p in enumerate(lines)]).astype(np.uint16)
    return Points(seg, lat, lon, years, np.ones(len(seg), np.uint8), np.ones(len(seg), np.uint16))


def test_squares():
    assert explore.squares(Points.empty())["square"] is None
    step = 360 / 2 ** 14
    lon = [5 + step * i for i in range(4)]
    found = explore.squares(points_of(*[[(45 + k * step * 0.7, lon[0]), (45 + k * step * 0.7, lon[3])] for k in range(4)]))
    assert found["count"] == 16 and found["square"][2] == 4 and found["cluster"] == 4
    x, y, _ = found["square"]
    assert [x, y] == np.array(found["tiles"]).min(axis=0).tolist()


def town(monkeypatch, half=0.008, found=True):
    ring = [[LON - half, LAT - half], [LON + half, LAT - half], [LON + half, LAT + half], [LON - half, LAT + half], [LON - half, LAT - half]]
    body = [{"nom": "Testville", "code": "1", "contour": {"type": "Polygon", "coordinates": [ring]}}] if found else []
    import io
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(body).encode()))


def test_town_coverage(tmp_path, tiles, monkeypatch):  # noqa: F811
    town(monkeypatch)
    dlat = 90 / 111_130
    rows = [[(LAT + r * dlat, LON - 0.01), (LAT + r * dlat, LON + 0.01)] for r in range(-9, 10, 2)]
    job = gpsart.RouteJob("x")
    paths = vectiles.VectorPaths(tmp_path, gpsart.planarize)
    found = explore.find_coverage(paths, LAT, LON, points_of(*rows), 1, job, job.state)
    assert found["town"] == "Testville" and found["trails"] is None
    s = found["streets"]
    assert s["total_km"] == pytest.approx((19 * 1.256 + 14 * 1.778), rel=0.1)
    assert s["km"] == pytest.approx(10 * 1.256, rel=0.1)  # les rues seulement croisées ne comptent pas
    years = [p for _, p in found["years"]]
    assert years == sorted(years) and len(years) == 10 and years[-1] == s["percent"]
    assert found["missing"]
    nothing = explore.find_coverage(paths, LAT, LON, Points.empty(), 1, job, job.state)
    assert nothing["streets"]["km"] == 0 and nothing["years"] == []
    town(monkeypatch, found=False)
    with pytest.raises(gpsart.RouteError) as e:
        explore.find_coverage(paths, LAT, LON, Points.empty(), 1, job, job.state)
    assert e.value.code == "abroad"


def test_exploration_api(main, client, tiles, monkeypatch):  # noqa: F811
    assert client.get("/map/squares.json").json()["count"] == 0
    main.engine.bulk_ingest([write_gpx(main.engine.db_path.parent / "a.gpx", [(LAT, LON - 0.005), (LAT, LON + 0.005)], time="2024-03-05T08:00:00Z", sport="running")])
    assert client.get("/map/squares.json").json()["count"] >= 1
    assert client.post("/map/coverage", json={"lat": LAT, "lon": LON}).status_code == 404
    box = {"south": LAT - 0.01, "north": LAT + 0.01, "west": LON - 0.01, "east": LON + 0.01, "width": 400}
    r = client.get("/map/poster/2024.png", params=box)
    assert r.headers["content-type"] == "image/png"
    import io

    from PIL import Image
    sheet = np.asarray(Image.open(io.BytesIO(r.content)).convert("L"))
    assert sheet.shape == (566, 400) and sheet[:450].max() > 45 > sheet[40, 40]
    assert client.get("/map/poster/2023.png", params=box).status_code == 404
    assert client.get("/map/poster/2024.png", params={**box, "north": LAT - 0.02}).status_code == 400
    main.settings.set_map_token(TOKEN)
    for path in ("squares.json", "track/1.json", "poster/2024.png"):
        assert client.get(f"/map/{path}", params=box).status_code == 403
    town(monkeypatch)
    job = client.post(f"/t/{TOKEN}/map/coverage", json={"lat": LAT, "lon": LON}).json()
    done = finished(client, job["id"])
    assert done["status"] == "done" and done["town"] == "Testville" and 0 < done["streets"]["percent"] < 20


def test_private_places_stay_out(main, client):  # noqa: F811
    main.engine.bulk_ingest([write_gpx(main.engine.db_path.parent / "a.gpx", [(LAT, LON - 0.01), (LAT, LON), (LAT, LON + 0.01)], time="2024-03-05T08:00:00Z", sport="running")])
    seg = client.get("/map/passes", params={"lat": LAT, "lon": LON + 0.008}).json()["items"][0]["id"]
    main.engine.zones = [{"hidden": (LAT, LON, 300)}]
    lines = client.get(f"/map/track/{seg}.json").json()["lines"]
    assert len(lines) == 2
    assert all(math.hypot((a - LAT) * 111_130, (b - LON) * 78_400) > 290 for part in lines for a, b in part)


def test_short_block_between_two_taken_streets_is_not_taken():
    """Une ruelle de 40 m entre deux rues courues : ses bouts sont près des traces, mais croisés."""
    up = 40 / 111_130
    runs = points_of([(LAT, LON - 0.005), (LAT, LON + 0.005)], [(LAT + up, LON - 0.005), (LAT + up, LON + 0.005)])
    lat = LAT + up * np.array([0.1, 0.3, 0.7, 0.9])
    box = (LAT - 0.01, LON - 0.01, LAT + 0.01, LON + 0.01)
    across = explore._first_years(runs, lat, np.full(4, LON), explore._heading(np.zeros(4), np.ones(4)), box)
    along = explore._first_years(runs, lat, np.full(4, LON), explore._heading(np.ones(4), np.full(4, 0.2)), box)
    backwards = explore._first_years(runs, lat, np.full(4, LON), explore._heading(-np.ones(4), np.zeros(4)), box)
    assert not across.any() and along.all() and backwards.all()


def test_cemetery_paths_are_not_to_discover():
    from app import osm

    from .streets import line, tile
    ring = [(1000, 1000), (3000, 1000), (3000, 3000), (1000, 3000)]
    ways = tile(line([(1200, 2000), (2800, 2000)], **{"class": "track"}), line([(100, 500), (900, 500)], **{"class": "track"}))
    for kind, expected in (("cemetery", [osm.MINOR, osm.TRAIL]), ("residential", [osm.TRAIL, osm.TRAIL])):
        for content in (tile(line(ring, polygon=True, **{"class": kind}), layer="landuse") + ways, ways + tile(line(ring, polygon=True, **{"class": kind}), layer="landuse")):
            assert vectiles.parse(content, 0, 0)[4].tolist() == expected
