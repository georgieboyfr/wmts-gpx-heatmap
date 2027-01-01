import io
import os
import time
import urllib.error
import urllib.request

import numpy as np
import pytest

from app import gpsart, osm, vectiles
from app.jobs import NULL_PROGRESS, JobCancelled

from .streets import T, FakeTiles, line, tile
from .test_gpsart import LAT, LON, grid

BOX = (LAT - 0.008, LON - 0.008, LAT + 0.008, LON + 0.008)


def network(*lines):
    seg, level, ends, weight, _ = vectiles.parse(tile(*lines), 0, 0)
    return (*gpsart.planarize(seg, level, ends, vectiles.TOUCH), weight)


def degrees(nodes, edges):
    return sorted(np.bincount(edges.ravel(), minlength=len(nodes)).tolist())


def test_streets_meet_where_they_cross():
    a, b = line([(0, 500), (1000, 500)], **{"class": "minor"}), [(500, 0), (500, 1000)]
    nodes, edges, _, _ = network(a, line(b, **{"class": "path", "subclass": "footway"}))
    assert len(nodes) == 5 and degrees(nodes, edges) == [1, 1, 1, 1, 4]
    # en T, avec l'arrondi des tuiles
    nodes, edges, _, _ = network(a, line([(500, 502), (500, 1000)], **{"class": "minor"}))
    assert degrees(nodes, edges) == [1, 1, 1, 3]
    # un pont passe au-dessus…
    nodes, edges, _, _ = network(a, line(b, **{"class": "minor", "brunnel": "bridge", "layer": 1}))
    assert len(nodes) == 4 and len(edges) == 2
    # … et rejoint la rue par ses bouts
    nodes, edges, _, _ = network(a, line([(500, 500), (500, 1000)], **{"class": "minor", "brunnel": "bridge"}))
    assert degrees(nodes, edges) == [1, 1, 1, 3]
    # deux ponts superposés
    up, low = ({"class": "minor", "brunnel": "bridge", "layer": n} for n in (2, 1))
    assert len(network(line([(0, 500), (1000, 500)], **up), line(b, **low))[1]) == 2


def test_only_walkable_ways_are_kept():
    at = [(10, 10), (900, 10)]
    for props in ({"class": "motorway"}, {"class": "trunk"}, {"class": "rail", "subclass": "rail"}, {"class": "ferry"},
                  {"class": "minor_construction"}, {"class": "minor", "access": "no"}, {"class": "path", "subclass": "path", "foot": "no"}):
        assert len(vectiles.parse(tile(line(at, **props)), 0, 0)[0]) == 0, props
    for props, weight in (({"class": "minor"}, 1), ({"class": "path", "subclass": "steps"}, 1.35), ({"class": "track"}, 1.05),
                          ({"class": "service", "service": "parking_aisle"}, 1.375), ({"class": "path", "subclass": "cycleway"}, 1)):
        assert vectiles.parse(tile(line(at, **props)), 0, 0)[3] == pytest.approx([weight]), props
    assert len(vectiles.parse(tile(line(at, **{"class": "minor"}), layer="water"), 0, 0)[0]) == 0
    for props, kind in (({"class": "minor"}, osm.STREET), ({"class": "track"}, osm.TRAIL), ({"class": "track", "surface": "paved"}, osm.MINOR),
                        ({"class": "path", "subclass": "path"}, osm.TRAIL), ({"class": "path", "subclass": "footway"}, osm.MINOR), ({"class": "service"}, osm.MINOR)):
        assert vectiles.parse(tile(line(at, **props)), 0, 0)[4].tolist() == [kind], props
    square = line([(0, 0), (100, 0), (100, 100), (0, 100)], polygon=True, **{"class": "path", "subclass": "pedestrian"})
    assert len(vectiles.parse(tile(square), 0, 0)[0]) == 4  # on fait le tour d'une place
    assert len(vectiles.parse(b"", 0, 0)[0]) == 0


def test_tiles_are_cut_at_their_edge():
    seg, _, ends, *_ = vectiles.parse(tile(line([(4000, 50), (4160, 50)], **{"class": "minor"}), line([(4100, 0), (4100, 90)], **{"class": "minor"})), 3, 5)
    assert seg.tolist() == [[3 * T + 4000, 5 * T + 50, 4 * T, 5 * T + 50]] and ends.tolist() == [3]


def test_area_is_joined_cached_and_survives_an_outage(tmp_path, monkeypatch):
    tiles = FakeTiles(grid())
    monkeypatch.setattr(vectiles.VectorPaths, "_get", staticmethod(tiles))
    paths = vectiles.VectorPaths(tmp_path, gpsart.planarize)
    job = gpsart.RouteJob("x")
    lat, lon, edges, weight, _ = paths.load(*BOX, job)
    count = len(tiles.urls) - 1
    assert count >= 2 and job.done == job.total == count
    inner = (np.abs(lat - LAT) < 0.007) & (np.abs(lon - LON) < 0.007)
    degree = np.bincount(edges.ravel(), minlength=len(lat))
    # chaque carrefour a ses quatre rues ; les seuls autres points sont les bords de tuile
    assert set(degree[inner]) <= {2, 4} and (degree[inner] == 4).sum() == pytest.approx((1.4 * 1111.3 / 90) * (1.4 * 785 / 90), rel=0.2)
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    assert connected_components(coo_matrix((np.ones(len(edges)), edges.T), (len(lat),) * 2), False)[0] == 1
    assert len(weight) == len(edges)

    paths.load(*BOX, NULL_PROGRESS)
    assert len(tiles.urls) == count + 1  # tout vient du disque
    tiles.data = osm.OsmError("occupé")
    for f in tmp_path.glob("*.npz"):
        os.utime(f, (1, 1))
    assert len(paths.load(*BOX, NULL_PROGRESS)[2]) == len(edges)
    with pytest.raises(osm.OsmError):
        paths.load(10, 10, 10.01, 10.01, NULL_PROGRESS)
    with pytest.raises(osm.AreaTooLarge):
        paths.load(10, 10, 12, 12, NULL_PROGRESS)


def test_silent_service_gives_up(tmp_path, monkeypatch):
    calls = []

    def down(request, timeout):
        calls.append(timeout)
        raise urllib.error.URLError("timed out")
    monkeypatch.setattr(urllib.request, "urlopen", down)
    monkeypatch.setattr(vectiles.time, "sleep", lambda s: None)
    with pytest.raises(osm.OsmError):
        vectiles.VectorPaths(tmp_path, gpsart.planarize).load(*BOX, NULL_PROGRESS)
    assert sum(calls) < 60
    # annulée : on n'insiste pas
    job = gpsart.RouteJob("x")
    job.cancel()
    with pytest.raises(JobCancelled):
        vectiles.VectorPaths._get("http://x", job)
    assert len(calls) == vectiles.TRIES


def test_slow_service_gives_up(tmp_path, monkeypatch):
    tiles = FakeTiles(grid())
    monkeypatch.setattr(vectiles.VectorPaths, "_get", staticmethod(tiles))
    monkeypatch.setattr(vectiles, "LIMIT_S", -1)
    with pytest.raises(osm.OsmError, match="lent"):
        vectiles.VectorPaths(tmp_path, gpsart.planarize).load(*BOX, NULL_PROGRESS)


def test_bad_answers_are_refused(tmp_path, monkeypatch):
    class Answer(io.BytesIO):
        headers = {}
    paths = vectiles.VectorPaths(tmp_path, gpsart.planarize)
    for body in (b"<html>", b"{}", b'{"tiles": ["file:///{z}/{x}/{y}"]}'):
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, _b=body, **k: Answer(_b))
        with pytest.raises(osm.OsmError):
            paths.load(*BOX, NULL_PROGRESS)
    monkeypatch.setattr(paths, "_template", lambda p: "http://x/{z}/{x}/{y}")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Answer(b"<html>nope</html>"))
    with pytest.raises(osm.OsmError):
        paths.load(*BOX, NULL_PROGRESS)
    assert not list(tmp_path.glob("*.npz"))


def test_cancelled_search_does_not_block_the_next(tmp_path):
    finder = gpsart.RouteFinder(tmp_path, (), 1)
    assert isinstance(finder.paths, vectiles.VectorPaths)
    release = []

    def stuck(paths, threads, progress, state):
        while not release:
            time.sleep(0.01)
        return {}
    first = finder.submit("a", find=stuck)
    assert finder.submit("b", find=stuck) is None
    first.cancel()
    assert finder.submit("b", find=stuck) is not None
    release.append(1)


def test_missing_tiles_are_asked_again(tmp_path, monkeypatch):
    paths = vectiles.VectorPaths(tmp_path, gpsart.planarize)
    tiles = FakeTiles(grid())
    monkeypatch.setattr(paths, "_get", lambda url, p: tiles(url, p) if url == vectiles.DEFAULT_URL else b"")
    assert len(paths.load(*BOX, NULL_PROGRESS)[2]) == 0
    monkeypatch.setattr(paths, "_get", tiles)
    assert len(paths.load(*BOX, NULL_PROGRESS)[2]) > 100
