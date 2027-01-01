"""Fabrique de tuiles vectorielles, pour remplacer celles d'OpenFreeMap dans les tests."""
import gzip
import json

import numpy as np

from app import vectiles

T = vectiles.EXTENT


def varint(n):
    out = bytearray()
    while n > 0x7F:
        out.append(n & 0x7F | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def field(number, value):
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    return varint(number << 3 | 2) + varint(len(value)) + value


def line(points, polygon=False, **props):
    return {"points": [(round(x), round(y)) for x, y in points], "polygon": polygon, "props": props}


def tile(*lines, layer="transportation"):
    keys, values, body = [], [], b""
    for item in lines:
        tags, moves, at = b"", [], (0, 0)
        for k, v in item["props"].items():
            if k not in keys:
                keys.append(k)
            if v not in values:
                values.append(v)
            tags += varint(keys.index(k)) + varint(values.index(v))
        for p in item["points"]:
            moves.append(b"".join(varint(d << 1 if d >= 0 else (-d << 1) - 1) for d in (p[0] - at[0], p[1] - at[1])))
            at = p
        geometry = varint(1 << 3 | 1) + moves[0] + varint((len(moves) - 1) << 3 | 2) + b"".join(moves[1:])
        geometry += varint(1 << 3 | 7) if item["polygon"] else b""
        body += field(2, field(2, tags) + field(3, 3 if item["polygon"] else 2) + field(4, geometry))
    for k in keys:
        body += field(3, k.encode())
    for v in values:
        body += field(4, field(1, v.encode()) if isinstance(v, str) else varint(6 << 3) + varint(v << 1 if v >= 0 else (-v << 1) - 1))
    return field(3, field(1, layer.encode()) + body + field(5, T) + field(15, 2))


class FakeTiles:
    """Remplace VectorPaths._get ; découpe en tuiles un réseau au format d'Overpass."""

    def __init__(self, data):
        self.data, self.urls = data, []

    def __call__(self, url, progress):
        self.urls.append(url)
        if isinstance(self.data, Exception):
            raise self.data
        if url == vectiles.DEFAULT_URL:
            return json.dumps({"tiles": ["https://tiles.example/v1/{z}/{x}/{y}.pbf"]}).encode()
        z, tx, ty = (int(v) for v in url.removesuffix(".pbf").split("/")[-3:])
        assert z == vectiles.ZOOM
        nodes = {e["id"]: e for e in self.data["elements"] if e["type"] == "node"}
        lines = []
        for way in (e for e in self.data["elements"] if e["type"] == "way"):
            x, y = vectiles._to_world(*np.array([(nodes[i]["lat"], nodes[i]["lon"]) for i in way["nodes"]]).T)
            p = np.c_[x - tx * T, y - ty * T]
            # morceau visible, avec le débord de 64 unités des vraies tuiles
            t = np.linspace(0, 1, 4000)[:, None] * (p[-1] - p[0]) + p[0]
            t = t[((t >= -64) & (t <= T + 64)).all(axis=1)]
            if len(t) > 1:  # rue droite : il ne reste que ses deux bouts, sans les carrefours
                lines.append(line([t[0], t[-1]], **{"class": "minor"}))
        return gzip.compress(tile(*lines))
