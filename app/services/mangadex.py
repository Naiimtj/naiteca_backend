"""MangaDex lookups that suggest metadata for a collection.

Only the fixed MangaDex API host is contacted. The synopsis is taken in Spanish
when MangaDex has one; an English one is returned labelled so the admin decides.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

API_URL = "https://api.mangadex.org/manga"
TITLE_URL = "https://mangadex.org/title/"
USER_AGENT = "Naiteca/1.0 (self-hosted library)"
TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_RESULTS = 8
MAX_DESCRIPTION = 8000
SPANISH_CODES = ("es", "es-la")
STATUSES = ("ongoing", "completed", "hiatus", "cancelled")

# MangaDex tag names of its "genre" group; unknown ones keep the English name.
GENRES_ES = {
    "Action": "Acción",
    "Adventure": "Aventura",
    "Comedy": "Comedia",
    "Crime": "Crimen",
    "Fantasy": "Fantasía",
    "Historical": "Histórico",
    "Horror": "Terror",
    "Magical Girls": "Chicas mágicas",
    "Medical": "Médico",
    "Mystery": "Misterio",
    "Philosophical": "Filosófico",
    "Psychological": "Psicológico",
    "Sci-Fi": "Ciencia ficción",
    "Slice of Life": "Vida cotidiana",
    "Sports": "Deportes",
    "Superhero": "Superhéroes",
    "Thriller": "Suspense",
    "Tragedy": "Tragedia",
}

# Only the themes translated here are kept, so no English or explicit tags leak into the genres.
THEMES_ES = {
    "Aliens": "Alienígenas",
    "Animals": "Animales",
    "Cooking": "Cocina",
    "Delinquents": "Delincuentes",
    "Demons": "Demonios",
    "Ghosts": "Fantasmas",
    "Magic": "Magia",
    "Mafia": "Mafia",
    "Martial Arts": "Artes marciales",
    "Military": "Militar",
    "Monster Girls": "Chicas monstruo",
    "Monsters": "Monstruos",
    "Music": "Música",
    "Ninja": "Ninjas",
    "Office Workers": "Oficinistas",
    "Police": "Policía",
    "Post-Apocalyptic": "Postapocalíptico",
    "Reincarnation": "Reencarnación",
    "Samurai": "Samuráis",
    "School Life": "Vida escolar",
    "Supernatural": "Sobrenatural",
    "Survival": "Supervivencia",
    "Time Travel": "Viajes en el tiempo",
    "Vampires": "Vampiros",
    "Video Games": "Videojuegos",
    "Virtual Reality": "Realidad virtual",
    "Zombies": "Zombis",
}

DEMOGRAPHICS_ES = {"shounen": "Shōnen", "shoujo": "Shōjo", "seinen": "Seinen", "josei": "Josei"}

_RULE = re.compile(r"\n[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*(?:\n|$)")


class MetadataError(Exception):
    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


def fetch_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 - fixed https host
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise MetadataError("MangaDex está limitando las peticiones. Inténtalo de nuevo en un momento.") from exc
        raise MetadataError("MangaDex no pudo responder a la búsqueda.") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise MetadataError("No se pudo contactar con MangaDex.") from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise MetadataError("MangaDex devolvió una respuesta demasiado grande.")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise MetadataError("MangaDex devolvió una respuesta no válida.") from exc
    if not isinstance(payload, dict):
        raise MetadataError("MangaDex devolvió una respuesta no válida.")
    return payload


def clean_description(text: str) -> str:
    """Plain text from MangaDex markdown, without the trailing links and credits section."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _RULE.split(text, maxsplit=1)[0]
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\*\*|__", "", text)
    text = re.sub(r"(?<!\*)\*(?!\s)([^*\n]+?)\*(?!\*)", r"\1", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()[:MAX_DESCRIPTION]


def _description(texts: object) -> tuple[str | None, str | None]:
    if not isinstance(texts, dict):
        return None, None
    for language, codes in (("es", SPANISH_CODES), ("en", ("en",))):
        for code in codes:
            value = texts.get(code)
            if isinstance(value, str) and (cleaned := clean_description(value)):
                return cleaned, language
    return None, None


def _title(titles: object, alternatives: object) -> str | None:
    """English title, which is often only an alternative one (the main title may be romaji)."""
    pools = [titles] if isinstance(titles, dict) else []
    if isinstance(alternatives, list):
        pools += [alternative for alternative in alternatives if isinstance(alternative, dict)]
    for pool in pools:
        if isinstance(pool.get("en"), str):
            return pool["en"]
    return next((value for pool in pools for value in pool.values() if isinstance(value, str)), None)


def _spanish_title(alternatives: object) -> str | None:
    if not isinstance(alternatives, list):
        return None
    for code in SPANISH_CODES:
        for alternative in alternatives:
            value = alternative.get(code) if isinstance(alternative, dict) else None
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _count(value: object) -> int | None:
    """lastVolume and lastChapter come as strings such as "42" or "431.5"; only whole numbers are kept."""
    return int(value) if isinstance(value, str) and value.isdigit() else None


def _unique(values: list[str]) -> list[str]:
    result: dict[str, str] = {}
    for value in values:
        result.setdefault(value.casefold(), value)
    return list(result.values())


def _candidate(item: dict) -> dict | None:
    manga_id = item.get("id")
    attributes = item.get("attributes")
    if not isinstance(manga_id, str) or not isinstance(attributes, dict):
        return None
    title = _title(attributes.get("title"), attributes.get("altTitles"))
    if not title:
        return None
    relations = [entry for entry in item.get("relationships") or [] if isinstance(entry, dict)]
    people = {"author": [], "artist": []}
    for entry in relations:
        entry_attributes = entry.get("attributes")
        name = entry_attributes.get("name") if isinstance(entry_attributes, dict) else None
        if entry.get("type") in people and isinstance(name, str) and name.strip():
            people[entry["type"]].append(name.strip())
    genres = []
    themes = []
    for tag in attributes.get("tags") or []:
        tag_attributes = tag.get("attributes") if isinstance(tag, dict) else None
        if not isinstance(tag_attributes, dict):
            continue
        names = tag_attributes.get("name")
        name = names.get("en") if isinstance(names, dict) else None
        if not isinstance(name, str):
            continue
        if tag_attributes.get("group") == "genre":
            genres.append(GENRES_ES.get(name, name))
        elif tag_attributes.get("group") == "theme" and name in THEMES_ES:
            themes.append(THEMES_ES[name])
    demographic = DEMOGRAPHICS_ES.get(str(attributes.get("publicationDemographic")).lower())
    description, language = _description(attributes.get("description"))
    year = attributes.get("year")
    status = str(attributes.get("status") or "").strip().lower()
    return {
        "id": manga_id,
        "title": title,
        "spanish_title": _spanish_title(attributes.get("altTitles")),
        "year": year if isinstance(year, int) else None,
        "status": status if status in STATUSES else None,
        "volumes": _count(attributes.get("lastVolume")),
        "chapters": _count(attributes.get("lastChapter")),
        "authors": _unique(people["author"] + people["artist"]),
        "genres": _unique(genres + themes + ([demographic] if demographic else [])),
        "description": description,
        "description_language": language,
        "url": f"{TITLE_URL}{manga_id}",
    }


def search(query: str) -> list[dict]:
    params = [
        ("title", query), ("limit", MAX_RESULTS), ("order[relevance]", "desc"),
        ("includes[]", "author"), ("includes[]", "artist"),
    ]
    payload = fetch_json(f"{API_URL}?{urllib.parse.urlencode(params)}")
    data = payload.get("data")
    if not isinstance(data, list):
        raise MetadataError("MangaDex devolvió una respuesta no válida.")
    return [candidate for item in data if isinstance(item, dict) and (candidate := _candidate(item))]
