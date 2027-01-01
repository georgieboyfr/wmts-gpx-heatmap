"""
Parcours enregistrés depuis la carte : un fichier JSON chacun, à côté de la base. Un parcours
partagé reçoit un identifiant secret à lui, qui n'ouvre que ce parcours (voir /r/<identifiant>).
"""
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

MAX_ROUTES = 200
ID = re.compile(r"[\w-]{8,40}")
KEPT = ("km", "path", "ele", "profile", "climb", "trail", "parts", "fresh_km", "outline", "gap")


class Full(Exception):
    pass


class SavedRoutes:
    def __init__(self, folder):
        self.folder = Path(folder)
        self._lock = threading.Lock()
        self._routes = {}
        for path in sorted(self.folder.glob("*.json")):
            try:
                route = json.loads(path.read_text(encoding="utf-8"))
                self._routes[route["id"]] = route
            except (ValueError, KeyError, OSError):
                continue  # fichier abîmé : laissé en place, ignoré

    def list(self):
        return sorted(self._routes.values(), key=lambda r: -r["created"])

    def get(self, route_id):
        return self._routes.get(route_id)

    def shared(self, share_id):
        return next((r for r in self._routes.values() if r.get("share") and secrets.compare_digest(r["share"].encode(), share_id.encode())), None)

    def add(self, name, kind, closed, route, source):
        """Enregistre un parcours ; le même résultat enregistré deux fois ne fait qu'une entrée."""
        with self._lock:
            known = next((r for r in self._routes.values() if r["source"] == source), None)
            if known:
                return known
            if len(self._routes) >= MAX_ROUTES:
                raise Full()
            saved = {"id": secrets.token_urlsafe(9), "name": name, "kind": kind, "closed": closed, "created": time.time(), "source": source,
                     **{k: route[k] for k in KEPT if route.get(k) is not None}}
            self._write(saved)
            return saved

    def update(self, route_id, **values):
        with self._lock:
            route = self._routes.get(route_id)
            if route is None:
                return None
            route = {**route, **values}
            self._write(route)
            return route

    def remove(self, route_id):
        with self._lock:
            if self._routes.pop(route_id, None) is None:
                return False
            (self.folder / f"{route_id}.json").unlink(missing_ok=True)
            return True

    def _write(self, route):
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"{route['id']}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(route, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
        self._routes[route["id"]] = route
