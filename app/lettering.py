"""
Texte court -> un seul trait continu, pour les parcours en forme de dessin.

Les lettres sont posées sur une ligne, comme sur un cahier : on entre et on sort de chacune par le
bas, si bien que les liaisons se confondent avec cette ligne et ne gênent pas la lecture. Chaque
caractère est un petit graphe de traits, parcouru en entier en repassant le moins possible sur
ses pas.
"""
import heapq
import math
import unicodedata
from functools import lru_cache

import numpy as np

MAX_CHARS = 4
GAP = 0.34  # espace entre deux lettres, pour une hauteur de 1
GROUND = 0.01  # sous cette hauteur, un point est sur la ligne
UNDERLINE = -0.4  # aller-retour : on revient sous le mot, qui se retrouve souligné


def _arc(cx, cy, rx, ry, start, end, n=14):
    a = np.radians(np.linspace(start, end, n))
    return [(cx + rx * math.cos(t), cy + ry * math.sin(t)) for t in a]


def _glyphs():
    """{caractère: (largeur, traits)} ; deux traits se rejoignent là où leurs bouts coïncident."""
    g = {}
    g["A"] = (.72, [[(0, 0), (.13, .36)], [(.13, .36), (.36, 1)], [(.36, 1), (.59, .36)], [(.59, .36), (.72, 0)], [(.13, .36), (.59, .36)]])
    g["B"] = (.6, [[(0, 0), (0, .52)], [(0, .52), (0, 1)], [(0, 1), (.28, 1), *_arc(.28, .76, .25, .24, 80, -80), (.28, .52), (0, .52)],
                   [(0, .52), (.3, .52), *_arc(.3, .26, .3, .26, 80, -80), (.3, 0), (0, 0)]])
    g["C"] = (.7, [_arc(.42, .5, .42, .5, 48, 270, 20), _arc(.42, .5, .42, .5, 270, 312, 6)])
    g["D"] = (.66, [[(0, 0), (0, 1)], [(0, 1), (.22, 1), *_arc(.22, .5, .44, .5, 85, -85, 20), (.22, 0), (0, 0)]])
    g["E"] = (.56, [[(0, 0), (0, .5)], [(0, .5), (0, 1)], [(0, 1), (.56, 1)], [(0, .5), (.46, .5)], [(0, 0), (.56, 0)]])
    g["F"] = (.56, [[(0, 0), (0, .5)], [(0, .5), (0, 1)], [(0, 1), (.56, 1)], [(0, .5), (.46, .5)]])
    g["G"] = (.74, [_arc(.42, .5, .42, .5, 48, 270, 20), [*_arc(.42, .5, .42, .5, 270, 325, 7), (.76, .45), (.45, .45)]])
    g["H"] = (.64, [[(0, 0), (0, .5)], [(0, .5), (0, 1)], [(0, .5), (.64, .5)], [(.64, .5), (.64, 1)], [(.64, .5), (.64, 0)]])
    g["I"] = (0, [[(0, 0), (0, 1)]])
    g["J"] = (.5, [[(.5, 1), (.5, .28), *_arc(.25, .25, .25, .25, 0, -90, 8)], _arc(.25, .25, .25, .25, -90, -165, 7)])
    g["K"] = (.62, [[(0, 0), (0, .42)], [(0, .42), (0, 1)], [(0, .42), (.6, 1)], [(0, .42), (.62, 0)]])
    g["L"] = (.54, [[(0, 1), (0, 0)], [(0, 0), (.54, 0)]])
    g["M"] = (.84, [[(0, 0), (0, 1), (.42, .3), (.84, 1), (.84, 0)]])
    g["N"] = (.66, [[(0, 0), (0, 1), (.66, 0)], [(.66, 0), (.66, 1)]])
    g["O"] = (.8, [_arc(.4, .5, .4, .5, a, a + 90, 10) for a in (0, 90, 180, 270)])
    g["P"] = (.58, [[(0, 0), (0, .45)], [(0, .45), (0, 1)], [(0, 1), (.3, 1), *_arc(.3, .725, .28, .275, 80, -80), (.3, .45), (0, .45)]])
    g["Q"] = (.84, [*[_arc(.4, .5, .4, .5, a, b, 10) for a, b in ((-45, 90), (90, 270), (270, 315))], [_arc(.4, .5, .4, .5, 315, 315, 1)[0], (.86, -.06)]])
    g["R"] = (.62, [*g["P"][1], [(0, .45), (.62, 0)]])
    g["S"] = (.58, [[*_arc(.29, .745, .27, .255, 35, 250), *_arc(.29, .26, .29, .26, 70, -90)], _arc(.29, .26, .29, .26, -90, -145, 6)])
    g["T"] = (.7, [[(0, 1), (.35, 1)], [(.35, 1), (.7, 1)], [(.35, 1), (.35, 0)]])
    g["U"] = (.66, [[(0, 1), (0, .33), *_arc(.33, .33, .33, .33, 180, 270, 9)], [*_arc(.33, .33, .33, .33, 270, 360, 9), (.66, 1)]])
    g["V"] = (.72, [[(0, 1), (.36, 0)], [(.36, 0), (.72, 1)]])
    g["W"] = (1.0, [[(0, 1), (.25, 0)], [(.25, 0), (.5, .75), (.75, 0)], [(.75, 0), (1.0, 1)]])
    g["X"] = (.7, [[(0, 0), (.35, .5)], [(0, 1), (.35, .5)], [(.35, .5), (.7, 0)], [(.35, .5), (.7, 1)]])
    g["Y"] = (.72, [[(0, 1), (.36, .48)], [(.36, .48), (.72, 1)], [(.36, .48), (.36, 0)]])
    g["Z"] = (.64, [[(0, 1), (.64, 1), (0, 0)], [(0, 0), (.64, 0)]])
    g["0"] = (.62, [_arc(.31, .5, .31, .5, a, a + 90, 10) for a in (0, 90, 180, 270)])
    g["1"] = (.28, [[(0, .72), (.28, 1), (.28, 0)]])
    g["2"] = (.6, [[*_arc(.3, .71, .29, .29, 160, -35), (0, 0)], [(0, 0), (.6, 0)]])
    g["3"] = (.58, [[*_arc(.27, .75, .27, .25, 145, -80), (.2, .5), *_arc(.28, .255, .3, .255, 80, -90)], _arc(.28, .255, .3, .255, -90, -145, 6)])
    g["4"] = (.68, [[(.46, 1), (0, .33), (.46, .33)], [(.46, 1), (.46, .33)], [(.46, .33), (.68, .33)], [(.46, .33), (.46, 0)]])
    g["5"] = (.58, [[(.54, 1), (.08, 1), (.03, .54), *_arc(.26, .32, .32, .32, 110, -90, 16)], _arc(.26, .32, .32, .32, -90, -145, 6)])
    six = [(.5, 1), (.22, .72), (.03, .42)]
    g["6"] = (.6, [[*six, (0, .3)], *[_arc(.3, .3, .3, .3, a, b, 12) for a, b in ((180, 270), (270, 540))]])
    g["7"] = (.6, [[(0, 1), (.6, 1), (.2, 0)]])
    g["8"] = (.6, [_arc(.3, .76, .25, .24, -90, 270, 20), _arc(.3, .26, .3, .26, 90, 270, 12), _arc(.3, .26, .3, .26, -90, 90, 12)])
    g["9"] = (.6, [[(.6 - x, 1 - y) for x, y in stroke] for stroke in g["6"][1]])
    g["♥"] = (1.0, [[(.5, 0), (.18, .33), (0, .62), *_arc(.25, .74, .25, .26, 180, 20), (.5, .74)]])
    g["♥"][1].append([(1 - x, y) for x, y in g["♥"][1][0]])
    return g


GLYPHS = _glyphs()


def clean(text):
    """Texte ramené aux caractères dessinables ; ValueError s'il n'en reste pas 1 à 4."""
    text = (text or "").replace("<3", "♥")
    for heart in "❤♡💙💚💛💜🖤🤍🧡":
        text = text.replace(heart, "♥")
    text = text.replace("œ", "oe").replace("Œ", "OE").replace("æ", "ae").replace("Æ", "AE")
    text = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c) and c != "\ufe0f" and not c.isspace()).upper()
    if not 1 <= len(text) <= MAX_CHARS:
        raise ValueError(f"Texte de 1 à {MAX_CHARS} caractères attendu")
    if any(c not in GLYPHS for c in text):
        raise ValueError("Seuls les lettres, les chiffres et ♥ peuvent être dessinés")
    return text


def _length(points):
    return sum(math.dist(a, b) for a, b in zip(points, points[1:]))


@lru_cache(maxsize=None)
def _walks(char):
    """{(entrée, sortie): (longueur, points)} : plus court parcours passant par tous les traits."""
    strokes = [[(round(x, 4), round(y, 4)) for x, y in s] for s in GLYPHS[char][1]]
    ends = sorted({p for s in strokes for p in (s[0], s[-1])})
    moves = {p: [] for p in ends}
    for i, s in enumerate(strokes):
        size = _length(s)
        moves[s[0]].append((i, s[-1], size, s))
        moves[s[-1]].append((i, s[0], size, s[::-1]))
    everything, found = (1 << len(strokes)) - 1, {}
    for origin in ends:
        best, came, queue = {(origin, 0): 0.0}, {}, [(0.0, origin, 0)]
        while queue:
            cost, at, done = heapq.heappop(queue)
            if cost > best[(at, done)]:
                continue
            for i, to, size, points in moves[at]:
                state = (to, done | 1 << i)
                if cost + size < best.get(state, math.inf) - 1e-9:
                    best[state] = cost + size
                    came[state] = ((at, done), points)
                    heapq.heappush(queue, (cost + size, *state))
        for end in ends:
            state, parts = (end, everything), []
            if state not in best:
                continue
            total = best[state]
            while state in came:
                state, points = came[state]
                parts.append(points)
            walk = [origin]
            for points in reversed(parts):
                walk += points[1:]
            found[(origin, end)] = (total, walk)
    return found


def outline(text, closed):
    """(points, part du tracé où l'on repasse sur ses pas) ; en boucle, on revient sous le mot."""
    text = clean(text)
    x, states = 0.0, None  # sortie de la dernière lettre -> (longueur, points)
    for n, char in enumerate(text):
        first, last, nxt = n == 0, n == len(text) - 1, {}
        for (a, b), (size, walk) in _walks(char).items():
            # seules les extrémités d'un aller simple peuvent être ailleurs que sur la ligne
            if (a[1] > GROUND and (closed or not first)) or (b[1] > GROUND and (closed or not last)):
                continue
            points = [(px + x, py) for px, py in walk]
            option = (size, points) if first else min(
                ((done + abs(points[0][0] - before[0]) + size, path + points) for before, (done, path) in states.items()), key=lambda o: o[0])
            end = points[-1]
            if end not in nxt or option[0] < nxt[end][0]:
                nxt[end] = option
        states = nxt
        x += GLYPHS[char][0] + GAP
    points = min(states.values(), key=lambda o: o[0])[1]
    if closed and points[0][0] < points[-1][0] - 0.3:
        points = [*points, (points[-1][0], UNDERLINE), (points[0][0], UNDERLINE)]
    return np.array(points), retraced(points)


def retraced(points):
    """Part du trait qui repasse exactement sur un trait déjà dessiné."""
    seen, twice, total = set(), 0.0, 0.0
    for a, b in zip(points, points[1:]):
        key = frozenset(((round(a[0], 3), round(a[1], 3)), (round(b[0], 3), round(b[1], 3))))
        size = math.dist(a, b)
        total += size
        twice += size if key in seen else 0.0
        seen.add(key)
    return twice / total if total else 0.0
