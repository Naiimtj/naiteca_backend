"""Text normalisation, sort keys and filename parsing helpers."""

import html
import re
import unicodedata

_WHITESPACE = re.compile(r"\s+")
_PARENTHESES = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
# A dash glued to the digits joins a range ("01-10"); a spaced one separates the title.
_SERIES_INDEX = re.compile(
    r"(?:\b(?:tomo|tome|vol(?:umen|ume)?|libro|book|n[ºo°]|parte|part|issue|t|"
    r"cap(?:[íi]tulo)?|chap(?:ter)?|episodio|episode|ep)\.?\s*|#)"
    r"(\d{1,4}(?:[.,]\d+)?)(?:[-–](\d{1,4}(?:[.,]\d+)?))?",
    re.IGNORECASE,
)
_LEADING_INDEX = re.compile(r"^\s*(\d{1,3})(?:[-–](\d{1,3}))?(?:\s*[-._]\s*|\s+)\D")
# Last number of the name or the one before " - Subtitle"; "024_1" is a special after 24.
_TRAILING_INDEX = re.compile(
    r"(?<![\d.,])(\d{1,3})(?:[-–](\d{1,3})|[._](\d{1,2}))?(?=\s*(?:[-–—]\s+\D.*)?$)"
)
_ARTICLES = (
    "el ", "la ", "los ", "las ", "un ", "una ", "unos ", "unas ",
    "the ", "an ", "le ", "les ", "l'", "il ", "der ", "die ", "das ",
)
_NAME_ARTICLES = {"el", "la", "los", "las", "lo", "un", "una", "the", "a", "an", "de", "del"}
_LANGUAGE_ALIASES = {
    "spa": "es", "esp": "es", "eng": "en", "fre": "fr", "fra": "fr", "ger": "de",
    "deu": "de", "ita": "it", "por": "pt", "cat": "ca", "glg": "gl", "eus": "eu",
    "baq": "eu", "jpn": "ja", "chi": "zh", "zho": "zh", "rus": "ru",
}


def clean(value: str | None) -> str:
    if not value:
        return ""
    return _WHITESPACE.sub(" ", value).strip()


def strip_accents(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def normalize(value: str | None) -> str:
    """Lower-case, accent-free, single-spaced text used for searching."""
    return clean(strip_accents(value or "").casefold())


def name_key(value: str) -> str:
    """Deduplication key: 'J. R. R. Tolkien' and 'J.R.R. Tolkien' share one key."""
    normalized = normalize(value)
    return (re.sub(r"[\W_]+", "", normalized) or normalized)[:255]


def slugify(value: str, fallback: str = "biblioteca") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", strip_accents(value).lower()).strip("-")
    return slug[:120] or fallback


def _pad_numbers(value: str) -> str:
    return re.sub(r"\d+", lambda match: match.group(0).zfill(6), value)


def sort_key(value: str) -> str:
    """Library sort key: accent-free, leading article removed, numbers padded."""
    text = re.sub(r"^[\W_]+", "", normalize(value))
    for article in _ARTICLES:
        if text.startswith(article) and len(text) > len(article):
            text = text[len(article):]
            break
    return _pad_numbers(text)[:500]


def person_sort_key(name: str) -> str:
    """'J. K. Rowling' sorts as 'rowling j k'."""
    value = clean(name)
    if "," in value:
        return normalize(value)[:255]
    parts = value.split(" ")
    if len(parts) > 1:
        value = f"{parts[-1]} {' '.join(parts[:-1])}"
    return normalize(value)[:255]


def natural_key(value: str) -> list[str | int]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", normalize(value))]


def looks_like_person(value: str, min_words: int = 1) -> bool:
    words = clean(value).split(" ")
    if not words or not words[0] or not (min_words <= len(words) <= 6):
        return False
    if re.search(r"\d", value) or words[0].lower() in _NAME_ARTICLES:
        return False
    return words[0][0].isupper()


def parse_series_range(stem: str, allow_trailing: bool = False) -> tuple[float | None, float | None]:
    """Number in the series and, for files that bundle several ("01-10"), the last one."""
    base = _PARENTHESES.sub(" ", stem)
    match = _SERIES_INDEX.search(base) or _LEADING_INDEX.match(base)
    if match:
        start, end = match.group(1), match.group(2)
    elif allow_trailing and (match := _TRAILING_INDEX.search(base)):
        start = f"{match.group(1)}.{match.group(3)}" if match.group(3) else match.group(1)
        end = match.group(2)
    else:
        return None, None
    first = float(start.replace(",", "."))
    last = float(end.replace(",", ".")) if end else None
    return first, (last if last is not None and last > first else None)


def split_title_author(stem: str) -> tuple[str, str | None]:
    """Split the 'Title - Author' naming convention used for books."""
    base = clean(stem.replace("_", " "))
    parts = re.split(r"\s+[-–—]\s+", base)
    if len(parts) >= 2:
        title = " - ".join(parts[:-1]).strip()
        author = parts[-1].strip()
        if title and looks_like_person(author):
            return title, author
    return base, None


def parse_collection_folder(name: str, kind: str) -> tuple[str, str | None]:
    base = clean(name)
    if kind == "books":
        title, author = split_title_author(base)
        return title, author
    return base, None


def parse_comic_filename(stem: str) -> dict:
    """Parse 'Series - Tomo 01 (#001-005)' or 'Title (Author, Author; ed. X; 2020)'."""
    groups = re.findall(r"\(([^()]*)\)", stem)
    base = clean(_PARENTHESES.sub(" ", stem.replace("_", " ")))
    result: dict = {
        "title": base or clean(stem),
        "subtitle": None,
        "authors": [],
        "publisher": None,
        "year": None,
    }
    for group in groups:
        group = clean(group)
        if not group:
            continue
        if re.search(r"#\s*\d", group):
            result["subtitle"] = group
            continue
        for part in (clean(item) for item in group.split(";")):
            if not part:
                continue
            publisher = re.match(r"^(?:ed\.?|editorial)\s+(.+)$", part, re.IGNORECASE)
            if publisher:
                result["publisher"] = clean(publisher.group(1))
            elif re.fullmatch(r"(?:1[5-9]|20)\d{2}", part):
                result["year"] = part
            else:
                names = [
                    clean(name)
                    for name in re.split(r"\s*(?:,|&|\sy\s|\sand\s)\s*", part)
                    if clean(name)
                ]
                if names and all(looks_like_person(name, min_words=2) for name in names):
                    result["authors"].extend(names)
    return result


def html_to_text(value: str | None, max_length: int = 8000) -> str | None:
    """Convert (possibly escaped) HTML descriptions into plain paragraphs."""
    if not value:
        return None
    text = value
    if "&lt;" in text and "<" not in text:
        text = html.unescape(text)
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|h[1-6]|li|blockquote|tr)>", "\n\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    paragraphs: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        line = clean(line)
        if line:
            current.append(line)
        elif current:
            paragraphs.append(" ".join(current))
            current = []
    if current:
        paragraphs.append(" ".join(current))
    result = "\n\n".join(paragraphs).strip()
    return result[:max_length] or None


def normalize_language(value: str | None) -> str | None:
    code = clean(value).lower().replace("_", "-")
    if not code:
        return None
    code = code.split("-")[0]
    code = _LANGUAGE_ALIASES.get(code, code)
    return code[:16] if re.fullmatch(r"[a-z]{2,3}", code) else None


def normalize_date(value: str | None) -> str | None:
    match = re.match(r"^\s*(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", value or "")
    if not match or int(match.group(1)) < 1000 or match.group(1) == "0101":
        return None
    return "-".join(part for part in match.groups() if part)


def normalize_isbn(value: str | None) -> str | None:
    digits = re.sub(r"[^0-9Xx]", "", value or "").upper()
    return digits if len(digits) in (10, 13) else None


def split_people(value: str | None) -> list[str]:
    """Split author strings such as 'A & B' or 'A; B' (commas may be 'Last, First')."""
    names = [clean(name) for name in re.split(r"\s*(?:;|&|\s+and\s+|\s+y\s+)\s*", value or "")]
    return [name for name in names if name]
