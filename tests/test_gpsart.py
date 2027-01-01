import json
import math
import os
import re
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from app import gpsart, lettering, osm, vectiles
from app.jobs import NULL_PROGRESS, JobCancelled

from .streets import FakeTiles, line, tile
from .conftest import wait_until, write_gpx
from .test_main import client, main  # noqa: F401

LAT, LON = 45.18, 5.72
TOKEN = "abcdefgh1234"


def grid(step_m=90, half=22, **tags):
    """Réponse Overpass : un quadrillage de rues autour du départ."""
    dlat, dlon = step_m / 111_130, step_m / (111_320 * math.cos(math.radians(LAT)))
    size = 2 * half + 1

    def ident(r, c):
        return 1000 + r * size + c
    nodes = [{"type": "node", "id": ident(r, c), "lat": LAT + (r - half) * dlat, "lon": LON + (c - half) * dlon}
             for r in range(size) for c in range(size)]
    tags = {"highway": "residential", **tags}
    ways = [{"type": "way", "id": i, "nodes": [ident(i, c) for c in range(size)], "tags": tags} for i in range(size)]
    ways += [{"type": "way", "id": 500 + i, "nodes": [ident(r, i) for r in range(size)], "tags": tags} for i in range(size)]
    return {"elements": ways + nodes}


class FakeOverpass:
    """Remplace le téléchargement ; rend tout le quadrillage pour chaque carré, comme le font
    deux carrés voisins pour une voie à cheval."""

    def __init__(self, data):
        self.data, self.queries = data, []

    def __call__(self, url, query):
        self.queries.append((url, query))
        if isinstance(self.data, Exception):
            raise self.data
        return json.loads(json.dumps(self.data))


@pytest.fixture
def overpass(monkeypatch):
    fake = FakeOverpass(grid())
    monkeypatch.setattr(osm.OsmPaths, "_fetch", staticmethod(fake))
    monkeypatch.setattr(osm, "RETRY_WAIT_S", 0)
    return fake


@pytest.fixture
def tiles(monkeypatch):
    fake = FakeTiles(grid())
    monkeypatch.setattr(vectiles.VectorPaths, "_get", staticmethod(fake))
    return fake


def test_penalties():
    assert osm.penalty({"highway": "footway"}) == 1
    assert osm.penalty({"highway": "steps"}) > 1
    assert osm.penalty({"highway": "residential", "access": "private"}) is None
    assert osm.penalty({"highway": "residential", "access": "private", "foot": "yes"}) == 1
    assert osm.penalty({"highway": "path", "foot": "no"}) is None
    assert osm.penalty({"highway": "path", "sac_scale": "alpine_hiking"}) is None
    assert osm.penalty({"highway": "construction"}) is None


def test_paths_are_merged_cached_and_survive_an_outage(tmp_path, overpass):
    paths = osm.OsmPaths(tmp_path, ("http://one", "http://two"))
    box = (LAT - 0.01, LON - 0.01, LAT + 0.01, LON + 0.01)
    lat, lon, edges, weight, kind = paths.load(*box, NULL_PROGRESS)
    cells = len(osm.OsmPaths.cells(*box))
    assert len(overpass.queries) == cells >= 2
    assert len(edges) == len(np.unique(edges, axis=0)) == len(weight) == len(kind) > 500  # pas de doublon entre carrés
    paths.load(*box, NULL_PROGRESS)
    assert len(overpass.queries) == cells  # tout vient du disque

    overpass.data = osm.OsmError("occupé")
    for f in tmp_path.glob("*.npz"):
        os.utime(f, (1, 1))  # périmé : redemandé, puis gardé faute de mieux
    assert len(paths.load(*box, NULL_PROGRESS)[2]) == len(edges)
    assert {u for u, _ in overpass.queries} == {"http://one", "http://two"}
    with pytest.raises(osm.OsmError):
        paths.load(10, 10, 10.01, 10.01, NULL_PROGRESS)
    with pytest.raises(osm.OsmError):
        paths.load(10, 10, 12, 12, NULL_PROGRESS)


def test_incomplete_answers_are_refused(monkeypatch):
    import io
    import urllib.request

    class Answer(io.BytesIO):
        headers = {}
    for body in (b"<html>busy</html>", b'{"elements": [], "remark": "runtime error: Query timed out"}', b"[]"):
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, _b=body, **k: Answer(_b))
        with pytest.raises(osm.OsmError):
            osm.OsmPaths._fetch("http://x", "q")


def test_drawings():
    t = np.linspace(0, 6, 80)
    shape = gpsart.from_drawing(np.c_[np.cos(t), np.sin(t)] * 50 + 300)
    assert np.abs(shape).max() == pytest.approx(1)
    for bad in ([], [[0, 0]] * 10, [[0, 0], [1, 0], [2, 0]], [[0, 0], [1, float("nan")], [2, 2]], [[0, 0, 0]] * 5):
        with pytest.raises(ValueError):
            gpsart.from_drawing(bad)


def meters(path):
    p = np.radians(np.asarray(path))
    d = np.diff(p, axis=0)
    return np.hypot(d[:, 0], d[:, 1] * np.cos(p[:-1, 0])) * 6371000


def test_heart_on_a_grid(tmp_path, overpass):
    overpass.data = grid()
    job = gpsart.RouteJob("x")
    found = gpsart.find_routes(osm.OsmPaths(tmp_path, ("http://one",)), LAT, LON, 6, gpsart.SHAPES["heart"], "none", None, None, 2, job, job.state)
    assert 3 <= len(found["routes"]) <= gpsart.MAX_ROUTES
    for r in found["routes"]:
        assert r["path"][0] == r["path"][-1] == pytest.approx([LAT, LON], abs=1e-4)
        assert r["km"] == pytest.approx(6, rel=0.12)
        steps = meters(r["path"])
        assert steps.sum() / 1000 == pytest.approx(r["km"], rel=0.01)
        assert steps.max() < 95  # uniquement des rues du quadrillage
        assert r["gap"] < 60
    assert job.state[0] == job.state[1]


def test_unseen_prefers_new_streets(engine, gpx_dir):
    engine.bulk_ingest([write_gpx(gpx_dir / "a.gpx", [(LAT, LON), (LAT, LON + 0.02)])])
    pts = engine.visible_points()
    seen = gpsart.already_taken(pts, np.array([LAT + 0.0001, LAT + 0.002]), np.array([LON + 0.01, LON + 0.01]))
    assert seen.tolist() == [True, False]
    assert not gpsart.already_taken(pts, np.array([10.0]), np.array([10.0])).any()


def test_cancelled_search(tmp_path, overpass):
    job = gpsart.RouteJob("x")
    threading.Timer(0.6, job.cancel).start()
    with pytest.raises(JobCancelled):
        gpsart.find_routes(osm.OsmPaths(tmp_path, ("http://one",)), LAT, LON, 8, gpsart.SHAPES["star"], "none", None, None, 1, job, job.state)


def ask(client, prefix=f"/t/{TOKEN}", **body):  # noqa: F811
    return client.post(prefix + "/map/routes", json={"lat": LAT, "lon": LON, "km": 4, "shape": "heart", "prefer": "none", "name": "Cœur", **body})


def finished(client, job_id):  # noqa: F811
    state = {}

    def done():
        state.update(client.get(f"/t/{TOKEN}/map/routes/{job_id}").json())
        return state["status"] != "running"
    assert wait_until(done, 60)
    return state


def test_api(main, client, tiles):  # noqa: F811
    # sans jeton, la recherche reste fermée
    assert client.get("/map.json").json()["routes"] is None
    assert ask(client, "").status_code == 404
    main.settings.set_map_token(TOKEN)
    info = client.get(f"/t/{TOKEN}/map.json").json()["routes"]
    assert "heart" in info["shapes"] and info["prefer"] == ["unseen", "none"]
    assert ask(client, "").status_code == 403
    for bad in ({"km": 100}, {"lat": 89}, {"prefer": "x"}):
        assert ask(client, **bad).status_code == 422
    assert ask(client, shape="nope").status_code == 400
    assert ask(client, shape=None, drawing=[[0, 0], [1, 0]]).status_code == 400

    job = ask(client).json()
    assert ask(client).status_code == 409  # une seule à la fois
    done = finished(client, job["id"])
    assert done["status"] == "done" and done["progress"] == 1
    r = client.get(f"/t/{TOKEN}/map/routes/{job['id']}/1.gpx")
    assert 'filename="coeur-1.gpx"' in r.headers["content-disposition"]
    points = ET.fromstring(r.content).findall(".//{*}trkpt")
    assert len(points) == len(done["routes"][0]["path"])
    assert client.get(f"/map/routes/{job['id']}/1.gpx").status_code == 403
    assert client.get(f"/t/{TOKEN}/map/routes/{job['id']}/9.gpx").status_code == 404

    # départ loin de tout chemin, puis serveur saturé
    far = ask(client, lat=LAT + 0.026).json()
    assert finished(client, far["id"])["error"] == "start"
    tiles.data = osm.OsmError("occupé")
    away = ask(client, lat=40).json()
    assert finished(client, away["id"])["error"] == "paths"


def test_api_cancel(main, client, tiles):  # noqa: F811
    main.settings.set_map_token(TOKEN)
    job = ask(client, km=9, drawing=None).json()
    assert client.delete(f"/t/{TOKEN}/map/routes/{job['id']}").json() == {"cancelled": True}
    assert finished(client, job["id"])["status"] == "cancelled"


def distance_to_line(p, line):
    a, d = line[:-1], np.diff(line, axis=0)
    t = np.clip(((p - a) * d).sum(axis=1) / np.maximum((d ** 2).sum(axis=1), 1e-12), 0, 1)
    return np.hypot(*(a + t[:, None] * d - p).T).min()


def test_every_character_is_drawn_on_the_line():
    for char, (width, strokes) in lettering.GLYPHS.items():
        for closed in (False, True):
            points, twice = lettering.outline(char, closed)
            for stroke in strokes:  # aucun trait oublié : ses bouts et son milieu sont sur le tracé
                for a, b in zip(stroke, stroke[1:]):
                    for p in (a, b, ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)):
                        assert distance_to_line(np.array(p), points) < 0.002, char
            assert 0 <= twice < 0.51 and points[:, 0].max() <= width + 0.3


def test_text_rules():
    assert lettering.clean(" é <3 ") == "E♥" and lettering.clean("❤️") == "♥" and lettering.clean("œ") == "OE"
    for bad in ("", "  ", "TROIS", "A!", None):
        with pytest.raises(ValueError):
            lettering.clean(bad)
    word, _ = lettering.outline("HI", True)
    assert word[-1][1] == word[-2][1] == lettering.UNDERLINE  # retour sous le mot


def test_one_way_text_on_a_grid(tmp_path, overpass):
    shape, twice = lettering.outline("LU", False)
    job = gpsart.RouteJob("x")
    found = gpsart.find_routes(osm.OsmPaths(tmp_path, ("http://one",)), LAT, LON, 6, shape, "none", None, None, 2, job, job.state,
                               closed=False, retraced=twice, rotation=gpsart.TEXT_ROTATION)
    assert found["closed"] is False
    for r in found["routes"]:
        assert r["path"][0] == pytest.approx([LAT, LON], abs=1e-4)
        assert r["back"] > 300 and r["km"] == pytest.approx(6, rel=0.12) and r["gap"] < 60


def test_open_drawings_and_large_areas(tmp_path, overpass):
    line = gpsart.from_drawing([[0, 0], [1, 0]], closed=False)  # une ligne n'est pas une boucle
    assert np.abs(line).max() == pytest.approx(1)
    with pytest.raises(ValueError):
        gpsart.from_drawing([[0, 0], [1, 0], [2, 0]])
    diagonal, job = gpsart.from_drawing([[0, 0], [1, 1]], closed=False), gpsart.RouteJob("x")
    with pytest.raises(gpsart.RouteError, match="large"):
        gpsart.find_routes(osm.OsmPaths(tmp_path, ("http://one",)), LAT, LON, 25, diagonal, "none", None, None, 1, job, job.state, closed=False)


def test_api_text(main, client, tiles):  # noqa: F811
    main.settings.set_map_token(TOKEN)
    assert ask(client, shape=None, text="TROP LONG").status_code == 400
    job = ask(client, shape=None, text="l♥", closed=False, name="L♥").json()
    done = finished(client, job["id"])
    assert done["status"] == "done" and done["closed"] is False
    assert client.get(f"/t/{TOKEN}/map/routes/{job['id']}/1.gpx").status_code == 200


def test_page_names_every_shape():
    page = (gpsart.Path(gpsart.__file__).parent / "static" / "map.js").read_text(encoding="utf-8")
    for name in gpsart.SHAPES:
        assert page.count(f"{name}: \"") == 2, name


def test_page_labels_are_not_defined_twice():
    # un doublon dans un objet JavaScript écrase le premier sans rien dire
    page = (gpsart.Path(gpsart.__file__).parent / "static" / "map.js").read_text(encoding="utf-8")
    for block in page.split("routes: {")[1:]:
        flat, depth = "", 0
        for c in block:
            depth += (c in "{(") - (c in "})")
            if depth < 0:
                break
            flat += c if depth == 0 else ""
        keys = re.findall(r"(?:^|,)\s*(\w+):", re.sub(r'"[^"]*"|`[^`]*`', "", flat))
        assert len(keys) > 20 and len(keys) == len(set(keys)), keys


def test_discovery_prefers_new_streets(tmp_path, overpass, engine, gpx_dir):
    # déjà couru : toutes les rues à l'est du départ
    dlat, dlon = 90 / 111_130, 90 / (111_320 * math.cos(math.radians(LAT)))
    rows = [write_gpx(gpx_dir / f"r{r}.gpx", [(LAT + r * dlat, LON), (LAT + r * dlat, LON + 22 * dlon)]) for r in range(-22, 23)]
    cols = [write_gpx(gpx_dir / f"c{c}.gpx", [(LAT - 22 * dlat, LON + c * dlon), (LAT + 22 * dlat, LON + c * dlon)]) for c in range(0, 23)]
    engine.bulk_ingest(rows + cols)
    job = gpsart.RouteJob("x")
    found = gpsart.find_loops(osm.OsmPaths(tmp_path, ("http://one",)), LAT, LON, 5, engine.visible_points(), None, 2, job, job.state)
    assert found["kind"] == "discover" and len(found["routes"]) >= 2
    for r in found["routes"]:
        path = np.array(r["path"])
        assert r["path"][0] == r["path"][-1]
        assert r["km"] == pytest.approx(5, rel=0.1) and meters(path).sum() / 1000 == pytest.approx(r["km"], rel=0.01)
        assert r["fresh_km"] > 0.75 * r["km"]
        assert np.median(path[:, 1]) < LON  # à l'ouest
        assert r["parts"][0][1] == 0 and r["parts"][-1][2] == len(path) - 1
        assert all(a[2] == b[1] and a[0] != b[0] for a, b in zip(r["parts"], r["parts"][1:]))
        # pas de demi-tour : aucune rue prise deux fois
        steps = [frozenset((tuple(a), tuple(b))) for a, b in zip(r["path"], r["path"][1:])]
        assert len(steps) - len(set(steps)) <= 2


def test_api_discovery(main, client, tiles):  # noqa: F811
    main.settings.set_map_token(TOKEN)
    job = ask(client, shape=None, discover=True, name="Découverte").json()
    done = finished(client, job["id"])
    assert done["status"] == "done" and done["kind"] == "discover"
    assert done["routes"][0]["fresh_km"] > 3
    r = client.get(f"/t/{TOKEN}/map/routes/{job['id']}/1.gpx")
    assert 'filename="decouverte-1.gpx"' in r.headers["content-disposition"]


def test_passes(main, client, tmp_path):  # noqa: F811
    folder = tmp_path / "gpx"
    east = [(LAT, LON - 0.01), (LAT, LON + 0.01)]  # aucun point près du centre : seul le tronçon y passe
    files = [write_gpx(folder / "a.gpx", east, time="2024-03-05T08:00:00Z", sport="running"),
             write_gpx(folder / "b.gpx", east[::-1], time="2026-12-31T08:00:00Z", sport="running"),
             write_gpx(folder / "c.gpx", [(LAT + 0.01, LON), (LAT - 0.01, LON + 0.0001)], time="2024-06-01T08:00:00Z", sport="cycling"),
             write_gpx(folder / "d.gpx", [(LAT + 0.001, LON - 0.01), (LAT + 0.001, LON + 0.01)], time="2025-01-01T08:00:00Z", sport="running")]
    main.engine.bulk_ingest(files)
    d = client.get("/map/passes", params={"lat": LAT, "lon": LON, "radius": 20}).json()
    items = d.pop("items")
    assert [(i["date"], i["sport"]) for i in items] == [("2026-12-31", "run"), ("2024-06-01", "ride"), ("2024-03-05", "run")]
    assert items[0]["km"] == pytest.approx(1.6, abs=0.1)
    line = client.get(f"/map/track/{items[1]['id']}.json").json()["lines"]
    assert np.allclose(line, [[[LAT + 0.01, LON], [LAT - 0.01, LON + 0.0001]]])
    assert client.get("/map/track/9999.json").status_code == 404
    assert d == {"count": 3, "first": "2024-03-05", "last": "2026-12-31", "years": [[2024, 2], [2026, 1]], "sports": {"run": 2, "ride": 1}}
    assert client.get("/map/passes", params={"lat": LAT + 0.005, "lon": LON + 0.005}).json()["count"] == 0
    assert client.get("/map/passes", params={"lat": 95, "lon": 0}).status_code == 422
    # zone masquée : comme si rien n'y était
    main.engine.zones = [{"hidden": (LAT, LON, 200)}]
    assert client.get("/map/passes", params={"lat": LAT, "lon": LON}).json()["count"] == 0
    main.settings.set_map_token(TOKEN)
    assert client.get("/map/passes", params={"lat": LAT, "lon": LON}).status_code == 403


def alpha(content):
    import io

    from PIL import Image
    return np.asarray(Image.open(io.BytesIO(content)).convert("RGBA"))[..., 3]


def test_forgotten_paths(main, client, tmp_path):  # noqa: F811
    import mercantile
    now = datetime.now(timezone.utc)
    t = mercantile.tile(LON, LAT, 14)
    b = mercantile.bounds(t)
    third = (b.north - b.south) / 3

    def track(name, lat, days_ago):
        when = (now - timedelta(days=days_ago)).strftime("%Y-%m-%dT08:00:00Z") if days_ago is not None else None
        return write_gpx(tmp_path / "gpx" / name, [(lat, b.west), (lat, b.east)], **({"time": when} if when else {}))
    old, kept = b.south + third, b.south + 2 * third
    main.engine.bulk_ingest([track("old.gpx", old, 3 * 366), track("kept.gpx", kept, 3 * 366), track("again.gpx", kept, 100),
                             track("undated.gpx", b.south + 1.5 * third, None)])
    assert main.engine.forgotten_years() == client.get("/map.json").json()["forgotten"] == [1, 2, 3]

    def rows(content):  # hauteurs des traits, du haut vers le bas
        lines = np.flatnonzero(alpha(content)[:, alpha(content).shape[1] // 2])
        return sorted({round(float(v) / alpha(content).shape[0] * 3) for v in lines})
    for path, size in (("", 256), ("@2x", 512)):
        r = client.get(f"/tiles/forgotten-2/14/{t.x}/{t.y}{path}.png")
        assert r.status_code == 200 and alpha(r.content).shape == (size, size)
        assert rows(r.content) == [2]  # seule l'ancienne trace jamais reprise
    assert not alpha(client.get(f"/tiles/forgotten-5/14/{t.x}/{t.y}.png").content).any()
    assert client.get(f"/tiles/forgotten-4/14/{t.x}/{t.y}.png").status_code == 404

    main.engine.bulk_ingest([track("back.gpx", old, 10)])  # repris : il disparaît
    assert not alpha(client.get(f"/tiles/forgotten-2/14/{t.x}/{t.y}.png").content).any()
    main.settings.set_map_token(TOKEN)
    assert client.get(f"/tiles/forgotten-2/14/{t.x}/{t.y}.png").status_code == 403


def test_recent_points_for_discovery(engine, gpx_dir):
    now = datetime.now(timezone.utc)
    for name, days in (("a", 800), ("b", 30)):
        engine.bulk_ingest([write_gpx(gpx_dir / f"{name}.gpx", [(LAT, LON), (LAT, LON + 0.01)], time=(now - timedelta(days=days)).strftime("%Y-%m-%dT08:00:00Z"))])
    assert len(engine.recent_points(1)) == 2 and len(engine.recent_points(5)) == 4
