"""Sports, nouveaux chemins, doublons, reprise après un arrêt et tuiles @2x."""
import io
import os

import mercantile
import numpy as np
import pytest
from PIL import Image

from app import heatmap
from app.gpx_utils import read_activity
from app.heatmap import HeatmapEngine, current_year
from app.sports import classify

from .conftest import make_config, write_gpx

LAT = 48.85
YEAR = current_year()
TILE = mercantile.tile(2.005, LAT, 14)
OTHER = mercantile.tile(2.205, LAT, 14)
A = [(LAT, 2.0), (LAT, 2.01)]
B = [(LAT, 2.2), (LAT, 2.21)]


def tiles(engine):
    return {p.relative_to(engine.tiles_dir): p.read_bytes() for p in engine.tiles_dir.rglob("*.png")}


@pytest.mark.parametrize("value, sport", [
    ("running", "run"), ("trail_running", "trail"), ("Trail Run", "trail"), ("treadmill_running", "run"),
    ("mountain_biking", "ride"), ("gravel_cycling", "ride"), ("VirtualRide", "ride"), ("1", "ride"), ("9", "run"),
    ("hiking", "hike"), ("walking", "hike"), ("cross_country_skiing_ws", "snow"), ("snowshoeing", "snow"),
    ("open_water_swimming", "water"), ("rowing", "water"), ("yoga", ""), (None, ""), ("", "")])
def test_classify(value, sport):
    assert classify(value) == sport


def test_each_sport_has_its_own_layer(engine, gpx_dir):
    engine.bulk_ingest([write_gpx(gpx_dir / "a.gpx", A, time="2024-05-01T08:00:00Z", sport="trail_running"),
                        write_gpx(gpx_dir / "b.gpx", B, time="2024-05-02T08:00:00Z", sport="cycling")])
    assert engine.layer_keys() == [2024, "foot", "trail", "ride"]
    assert engine.get_tile_path(14, TILE.x, TILE.y, "trail") and not engine.get_tile_path(14, TILE.x, TILE.y, "ride")
    assert engine.get_tile_path(14, OTHER.x, OTHER.y, "ride")
    assert engine.sport_stats() == {"trail": 1, "ride": 1}
    before = tiles(engine)
    engine.rerender_all()
    assert tiles(engine) == before  # l'import incrémental donne la même chose qu'un recalcul complet
    (gpx_dir / "b.gpx").unlink()
    engine.sync_folder(gpx_dir)
    engine.rerender_all()
    assert not (engine.tiles_dir / "sports" / "ride").exists()


# ---------- nouveaux chemins ----------

def line(lat, lon0, lon1, n=30):
    return [(lat, lon0 + (lon1 - lon0) * i / n) for i in range(n + 1)]


def test_new_paths_only_shows_what_was_never_covered(engine, gpx_dir):
    old = line(LAT, 2.0, 2.024)
    # même route décalée de ~8 m (erreur GPS), puis prolongée au-delà
    new = [(lat + 0.00007, lon) for lat, lon in line(LAT, 2.0, 2.06, 90)]
    engine.bulk_ingest([write_gpx(gpx_dir / "old.gpx", old, time="2020-05-01T08:00:00Z"),
                        write_gpx(gpx_dir / "new.gpx", new, time=f"{YEAR}-01-02T08:00:00Z")])
    pts = engine._layer_points(engine.visible_points(), "new")
    assert pts.lon.min() / 1e6 == pytest.approx(2.024, abs=0.001)
    assert pts.lon.max() / 1e6 == pytest.approx(2.06, abs=0.0005)
    known, fresh = mercantile.tile(2.01, LAT, 14), mercantile.tile(2.05, LAT, 14)
    assert engine.get_tile_path(14, fresh.x, fresh.y, "new")
    assert not engine.get_tile_path(14, known.x, known.y, "new")


def test_new_paths_shrink_when_an_older_track_arrives(engine, gpx_dir):
    engine.bulk_ingest([write_gpx(gpx_dir / "new.gpx", A, time=f"{YEAR}-01-02T08:00:00Z")])
    assert engine.get_tile_path(14, TILE.x, TILE.y, "new")
    engine.bulk_ingest([write_gpx(gpx_dir / "old.gpx", A, time="2020-05-01T08:00:00Z")])
    assert not engine.get_tile_path(14, TILE.x, TILE.y, "new")
    assert engine.get_tile_path(14, TILE.x, TILE.y, YEAR)


def test_new_paths_do_not_depend_on_chunking(monkeypatch):
    from app import novelty
    rng = np.random.default_rng(1)
    seg = np.repeat(np.arange(8), 50).astype(np.int32)
    lat = (48.85e6 + np.cumsum(rng.integers(-400, 400, 400))).astype(np.int32)
    lon = (2.0e6 + np.cumsum(rng.integers(-400, 400, 400))).astype(np.int32)
    whole = novelty.new_paths(seg, lat, lon, seg >= 5)
    monkeypatch.setattr(novelty, "CHUNK", 7)
    cut = novelty.new_paths(seg, lat, lon, seg >= 5)
    assert len(whole[0]) and all(np.array_equal(a, b) for a, b in zip(whole, cut))


# ---------- doublons ----------

T0 = "2024-05-01T08:00:00Z"


def test_same_activity_from_two_sources_counts_once(engine, gpx_dir):
    a = write_gpx(gpx_dir / "garmin_1.gpx", A, time=T0)
    engine.bulk_ingest([a])
    alone = tiles(engine)
    b = write_gpx(gpx_dir / "strava.gpx", [(LAT, 2.00002), (LAT, 2.01)], time="2024-05-01T08:00:04Z")
    engine.sync_folder(gpx_dir)
    assert tiles(engine) == alone and engine.stats()["files_duplicate"] == 1
    item, = engine.list_files(status="duplicate")["items"]
    assert item["name"] == "strava.gpx" and item["duplicate_of"] == "garmin_1.gpx"
    assert engine.sync_folder(gpx_dir) == {"imported": 0, "removed": 0}  # pas relu à chaque passage
    # l'original disparaît : son double prend sa place
    a.unlink()
    engine.sync_folder(gpx_dir)
    assert engine.stats()["files_duplicate"] == 0 and engine.stats()["files_ok"] == 1
    assert engine.get_tile_path(14, TILE.x, TILE.y)
    b.unlink()
    engine.sync_folder(gpx_dir)
    assert not tiles(engine)


@pytest.mark.parametrize("points, time", [
    (A, "2024-05-02T08:00:00Z"),  # même parcours un autre jour
    ([(LAT, 2.0), (LAT, 2.02)], T0),  # deux fois plus long
    ([(LAT + 0.01, 2.0), (LAT + 0.01, 2.01)], T0),  # ailleurs
    (A, None)])  # non daté : impossible à dire
def test_different_activities_are_kept(engine, gpx_dir, points, time):
    engine.bulk_ingest([write_gpx(gpx_dir / "a.gpx", A, time=T0), write_gpx(gpx_dir / "b.gpx", points, time=time)])
    assert engine.stats()["files_ok"] == 2


def test_duplicates_can_be_kept(tmp_path, gpx_dir):
    engine = HeatmapEngine({**make_config(tmp_path), "ingest": {"skip_duplicates": False}})
    engine.bulk_ingest([write_gpx(gpx_dir / f"{n}.gpx", A, time=T0) for n in "ab"])
    assert engine.stats()["files_ok"] == 2
    engine.close()


def test_upgrade_reads_sports_and_drops_duplicates(tmp_path, gpx_dir):
    config = {**make_config(tmp_path), "ingest": {"skip_duplicates": False}}
    old = HeatmapEngine(config)
    old.bulk_ingest([write_gpx(gpx_dir / f"{n}.gpx", A, time=f"{YEAR}-01-02T08:00:00Z", sport="running") for n in "ab"])
    # base laissée par la 1.1.0 : ni sport ni mesures
    old.conn.execute("UPDATE ingested_files SET sport=NULL, start_ts=NULL, length_m=NULL, start_lat=NULL")
    old.conn.commit()
    old.close()
    engine = HeatmapEngine(make_config(tmp_path))
    assert engine.needs_backfill() and engine.backfill_activities() == 2 and not engine.needs_backfill()
    assert engine.stats()["files_duplicate"] == 1 and engine.point_count == 2
    after = tiles(engine)
    assert {k.parts[0] for k in after} >= {"sports", "new", "years"}
    engine.rerender_all()
    assert tiles(engine) == after
    engine.close()
    reopened = HeatmapEngine(make_config(tmp_path))  # le doublon reste écarté après un redémarrage
    assert reopened.point_count == 2 and not reopened.needs_backfill()
    reopened.close()


# ---------- arrêt au milieu d'un calcul ----------

def test_tiles_of_an_interrupted_import_are_finished_later(tmp_path, gpx_dir, monkeypatch):
    engine = HeatmapEngine(make_config(tmp_path))
    write_gpx(gpx_dir / "a.gpx", A, time=T0, sport="running")
    render = heatmap._render_tile_group

    def stop(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(heatmap, "_render_tile_group", stop)
    with pytest.raises(KeyboardInterrupt):
        engine.sync_folder(gpx_dir)
    engine.close()
    monkeypatch.setattr(heatmap, "_render_tile_group", render)
    engine = HeatmapEngine(make_config(tmp_path))
    assert not tiles(engine)
    assert engine.sync_folder(gpx_dir)["imported"] == 0
    after = tiles(engine)
    assert engine.get_tile_path(14, TILE.x, TILE.y, "run")
    engine.rerender_all()
    assert tiles(engine) == after
    assert engine.conn.execute("SELECT COUNT(*) FROM pending_tiles").fetchone() == (0,)
    engine.close()


def test_interrupted_full_rerender_is_remembered(tmp_path, gpx_dir, monkeypatch):
    engine = HeatmapEngine(make_config(tmp_path))
    engine.bulk_ingest([write_gpx(gpx_dir / "a.gpx", A, time=T0)])
    render = heatmap._render_tile_group
    monkeypatch.setattr(heatmap, "_render_tile_group", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        engine.rerender_all()
    engine.close()
    engine = HeatmapEngine(make_config(tmp_path))
    assert engine.pending_rerender.layers is None
    monkeypatch.setattr(heatmap, "_render_tile_group", render)
    engine.rerender_all()
    assert engine.pending_rerender.layers == [] and not engine.pending_rerender.path.exists()
    engine.close()


# ---------- tuiles @2x ----------

def test_hd_tile_is_a_sharper_twin_and_follows_its_tile(engine, gpx_dir):
    engine.bulk_ingest([write_gpx(gpx_dir / "a.gpx", A, time=T0)])
    path = engine.hd_tile(14, TILE.x, TILE.y)
    img = Image.open(path)
    assert img.size == (512, 512)
    small = np.asarray(Image.open(engine.get_tile_path(14, TILE.x, TILE.y)).convert("RGBA"))[..., 3].astype(float)
    reduced = np.asarray(img.convert("RGBA"))[..., 3].reshape(256, 2, 256, 2).mean(axis=(1, 3))
    assert abs(small - reduced).mean() < 3 and abs(small.max() - reduced.max()) < 25
    first = path.read_bytes()
    stamp = os.stat(path).st_ino
    assert os.stat(engine.hd_tile(14, TILE.x, TILE.y)).st_ino == stamp  # gardée, pas recalculée
    engine.bulk_ingest([write_gpx(gpx_dir / "b.gpx", [(LAT - 0.001, 2.0), (LAT - 0.001, 2.01)], time="2024-06-01T08:00:00Z")])
    assert engine.hd_tile(14, TILE.x, TILE.y).read_bytes() != first
    assert engine.hd_tile(14, 0, 0) is None and engine.hd_tile(3, 0, 0) is None
    count = engine.tile_count(max_age=0)
    assert count == len([p for p in tiles(engine) if p.parts[0] != "hd"])
    engine.rerender_all()
    assert not (engine.tiles_dir / "hd").exists()


def test_hd_tile_of_a_layer_uses_its_points_and_gradient(engine, gpx_dir):
    engine.bulk_ingest([write_gpx(gpx_dir / "a.gpx", A, time="2023-05-01T08:00:00Z"),
                        write_gpx(gpx_dir / "b.gpx", B, time=T0)])
    engine.set_year_gradients({"2023": "fire"})
    engine.rerender_all(layers=[2023], include_global=False)
    px = np.asarray(Image.open(io.BytesIO(engine.hd_tile(14, TILE.x, TILE.y, 2023).read_bytes())).convert("RGBA"))
    r, _, b, _ = px.reshape(-1, 4)[px[..., 3].argmax()]
    assert r > b
    assert engine.hd_tile(14, OTHER.x, OTHER.y, 2023) is None


def test_activity_description(tmp_path):
    a = read_activity(str(write_gpx(tmp_path / "a.gpx", A, time=T0, sport="hiking")))
    assert (a.year, a.sport, a.start) == (2024, "hike", A[0])
    assert a.length_m == pytest.approx(732, abs=5)


# ---------- sports à pied réunis ----------

def test_foot_layer_adds_up_every_sport_on_foot(tmp_path, gpx_dir):
    sports = {"a": "running", "b": "trail_running", "c": "hiking", "d": "cycling"}
    files = [write_gpx(gpx_dir / f"{n}.gpx", A, time=f"2024-05-0{i}T08:00:00Z", sport=s)
             for i, (n, s) in enumerate(sports.items(), 1)]
    engine = HeatmapEngine(make_config(tmp_path))
    engine.bulk_ingest(files)
    only_foot = HeatmapEngine(make_config(tmp_path / "x"))
    only_foot.bulk_ingest(files[:3])
    foot = engine.get_tile_path(14, TILE.x, TILE.y, "foot").read_bytes()
    assert foot == only_foot.get_tile_path(14, TILE.x, TILE.y).read_bytes()  # trois passages, sans le vélo
    assert foot != engine.get_tile_path(14, TILE.x, TILE.y, "run").read_bytes()
    before = tiles(engine)
    engine.rerender_all()
    assert tiles(engine) == before
    only_foot.close()
    engine.close()


def test_foot_layer_is_computed_after_an_upgrade(tmp_path, gpx_dir):
    import shutil
    engine = HeatmapEngine(make_config(tmp_path))
    assert engine.missing_groups() == []
    engine.bulk_ingest([write_gpx(gpx_dir / "a.gpx", A, time=T0, sport="hiking")])
    before = tiles(engine)
    assert engine.missing_groups() == []
    shutil.rmtree(engine.layer_dir("foot"))  # base laissée par la 1.2.0
    assert engine.missing_groups() == ["foot"]
    engine.rerender_all(layers=["foot"], include_global=False)
    assert tiles(engine) == before and engine.missing_groups() == []
    engine.close()


# ---------- animation et ouverture de la carte ----------

def decode(track):
    p = np.array(track["p"]).reshape(-1, 2)
    return np.cumsum(p, axis=0) / 1e5


def test_timeline_is_ordered_and_follows_zones(tmp_path, gpx_dir):
    from app import privacy
    engine = HeatmapEngine(make_config(tmp_path))
    engine.bulk_ingest([write_gpx(gpx_dir / "b.gpx", B, time="2024-12-31T08:00:00Z", sport="cycling"),
                        write_gpx(gpx_dir / "a.gpx", A, time="2024-02-01T08:00:00Z", sport="running"),
                        write_gpx(gpx_dir / "c.gpx", A, time="2023-02-01T08:00:00Z")])
    line_ = engine.timeline(2024)
    assert line_["days"] == 366 and [(t["d"], t["s"]) for t in line_["tracks"]] == [(32, "run"), (366, "ride")]
    assert np.allclose(decode(line_["tracks"][0]), A, atol=1e-5)
    engine.set_zones(privacy.validate_zones([{"lat": LAT, "lon": 2.0, "radius_m": 300}]))
    assert decode(engine.timeline(2024)["tracks"][0])[:, 1].min() > 2.004
    engine.close()
    reopened = HeatmapEngine(make_config(tmp_path))  # les jours sont relus de la base
    assert reopened.timeline(2024) == line_
    reopened.close()


def test_home_is_the_busiest_area_and_stays_coarse(engine, gpx_dir):
    assert engine.home() is None
    engine.bulk_ingest([write_gpx(gpx_dir / "a.gpx", line(LAT, 2.0, 2.01, 40) + line(LAT + 0.01, 2.0, 2.01, 2), time=T0),
                        write_gpx(gpx_dir / "far.gpx", [(40.1, -3.2), (40.1, -3.1)], time="2024-06-01T08:00:00Z")])
    assert engine.home() == [48.75, 2.25]
