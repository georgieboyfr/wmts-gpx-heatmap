"""
Envoi d'un parcours vers Garmin Connect. Deux temps, comme le site de Garmin : il lit le GPX
(« import », rien n'est enregistré), puis on lui renvoie ce qu'il a compris pour l'enregistrer,
en privé. On demande ensuite à Garmin de le pousser sur la dernière montre utilisée ; si cette
étape échoue, le parcours reste dans Garmin Connect, d'où l'application peut l'envoyer.
"""
import logging
import tempfile
from pathlib import Path

log = logging.getLogger("garmin_course")

PRIVATE = 2
IMPORTED_TRACK = 3
SPORTS = {"running": 1, "trail_running": 6}  # si Garmin ne donne pas sa liste


class CourseError(Exception):
    pass


def _json(answer):
    return answer.json() if hasattr(answer, "json") else answer


def _sport_id(client, sport):
    try:
        return next(int(t["typeId"]) for t in client.get_activity_types() if t.get("typeKey") == sport)
    except Exception:
        return SPORTS[sport]


def send(client, gpx, name, sport="running"):
    """{"id": numéro du parcours, "watch": nom de la montre ou None}."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "course.gpx"
        path.write_text(gpx, encoding="utf-8")
        course = _json(client.import_course(str(path)))
    points = course.get("geoPoints") if isinstance(course, dict) else None
    if not points:
        raise CourseError("Garmin n'a pas su lire le tracé")
    course = {k: v for k, v in course.items() if k not in ("activityType", "name", "privacy", "privacyRule", "privacyType", "allowedPrivacyList", "description")}
    course.update(courseId=None, courseName=name[:120], activityTypePk=_sport_id(client, sport), rulePK=PRIVATE, sourceTypeId=IMPORTED_TRACK,
                  startPoint=dict(points[0]), coordinateSystem="WGS84")
    saved = _json(client.create_course(course))
    number = saved.get("courseId") if isinstance(saved, dict) else None
    if not number:
        raise CourseError("Garmin n'a pas confirmé l'enregistrement")
    return {"id": int(number), "watch": _push(client, int(number), name[:120])}


def _push(client, number, name):
    try:
        device = client.get_device_last_used() or {}
        device_id = int(device["userDeviceId"])
        client.client.post("connectapi", client.garmin_connect_devicemessage_url, api=True, json=[{
            "deviceId": device_id, "messageUrl": f"course-service/course/fit/{number}/{device_id}?elevation=true", "messageType": "courses",
            "messageName": name, "groupName": None, "priority": 1, "fileType": "FIT", "metaDataId": number}])
        return str(device.get("lastUsedDeviceName") or "montre")
    except Exception as e:
        log.warning("Parcours enregistré dans Garmin Connect, mais pas envoyé à la montre : %s", e)
        return None
