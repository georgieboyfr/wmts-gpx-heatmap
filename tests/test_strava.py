import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mercantile
import numpy as np
import pytest
from PIL import Image

from app import strava
from app.strava import StravaRelay, normalize_url

from .conftest import write_gpx
from .test_main import AUTH, client, main  # noqa: F401


def png(array):
    buf = io.BytesIO()
    Image.fromarray(array).save(buf, "PNG")
    return buf.getvalue()


def heat_tile(size=512):
    """Un chemin fréquenté horizontal au milieu, un passage isolé (sombre) au quart."""
    a = np.zeros((size, size, 4), dtype=np.uint8)
    a[size // 2 - 2:size // 2 + 2] = (255, 150, 30, 255)
    a[size // 4] = (95, 30, 60, 220)
    return a


@pytest.fixture
def proxy():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.seen.append(self.path)
            status, kind, body = self.server.answer
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen, server.answer = [], (200, "image/png", png(heat_tile()))
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def save(client, url):  # noqa: F811
    return client.put("/admin/api/strava", json={"url": url}, headers=AUTH)


def test_url_forms():
    assert normalize_url("  ") == ""
    assert normalize_url("http://nas:9192/") == "http://nas:9192/identified/globalheat/run/hot/{z}/{x}/{y}.png?v=19"
    full = "https://example.org/strava/sport_Run/red/{z}/{x}/{y}.png?v=19&missing=transparent"
    assert normalize_url(full) == full
    for bad in ("nas:9192", "file:///etc/{z}{x}{y}", "http://nas/{z}/{x}.png", "http://nas:abc/{z}/{x}/{y}", "http://a b/{z}/{x}/{y}"):
        with pytest.raises(ValueError):
            normalize_url(bad)


def test_disabled_by_default(client):  # noqa: F811
    assert client.get("/map.json").json()["strava"] == []
    assert client.get("/tiles/strava/12/2074/1409.png").status_code == 404
    assert client.get("/admin/api/strava").status_code == 401


def test_set_from_admin_then_relayed(main, client, proxy):  # noqa: F811
    assert save(client, "nope").status_code == 400
    r = save(client, proxy.url + "/s/{z}/{x}/{y}.png?missing=transparent").json()
    assert r["error"] is None and r["tiles"]["strava"].endswith("/tiles/strava/{z}/{x}/{y}.png")
    assert main.settings.strava_url == r["url"] == main._strava_url()
    assert "strava_url" not in client.get("/admin/api/settings", headers=AUTH).json()["overrides"]
    assert [s["id"] for s in client.get("/map.json").json()["strava"]] == ["strava", "strava-unseen"]

    proxy.seen.clear()
    url = "/tiles/strava/12/2074/1409.png"
    for _ in range(2):  # la seconde vient de la mémoire
        r = client.get(url)
        assert (r.status_code, r.content, r.headers["content-type"]) == (200, proxy.answer[2], "image/png")
    assert proxy.seen == ["/s/12/2074/1409.png?missing=transparent"]
    assert client.get("/tiles/strava/16/0/0.png").status_code == 404
    assert client.get("/tiles/strava/3/8/0.png").status_code == 404

    for i, (answer, expected) in enumerate([((404, "text/plain", b""), 404), ((403, "text/plain", b""), 502),
                                            ((200, "text/html", b"login"), 502)]):
        proxy.answer = answer
        r = client.get(f"/tiles/strava/12/{i}/0.png")
        assert r.status_code == expected and r.headers["cache-control"] == "no-store"
    assert save(client, proxy.url).json()["error"]  # enregistrée malgré l'échec de l'essai

    assert save(client, "").json()["url"] == ""
    assert client.get("/map.json").json()["strava"] == []


def test_environment_default_can_be_disabled(main):  # noqa: F811
    main.ENV_STRAVA_URL = "http://nas/{z}/{x}/{y}"
    assert main._strava_url() == main.ENV_STRAVA_URL
    main.settings.set_strava_url("")
    assert main._strava_url() == ""


def test_map_token_protects_strava_tiles(main, client, proxy):  # noqa: F811
    save(client, proxy.url)
    main.settings.set_map_token("abcdefgh1234")
    for layer in ("strava", "strava-unseen"):
        assert client.get(f"/tiles/{layer}/12/2074/1409.png").status_code == 403
        assert client.get(f"/t/abcdefgh1234/tiles/{layer}/12/2074/1409.png").status_code == 200


@pytest.mark.parametrize("size", [256, 512])
def test_unseen_keeps_popular_paths_away_from_own_tracks(main, client, proxy, tmp_path, size):  # noqa: F811
    proxy.answer = (200, "image/png", png(heat_tile(size)))
    save(client, proxy.url)
    t = mercantile.tile(2.0, 48.85, 14)
    b = mercantile.bounds(t)
    ul = mercantile.xy_bounds(t)
    lat = mercantile.lnglat(*[(ul.left + ul.right) / 2, (ul.top + ul.bottom) / 2]).lat
    half = (b.west + b.east) / 2
    # ses traces : le chemin du milieu, sur la moitié gauche seulement, à ~10 m près
    main.engine.bulk_ingest([write_gpx(tmp_path / "gpx" / "a.gpx", [(lat + 0.0001, b.west - 0.01), (lat + 0.0001, half)])])
    r = client.get(f"/tiles/strava-unseen/14/{t.x}/{t.y}.png")
    assert r.status_code == 200 and "max-age=300" in r.headers["cache-control"]
    alpha = np.asarray(Image.open(io.BytesIO(r.content)))[..., 3]
    row = alpha[size // 2]
    assert not row[:size // 2].any()
    assert row[size // 2 + size // 16:].all()
    assert not alpha[size // 4].any()  # passage isolé
    # hors des zooms des traces : rien
    assert client.get("/tiles/strava-unseen/11/0/0.png").status_code == 404


def test_unseen_drops_crumbs_but_not_at_edges():
    a = np.zeros((512, 512, 4), dtype=np.uint8)
    a[100:104, 100:104] = a[300:302, 0:4] = 255
    out = np.asarray(Image.open(io.BytesIO(strava.unseen(png(a), lambda scale: None))))
    assert not out[90:110, 90:110].any() and out[300, 0].all()
    with pytest.raises(strava.StravaError):
        strava.unseen(b"nope", lambda scale: None)
