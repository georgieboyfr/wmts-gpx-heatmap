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
            z = self.path.split("?")[0].split("/")[-3]
            status, kind, body = self.server.by_zoom.get(z, self.server.answer)
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.by_zoom = {}  # réponses propres à un zoom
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
    assert [s["id"] for s in client.get("/map.json").json()["strava"]] == ["strava", "strava-unseen", "strava-unseen-all"]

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
    for layer in ("strava", "strava-unseen", "strava-unseen-all"):
        assert client.get(f"/tiles/{layer}/12/2074/1409.png").status_code == 403
        assert client.get(f"/t/abcdefgh1234/tiles/{layer}/12/2074/1409.png").status_code == 200


@pytest.mark.parametrize("size", [256, 512])
def test_unseen_keeps_popular_paths_away_from_own_tracks(main, client, proxy, tmp_path, size):  # noqa: F811
    proxy.answer = (200, "image/png", png(heat_tile(size)))
    save(client, proxy.url)
    # vue d'ensemble : seul le chemin du milieu de la tuile (2e ou 3e ligne sur 4) y est fréquenté
    t = mercantile.tile(2.0, 48.85, 14)
    b = mercantile.bounds(t)
    ul = mercantile.xy_bounds(t)
    lat = mercantile.lnglat(*[(ul.left + ul.right) / 2, (ul.top + ul.bottom) / 2]).lat
    whole = np.zeros((size, size, 4), dtype=np.uint8)
    line = (t.y % 4) * size // 4 + size // 8
    whole[line - 2:line + 2] = (255, 220, 120, 255)
    proxy.by_zoom["12"] = (200, "image/png", png(whole))
    half = (b.west + b.east) / 2
    # ses traces : le chemin du milieu, sur la moitié gauche seulement, à ~10 m près
    main.engine.bulk_ingest([write_gpx(tmp_path / "gpx" / "a.gpx", [(lat + 0.0001, b.west - 0.01), (lat + 0.0001, half)])])
    r = client.get(f"/tiles/strava-unseen/14/{t.x}/{t.y}.png")
    assert r.status_code == 200 and "max-age=300" in r.headers["cache-control"]
    alpha = np.asarray(Image.open(io.BytesIO(r.content)))[..., 3]
    assert np.asarray(Image.open(io.BytesIO(r.content)))[size // 2, -1, :3].tolist() == [255, 220, 120]  # couleur de la vue d'ensemble
    row = alpha[size // 2]
    assert not row[:size // 2].any()
    assert row[size // 2 + size // 16:].all()
    assert not alpha[size // 4].any()  # passage isolé
    # hors des zooms des traces : rien
    assert client.get("/tiles/strava-unseen/11/0/0.png").status_code == 404


def test_unseen_drops_crumbs_but_not_at_edges():
    a = np.zeros((512, 512, 4), dtype=np.uint8)
    a[100:102, 100:103] = a[300:302, 0:4] = 255
    out = np.asarray(Image.open(io.BytesIO(strava.unseen(png(a), lambda scale: None))))
    assert not out[90:110, 90:110].any() and out[300, 0].all()
    with pytest.raises(strava.StravaError):
        strava.unseen(b"nope", lambda scale: None)


def test_unseen_from_afar_keeps_neighbouring_streets(main, client, proxy, tmp_path):  # noqa: F811
    # à 60 m de ses traces : inconnu, même là où une rue n'est qu'à quelques pixels de la suivante
    save(client, proxy.url)
    t = mercantile.tile(2.0, 48.85, 12)
    b, ul = mercantile.bounds(t), mercantile.xy_bounds(t)
    lat = mercantile.lnglat((ul.left + ul.right) / 2, (ul.top + ul.bottom) / 2).lat
    main.engine.bulk_ingest([write_gpx(tmp_path / "gpx" / "a.gpx", [(lat - 60 / 111130, b.west - 0.01), (lat - 60 / 111130, b.east + 0.01)])])
    r = client.get(f"/tiles/strava-unseen/12/{t.x}/{t.y}.png")
    alpha = np.asarray(Image.open(io.BytesIO(r.content)))[..., 3]
    assert alpha[256].all() and not alpha[128].any()


def test_moderate_street_stays_visible_up_close():
    # Strava l'assombrit en zoomant : c'est la vue d'ensemble qui dit qu'elle est fréquentée
    near = np.zeros((512, 512, 4), dtype=np.uint8)
    near[254:258] = near[100:104] = (110, 50, 80, 220)
    far = np.zeros((512, 512, 4), dtype=np.uint8)
    far[64:66] = (240, 130, 40, 255)  # milieu de la première ligne de cases
    out = np.asarray(Image.open(io.BytesIO(strava.unseen_detail(png(near), lambda scale: None, png(far), 1, 0, 4))))
    assert out[256, :, 3].all() and not out[100:104, :, 3].any()


def test_same_tile_is_fetched_once(proxy, monkeypatch):
    relay, calls = StravaRelay(proxy.url), []
    fetch = relay._fetch

    def slow(url):
        calls.append(url)
        threading.Event().wait(0.2)
        return fetch(url)
    monkeypatch.setattr(relay, "_fetch", slow)
    threads = [threading.Thread(target=relay.tile, args=(12, 1, 1)) for _ in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(calls) == 1 and not relay._fetching


def test_waiting_requests_share_a_failure(proxy, monkeypatch):
    relay, calls, errors = StravaRelay(proxy.url), [], []

    def down(url):
        calls.append(url)
        threading.Event().wait(0.3)
        raise strava.StravaError("délai dépassé")
    monkeypatch.setattr(relay, "_fetch", down)

    def ask():
        try:
            relay.tile(12, 1, 1)
        except strava.StravaError as e:
            errors.append(str(e))
    threads = [threading.Thread(target=ask) for _ in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(calls) == 1 and errors == ["délai dépassé"] * 6
    with pytest.raises(strava.StravaError):  # une nouvelle demande réessaie
        relay.tile(12, 1, 1)
    assert len(calls) == 2


def test_street_beside_a_boulevard_is_found_up_to_the_crossing():
    near = np.zeros((512, 512, 4), dtype=np.uint8)
    near[:, 250:262] = (255, 230, 150, 255)  # boulevard
    near[300:305] = np.maximum(near[300:305], np.uint8((130, 50, 90, 240)))  # rue moyenne qui le croise
    far = np.zeros((512, 512, 4), dtype=np.uint8)
    far[:, 190:194] = (255, 230, 150, 255)
    far[75] = np.maximum(far[75], np.uint8((150, 50, 90, 240)))

    def alpha(least):
        return np.asarray(Image.open(io.BytesIO(strava.unseen_detail(png(near), lambda scale: None, png(far), 1, 0, 4, least))))[..., 3]
    found = alpha(strava.LEAST)
    assert found[302, :236].all() and found[302, 276:].all()
    assert not found[200, :240].any()
    far[75] = (105, 40, 70, 160)  # rue calme : seulement sur demande
    far[:, 190:194] = (255, 230, 150, 255)
    assert not alpha(strava.LEAST)[302, :200].any()
    assert alpha(strava.LEAST_QUIET)[302, :200].all()


def test_quiet_streets_up_close():
    """Une rue pâle mais large est montrée avec les rues calmes ; pas un passage isolé, ni sans elles."""
    far = np.zeros((512, 512, 4), dtype=np.uint8)
    near = np.zeros((512, 512, 4), dtype=np.uint8)
    for offset, alpha in ((-4, 40), (-3, 70), (-2, 100), (-1, 115), (0, 120), (1, 115), (2, 100), (3, 70), (4, 40)):
        near[200 + offset] = (100, 20, 60, alpha)
    near[400] = (100, 20, 60, 60)
    shown = [np.asarray(Image.open(io.BytesIO(strava.unseen_detail(png(near), lambda scale: None, png(far), 1, 0, 4, least))))[..., 3]
             for least in (strava.LEAST, strava.LEAST_QUIET)]
    assert not shown[0].any()
    assert shown[1][200].all() and not shown[1][380:420].any()


def test_streets_crossing_own_tracks_stay_whole(main, tmp_path):  # noqa: F811
    """Une rue qui croise une trace n'est rognée qu'au carrefour ; celle qui la longe est connue."""
    t = mercantile.tile(2.0, 48.85, 15)
    b = mercantile.bounds(t)
    lat = (b.north + b.south) / 2
    main.engine.bulk_ingest([write_gpx(tmp_path / "gpx" / "a.gpx", [(lat, b.west), (lat, b.east)])])
    near = np.zeros((512, 512, 4), dtype=np.uint8)
    meter = 512 / (40075016.686 * np.cos(np.radians(lat)) / 2 ** 15)
    beside = 256 - round(24 * meter)  # parallèle, à 24 m
    near[beside - 2:beside + 3] = near[:, 298:303] = (255, 150, 30, 255)
    far = np.full((512, 512, 4), (255, 150, 30, 255), dtype=np.uint8)
    out = np.asarray(Image.open(io.BytesIO(strava.unseen_detail(
        png(near), lambda scale: main.engine.near_tracks(15, t.x, t.y, scale, strava.UNSEEN_RADIUS_M, True), png(far), 1, 1, 8))))[..., 3]
    assert not out[beside, :280].any() and not out[beside, 320:].any()
    across = out[:, 300] > 0
    assert across[:256 - round(18 * meter)].mean() > 0.9 and across[256 + round(18 * meter):].all()
    assert not across[256 - round(10 * meter):256 + round(10 * meter)].any()
