import pytest

from app import garmin_sync
from app.garmin_sync import GarminSync, _points_to_gpx_bytes, _tcx_to_points
from app.gpx_utils import parse_gpx_segments, read_activity
from app.jobs import JobCancelled, JobManager

TCX = b"""<?xml version="1.0"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
  <Activities><Activity><Lap><Track>
    <Trackpoint><Position><LatitudeDegrees>48.1</LatitudeDegrees><LongitudeDegrees>2.1</LongitudeDegrees></Position></Trackpoint>
    <Trackpoint><HeartRateBpm><Value>120</Value></HeartRateBpm></Trackpoint>
    <Trackpoint><Position><LatitudeDegrees>48.2</LatitudeDegrees><LongitudeDegrees>2.2</LongitudeDegrees></Position></Trackpoint>
  </Track></Lap></Activity></Activities>
</TrainingCenterDatabase>"""

GPX = b'<?xml version="1.0"?><gpx version="1.1"><trk><trkseg><trkpt lat="1" lon="2"></trkpt></trkseg></trk></gpx>'


def test_tcx_to_points_ignores_trackpoints_without_position():
    assert _tcx_to_points(TCX) == [(48.1, 2.1), (48.2, 2.2)]


def test_points_to_gpx_roundtrip(tmp_path):
    p = tmp_path / "a.gpx"
    p.write_bytes(_points_to_gpx_bytes([(48.1, 2.1), (48.2, 2.2)], name="a & <b>"))
    assert parse_gpx_segments(str(p))[0] == [[(48.1, 2.1), (48.2, 2.2)]]


class FakeClient:
    def __init__(self, n):
        self.acts = [{"activityId": i, "startTimeGMT": "2099-01-01 00:00:00"} for i in range(n)]

    def get_activities(self, start, limit):
        return self.acts[start:start + limit]

    def download_activity(self, act_id, dl_fmt):
        return GPX


def test_sync_batches_and_releases_claims(tmp_path):
    s = GarminSync(tmp_path / "gpx")
    seen = []

    def on_batch(paths):
        assert all(s.is_claimed(p) for p in paths)  # réservés tant que le lot n'est pas ingéré
        seen.append(len(paths))

    paths = s.sync(FakeClient(5), on_batch=on_batch, ingest_batch_size=2)
    assert len(paths) == 5 and seen == [2, 2, 1]
    assert not any(s.is_claimed(p) for p in paths)
    assert not list((tmp_path / "gpx").glob("*.part"))


def test_sync_flushes_downloaded_files_on_error(tmp_path):
    # 2 pages d'activités : la 1re passe, la 2e échoue -> les 50 fichiers déjà
    # téléchargés doivent quand même être transmis au lot
    client = FakeClient(60)
    original = client.get_activities

    def flaky(start, limit):
        if start > 0:
            raise ConnectionError("boom")
        return original(start, limit)

    client.get_activities = flaky
    s = GarminSync(tmp_path / "gpx")
    batches = []
    try:
        s.sync(client, on_batch=lambda p: batches.append(len(p)), ingest_batch_size=0)
    except ConnectionError:
        pass
    assert batches == [50]
    assert len(s.downloaded) == 50


def test_sync_reports_progress_and_can_be_cancelled(tmp_path):
    jobs = JobManager(lanes=("garmin",))
    s = GarminSync(tmp_path / "gpx")
    seen = {}

    def run(job):
        def on_batch(paths):
            seen["batch"] = len(paths)
            job.cancel_requested or jobs.cancel(job.id)  # annule après le 1er lot

        return s.sync(FakeClient(10), on_batch=on_batch, ingest_batch_size=3, progress=job)

    job, _ = jobs.submit("garmin", "test", run, lane="garmin")
    assert job.wait(10)
    assert job.status == "cancelled"
    assert seen["batch"] == 3
    assert len(s.downloaded) < 10
    phase = job.to_dict()["phases"][0]
    assert phase["name"] == "Téléchargement des activités" and phase["done"] == len(s.downloaded)


def test_cancelled_is_not_swallowed_by_per_activity_errors():
    assert not issubclass(JobCancelled, Exception)


# ---------- historique incomplet : jamais considéré comme acquis ----------

def _files(tmp_path):
    return len(list((tmp_path / "gpx").glob("*.gpx")))


def test_interrupted_first_sync_is_completed_later(tmp_path):
    state = tmp_path / "db" / "garmin_sync.json"
    client = FakeClient(300)
    original = client.get_activities

    def flaky(start, limit):
        if start >= 100:
            raise ConnectionError("429")
        return original(start, limit)

    client.get_activities = flaky
    with pytest.raises(ConnectionError):
        GarminSync(tmp_path / "gpx", state).sync(client)
    assert _files(tmp_path) == 100
    client.get_activities = original
    # nouvelle instance : l'état survit à un redémarrage
    assert len(GarminSync(tmp_path / "gpx", state).sync(client)) == 200
    assert _files(tmp_path) == 300


def test_failed_download_is_retried_then_only_daily(tmp_path, monkeypatch):
    client = FakeClient(100)
    calls = []

    def download(act_id, dl_fmt):
        calls.append(act_id)
        if act_id == 60:
            raise ConnectionError("500")
        return GPX

    client.download_activity = download
    s = GarminSync(tmp_path / "gpx", tmp_path / "s.json")
    assert len(s.sync(client)) == 99
    for _ in range(garmin_sync.MAX_ATTEMPTS + 3):
        s.sync(client)
    assert calls.count(60) == garmin_sync.MAX_ATTEMPTS
    client.download_activity = lambda act_id, dl_fmt: GPX
    assert s.sync(client) == []
    now = garmin_sync.time.time()
    monkeypatch.setattr(garmin_sync.time, "time", lambda: now + 25 * 3600)
    assert len(s.sync(client)) == 1 and _files(tmp_path) == 100 and not s.state.failed


def test_complete_history_only_reads_the_first_page(tmp_path):
    client = FakeClient(200)
    s = GarminSync(tmp_path / "gpx", tmp_path / "s.json")
    s.sync(client)
    pages = []
    original = client.get_activities
    client.get_activities = lambda start, limit: pages.append(start) or original(start, limit)
    assert s.sync(client) == [] and pages == [0]


def test_longer_lookback_fetches_older_activities(tmp_path):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    client = FakeClient(100)
    for i, a in enumerate(client.acts):
        a["startTimeGMT"] = (now - timedelta(days=i * 10)).strftime("%Y-%m-%d %H:%M:%S")
    s = GarminSync(tmp_path / "gpx", tmp_path / "s.json")
    s.sync(client, lookback_days=365)
    assert _files(tmp_path) < 40
    s.sync(client, lookback_days=5000)
    assert _files(tmp_path) == 100


def test_tcx_fallback_keeps_the_sport(tmp_path):
    client = FakeClient(1)
    client.acts[0]["activityType"] = {"typeKey": "trail_running"}
    client.download_activity = lambda act_id, dl_fmt: TCX if "TCX" in str(dl_fmt) else b"<?xml version='1.0'?><gpx/>"
    path, = GarminSync(tmp_path / "gpx").sync(client, lookback_days=99999)
    assert read_activity(str(path)).sport == "trail"
