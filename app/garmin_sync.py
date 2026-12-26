"""
Synchronisation Garmin Connect -> dossier GPX surveillé.

Utilise la librairie non-officielle "garminconnect" (cyberjunky), qui reproduit
le flux d'authentification de l'appli mobile Garmin Connect. Ce n'est PAS une
API publique sanctionnée par Garmin : ça peut casser si Garmin change son flux
d'auth, et l'usage automatisé est à tes risques vis-à-vis de leurs CGU (usage
personnel, comparable à d'autres outils d'auto-hébergement type GarminDB -
largement utilisé par la communauté, mais bon à savoir).

La connexion au compte (code MFA compris) se fait depuis l'admin, voir
garmin_account.py.
"""
import io
import json
import logging
import os
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape

from .gpx_utils import normalize_path
from .jobs import NULL_PROGRESS

log = logging.getLogger("garmin_sync")


def _strip_ns(tag: str) -> str:
    return tag.split("}")[-1] if "}" in tag else tag


def _tcx_to_points(data: bytes):
    """Extrait les (lat, lon) d'un export TCX (structure Trackpoint/Position/
    LatitudeDegrees-LongitudeDegrees). Ignore les namespaces XML."""
    points = []
    root = ET.fromstring(data)
    for elem in root.iter():
        if _strip_ns(elem.tag) != "Trackpoint":
            continue
        lat = lon = None
        for child in elem:
            if _strip_ns(child.tag) != "Position":
                continue
            for pchild in child:
                ptag = _strip_ns(pchild.tag)
                if ptag == "LatitudeDegrees":
                    lat = float(pchild.text)
                elif ptag == "LongitudeDegrees":
                    lon = float(pchild.text)
        if lat is not None and lon is not None:
            points.append((lat, lon))
    return points


def _points_to_gpx_bytes(points, name: str, start=None, sport=None) -> bytes:
    """GPX minimal ; `start` (datetime UTC de l'activité) est écrit dans les métadonnées
    pour que l'activité soit rangée dans la bonne couche annuelle, et `sport` (type Garmin) dans la trace."""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="wmts-gpx-heatmap-garmin-fallback-tcx">',
    ]
    if start is not None:
        lines.append(f"<metadata><time>{start.strftime('%Y-%m-%dT%H:%M:%SZ')}</time></metadata>")
    kind = f"<type>{escape(sport)}</type>" if sport else ""
    lines.append(f"<trk><name>{escape(name)}</name>{kind}<trkseg>")
    for lat, lon in points:
        lines.append(f'<trkpt lat="{lat:.7f}" lon="{lon:.7f}"></trkpt>')
    lines.append("</trkseg></trk></gpx>")
    return "\n".join(lines).encode("utf-8")


DOWNLOAD_PHASE = "Téléchargement des activités"
MAX_ATTEMPTS = 10  # au-delà, une activité que Garmin refuse de livrer n'est redemandée qu'une fois par jour


def _start_time(act):
    try:
        return datetime.strptime(act.get("startTimeGMT") or "", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class SyncState:
    """Ce que les syncs précédentes ont réellement couvert, gardé sur disque.

    covered_since : tout l'historique depuis cette date a été parcouru jusqu'au bout. Vide
    dès qu'une activité inconnue est trouvée, remis en fin de parcours : une sync
    interrompue ne laisse donc jamais croire que la suite est déjà là.
    failed : activités dont le téléchargement a échoué, à redemander."""

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.covered_since, self.failed = None, {}
        if self.path and self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.covered_since = data.get("covered_since")
                self.failed = dict(data.get("failed") or {})
            except (ValueError, OSError, AttributeError, TypeError):
                log.warning("État de la sync Garmin illisible : l'historique sera reparcouru en entier")

    def save(self):
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"covered_since": self.covered_since, "failed": self.failed}), encoding="utf-8")
        os.replace(tmp, self.path)

    def set_covered(self, since):
        if self.covered_since != since:
            self.covered_since = since
            self.save()

    def record_failure(self, act):
        key = str(act["activityId"])
        entry = self.failed.setdefault(key, {
            "activity": {k: act.get(k) for k in ("activityId", "startTimeGMT", "activityType")}, "attempts": 0})
        entry["attempts"] += 1
        entry["last"] = time.time()
        self.save()

    def record_success(self, act):
        if self.failed.pop(str(act["activityId"]), None):
            self.save()

    @staticmethod
    def should_wait(entry):
        return entry["attempts"] >= MAX_ATTEMPTS and time.time() - entry.get("last", 0) < 24 * 3600


class GarminSync:
    """Téléchargement des nouvelles activités vers le dossier surveillé. La connexion
    au compte est gérée à part (voir garmin_account.py) : sync() reçoit un client déjà
    connecté."""

    def __init__(self, gpx_dir, state_path=None):
        self.state = SyncState(state_path)
        self.gpx_dir = Path(gpx_dir)
        self.gpx_dir.mkdir(parents=True, exist_ok=True)
        # fichiers écrits pendant la dernière sync (même interrompue)
        self.downloaded = []
        # fichiers écrits mais pas encore transmis à on_batch : le watcher doit les
        # ignorer, sinon il les ingérerait de son côté, sans attendre le lot
        self._claimed = set()
        self._claimed_lock = threading.Lock()

    def is_claimed(self, path) -> bool:
        with self._claimed_lock:
            return normalize_path(path) in self._claimed

    def sync(self, client, on_batch=None, ingest_batch_size=25, lookback_days=365, progress=NULL_PROGRESS):
        """Récupère les nouvelles activités et télécharge leur export GPX dans gpx_dir.

        Si on_batch est fourni :
        - ingest_batch_size > 0 : appelé au fur et à mesure, dès que ce nombre de
          nouveaux fichiers a été téléchargé (résultat visible progressivement).
        - ingest_batch_size = 0 (ou None) : appelé UNE SEULE FOIS à la toute fin,
          une fois tout le téléchargement terminé (un seul bulk_ingest global).
        Les fichiers déjà téléchargés sont transmis à on_batch même si la sync
        s'interrompt sur une erreur.

        Retourne la liste complète des chemins de fichiers nouvellement écrits."""
        self.downloaded = new_paths = []
        pending_batch = []

        def flush_pending():
            batch_paths = list(pending_batch)
            pending_batch.clear()
            try:
                if batch_paths and on_batch:
                    on_batch(batch_paths)
            finally:
                with self._claimed_lock:
                    self._claimed.difference_update(normalize_path(p) for p in batch_paths)

        def on_written(path):
            new_paths.append(path)
            pending_batch.append(path)
            progress.advance(phase=DOWNLOAD_PHASE)
            if ingest_batch_size and len(pending_batch) >= ingest_batch_size:
                flush_pending()

        progress.phase(DOWNLOAD_PHASE)
        try:
            self._download_new(client, on_written, lookback_days, progress)
        finally:
            flush_pending()
        return new_paths

    def _path(self, act):
        return self.gpx_dir / f"garmin_{act['activityId']}.gpx"

    def _download_new(self, client, on_written, lookback_days, progress):
        """Redemande les activités en échec, puis parcourt la liste de la plus récente à la
        plus ancienne et écrit le GPX de chaque activité inconnue, en appelant
        on_written(chemin) après chaque écriture."""
        state = self.state
        cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)

        for entry in list(state.failed.values()):
            progress.check_cancel()
            act = entry["activity"]
            if self._path(act).exists():
                state.record_success(act)
            elif not state.should_wait(entry):
                self._fetch(client, act, on_written)
        tried = set(state.failed)

        # S'arrêter à la première série d'activités connues n'est sûr que si une sync
        # précédente est allée au bout, au moins aussi loin que la limite demandée. Sinon
        # (interruption, historique allongé) il peut manquer des activités plus anciennes.
        covered = state.covered_since
        can_stop_early = covered is not None and covered <= cutoff.isoformat()
        start = 0
        batch = 50
        consecutive_known = 0

        while True:
            activities = client.get_activities(start, batch)
            for act in activities or []:
                progress.check_cancel()
                if act.get("activityId") is None:
                    continue
                if self._path(act).exists():
                    consecutive_known += 1
                    if can_stop_early and consecutive_known >= 20:
                        # tri du plus récent au plus ancien : tout le reste est déjà là
                        state.set_covered(covered)
                        return
                    continue
                act_time = _start_time(act)
                if act_time is not None and act_time < cutoff:
                    log.info("Limite d'historique atteinte (%s), arrêt.", act.get("startTimeGMT"))
                    state.set_covered(covered if can_stop_early else cutoff.isoformat())
                    return
                consecutive_known = 0
                if str(act["activityId"]) in tried:
                    continue
                state.set_covered(None)
                self._fetch(client, act, on_written)

            start += batch
            if not activities or len(activities) < batch:
                state.set_covered("")  # fin de la liste : couvert aussi loin que possible
                return

    def _fetch(self, client, act, on_written):
        """Télécharge une activité ; un échec est mémorisé pour être retenté à la prochaine sync."""
        out_path = self._path(act)
        try:
            data = self._download(client, act)
            # écriture dans un .part puis renommage atomique : le watcher ne voit
            # jamais un GPX à moitié écrit, et le fichier est réservé avant d'apparaître
            tmp_path = out_path.with_name(out_path.name + ".part")
            tmp_path.write_bytes(data)
            with self._claimed_lock:
                self._claimed.add(normalize_path(out_path))
            os.replace(tmp_path, out_path)
            log.info("Téléchargé : %s", out_path.name)
        except Exception:
            log.exception("Echec téléchargement activité %s", act["activityId"])
            self.state.record_failure(act)
            return
        self.state.record_success(act)
        on_written(out_path)

    @staticmethod
    def _download(client, act):
        from garminconnect import Garmin

        act_id = act["activityId"]
        data = client.download_activity(act_id, dl_fmt=Garmin.ActivityDownloadFormat.GPX)
        if data[:2] == b"PK":  # parfois renvoyé comme zip contenant le .gpx
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                gpx_names = [n for n in z.namelist() if n.lower().endswith(".gpx")]
                if not gpx_names:
                    raise RuntimeError("archive sans fichier .gpx")
                data = z.read(gpx_names[0])

        stripped = data.lstrip()
        if not (stripped.startswith(b"<?xml") or stripped.startswith(b"<gpx")):
            # Garmin renvoie parfois un contenu non-GPX (page d'erreur, réponse vide...) :
            # on ne l'écrit pas sur disque, pour ne pas polluer le dossier surveillé
            raise RuntimeError(f"réponse non-GPX reçue ({len(data)} octets)")
        if b"<trkpt" not in data and b"<rtept" not in data and b"<wpt" not in data:
            # L'export GPX de Garmin est parfois une "coquille vide" (metadonnees
            # seules, <trkseg/> sans points) MEME pour une activite exterieure avec
            # de vraies donnees GPS. Repli sur l'export TCX de la meme activite, qui
            # contient souvent les points quand le GPX ne les a pas.
            log.info("Activité %s : GPX sans points, tentative via TCX...", act_id)
            try:
                points = _tcx_to_points(client.download_activity(act_id, dl_fmt=Garmin.ActivityDownloadFormat.TCX))
                if points:
                    data = _points_to_gpx_bytes(points, name=f"garmin_{act_id}", start=_start_time(act),
                                                sport=(act.get("activityType") or {}).get("typeKey"))
                    log.info("Activité %s : %d points récupérés via TCX", act_id, len(points))
                else:
                    log.info("Activité %s : TCX également sans points (activité sans GPS)", act_id)
            except Exception:
                log.exception("Echec repli TCX pour l'activité %s", act_id)
        return data
