"""FictionBook 2 (FB2 / FBZ) metadata, cover and text preview."""

import base64
import binascii
import re
import zipfile
from pathlib import Path
from xml.etree.ElementTree import Element

from app.formats.base import BookMetadata, FormatError, Paginator, TextDocument
from app.formats.epub import _attr, _local, parse_xml
from app.services.text import clean, normalize_date, normalize_isbn, normalize_language

_MAX_FB2_BYTES = 80 * 1024 * 1024
_SPACES = re.compile(r"\s+")


def _load(path: Path) -> Element:
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                member = next(
                    (info for info in archive.infolist() if info.filename.lower().endswith(".fb2")),
                    None,
                )
                if member is None or member.file_size > _MAX_FB2_BYTES:
                    raise FormatError("FBZ without a usable .fb2 document")
                raw = archive.read(member)
        else:
            if path.stat().st_size > _MAX_FB2_BYTES:
                raise FormatError("FB2 file too large")
            raw = path.read_bytes()
    except (zipfile.BadZipFile, OSError) as exc:
        raise FormatError(str(exc)) from exc
    return parse_xml(raw)


def _child(element: Element | None, name: str) -> Element | None:
    if element is None:
        return None
    return next((child for child in element if _local(child.tag) == name), None)


def _children(element: Element | None, name: str) -> list[Element]:
    return [] if element is None else [child for child in element if _local(child.tag) == name]


def _text(element: Element | None) -> str:
    return clean("".join(element.itertext())) if element is not None else ""


def _person(element: Element) -> str:
    parts = [_text(_child(element, key)) for key in ("first-name", "middle-name", "last-name")]
    return clean(" ".join(part for part in parts if part)) or _text(_child(element, "nickname"))


def _binaries(root: Element) -> dict[str, Element]:
    return {(_attr(item, "id") or ""): item for item in root if _local(item.tag) == "binary"}


def _decode_binary(element: Element | None) -> bytes | None:
    if element is None or not element.text:
        return None
    try:
        return base64.b64decode(_SPACES.sub("", element.text))
    except (binascii.Error, ValueError):
        return None


def read_metadata(path: Path) -> BookMetadata:
    root = _load(path)
    description = _child(root, "description")
    info = _child(description, "title-info")
    publish = _child(description, "publish-info")
    meta = BookMetadata()
    meta.title = _text(_child(info, "book-title"))[:500] or None
    meta.authors = [name for name in (_person(item) for item in _children(info, "author")) if name][:10]
    translators = [name for name in (_person(item) for item in _children(info, "translator")) if name]
    if translators:
        meta.contributors["translators"] = translators
    annotation = _child(info, "annotation")
    if annotation is not None:
        paragraphs = [_text(item) for item in annotation.iter() if _local(item.tag) == "p"]
        meta.description = "\n\n".join(p for p in paragraphs if p)[:8000] or _text(annotation) or None
    meta.tags = list(dict.fromkeys(_text(item) for item in _children(info, "genre") if _text(item)))[:20]
    meta.language = normalize_language(_text(_child(info, "lang")))
    date = _child(info, "date")
    meta.published = normalize_date((_attr(date, "value") if date is not None else None) or _text(date))
    sequence = _child(info, "sequence")
    if sequence is not None:
        meta.series_name = clean(_attr(sequence, "name"))[:255] or None
        try:
            meta.series_index = float(_attr(sequence, "number") or "")
        except ValueError:
            meta.series_index = None
    meta.publisher = _text(_child(publish, "publisher"))[:255] or None
    meta.published = meta.published or normalize_date(_text(_child(publish, "year")))
    meta.isbn = normalize_isbn(_text(_child(publish, "isbn")))

    image = _child(_child(info, "coverpage"), "image")
    if image is not None:
        href = (_attr(image, "href") or "").lstrip("#")
        meta.cover = _decode_binary(_binaries(root).get(href))
    return meta


def _runs(element: Element, italic: bool = False, bold: bool = False) -> list[dict]:
    runs: list[dict] = []

    def add(text: str | None, is_italic: bool, is_bold: bool) -> None:
        if text:
            run: dict = {"t": _SPACES.sub(" ", text)}
            if is_italic:
                run["i"] = True
            if is_bold:
                run["b"] = True
            runs.append(run)

    add(element.text, italic, bold)
    for child in element:
        name = _local(child.tag)
        runs.extend(_runs(child, italic or name == "emphasis", bold or name == "strong"))
        add(child.tail, italic, bold)
    if runs:
        runs[0]["t"] = runs[0]["t"].lstrip()
        runs[-1]["t"] = runs[-1]["t"].rstrip()
    return [run for run in runs if run["t"]]


def _section_blocks(section: Element, depth: int = 1) -> list[dict]:
    blocks: list[dict] = []
    for child in section:
        name = _local(child.tag)
        if name == "title":
            for paragraph in _children(child, "p"):
                runs = _runs(paragraph)
                if runs:
                    blocks.append({"type": "h", "level": min(depth + 1, 4), "runs": runs})
        elif name == "subtitle":
            runs = _runs(child)
            if runs:
                blocks.append({"type": "h", "level": 5, "runs": runs})
        elif name == "p":
            runs = _runs(child)
            if runs:
                blocks.append({"type": "p", "runs": runs})
        elif name in ("epigraph", "cite", "poem", "stanza"):
            for item in child.iter():
                if _local(item.tag) in ("p", "v", "text-author"):
                    runs = _runs(item)
                    if runs:
                        blocks.append({"type": "quote", "runs": runs})
        elif name == "image":
            href = (_attr(child, "href") or "").lstrip("#")
            if href:
                blocks.append({"type": "img", "src": href})
        elif name == "section":
            blocks.append({"type": "break"})
            blocks.extend(_section_blocks(child, depth + 1))
    return blocks


def extract_text(path: Path, max_pages: int, page_chars: int) -> TextDocument:
    root = _load(path)
    binaries = _binaries(root)
    paginator = Paginator(max_pages, page_chars)
    for body in (item for item in root if _local(item.tag) == "body"):
        if (_attr(body, "name") or "").lower() in ("notes", "comments"):
            continue
        paginator.add_document(_section_blocks(body))
    pages = paginator.finish()
    assets: list[bytes] = []
    seen: dict[str, int] = {}
    for page in pages:
        bound = []
        for block in page:
            if block["type"] != "img":
                bound.append(block)
                continue
            if block["src"] not in seen:
                data = _decode_binary(binaries.get(block["src"]))
                if data:
                    assets.append(data)
                    seen[block["src"]] = len(assets) - 1
            if block["src"] in seen:
                bound.append({"type": "img", "asset": seen[block["src"]]})
        page[:] = bound
    return TextDocument(pages=[page for page in pages if page], assets=assets)
