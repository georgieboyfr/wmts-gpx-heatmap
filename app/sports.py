"""
Sport d'une activité, ramené à quelques familles : une couche par famille présente
(heatmap-run, heatmap-ride...). Garmin et Strava écrivent le type dans la balise <type> du
GPX, chacun avec son vocabulaire (Strava a longtemps mis un simple numéro).
"""

# identifiant (suffixe de la couche) -> code en mémoire (0 = inconnu : couche globale seulement)
SPORTS = {"run": 1, "trail": 2, "ride": 3, "hike": 4, "snow": 5, "water": 6}
# couches qui réunissent plusieurs familles : leurs passages s'y additionnent
GROUPS = {"foot": ("run", "trail", "hike")}
TITLES = {"foot": "à pied", "run": "course", "trail": "trail", "ride": "vélo", "hike": "marche et randonnée",
          "snow": "sports de neige", "water": "sports nautiques"}


def codes_of(key):
    """Codes en mémoire d'une couche : une famille ou un groupe de familles."""
    return [SPORTS[s] for s in GROUPS.get(key, (key,))]


_STRAVA_NUMBERS = {"1": "ride", "4": "hike", "9": "run", "10": "hike"}
# le premier mot trouvé l'emporte : « trail_running » avant « running », « snowshoeing »
# et « winter » avant « hiking »
_KEYWORDS = [
    ("snow", ("snow", "ski", "winter")),
    ("trail", ("trail",)),
    ("water", ("swim", "kayak", "row", "paddl", "surf", "sail", "canoe", "boat")),
    ("ride", ("cycl", "bik", "ride", "bmx", "gravel", "velo", "vélo")),
    ("hike", ("hik", "walk", "mountaineer", "rando", "marche")),
    ("run", ("run", "course", "jog", "track", "ultra")),
]


def classify(value) -> str:
    """Famille de sport d'un type d'activité, ou "" s'il est absent ou inconnu."""
    text = str(value or "").strip().lower()
    if text in _STRAVA_NUMBERS:
        return _STRAVA_NUMBERS[text]
    for sport, words in _KEYWORDS:
        if any(w in text for w in words):
            return sport
    return ""
