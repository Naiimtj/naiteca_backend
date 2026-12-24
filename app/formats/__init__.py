"""Registry of supported book formats and reader dispatch."""

from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from PIL import Image

from app.formats import comic, djvu, epub, fb2, mobi, pdf, txt
from app.formats.base import BookMetadata, FormatError, TextDocument

__all__ = ["FORMATS", "BookMetadata", "FormatError", "FormatInfo", "TextDocument"]


@dataclass(frozen=True)
class FormatInfo:
    label: str
    mime: str
    preview: str | None = None
    reader: ModuleType | None = None


FORMATS: dict[str, FormatInfo] = {
    "epub": FormatInfo("EPUB", "application/epub+zip", "text", epub),
    "kepub": FormatInfo("KEPUB", "application/epub+zip", "text", epub),
    "pdf": FormatInfo("PDF", "application/pdf", "images", pdf),
    "mobi": FormatInfo("MOBI", "application/x-mobipocket-ebook", "text", mobi),
    "azw": FormatInfo("AZW", "application/vnd.amazon.ebook", "text", mobi),
    "azw3": FormatInfo("AZW3", "application/vnd.amazon.ebook", "text", mobi),
    "prc": FormatInfo("PRC", "application/x-mobipocket-ebook", "text", mobi),
    "fb2": FormatInfo("FB2", "application/x-fictionbook+xml", "text", fb2),
    "fbz": FormatInfo("FBZ", "application/x-zip-compressed-fb2", "text", fb2),
    "txt": FormatInfo("TXT", "text/plain", "text", txt),
    "cbz": FormatInfo("CBZ", "application/vnd.comicbook+zip", "images", comic),
    "cbr": FormatInfo("CBR", "application/vnd.comicbook-rar", "images", comic),
    "cb7": FormatInfo("CB7", "application/x-cb7", "images", comic),
    "cbt": FormatInfo("CBT", "application/x-cbt", "images", comic),
    "djvu": FormatInfo("DjVu", "image/vnd.djvu", "images", djvu),
    "djv": FormatInfo("DjVu", "image/vnd.djvu", "images", djvu),
    "rtf": FormatInfo("RTF", "application/rtf"),
    "doc": FormatInfo("DOC", "application/msword"),
    "docx": FormatInfo(
        "DOCX", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ),
    "odt": FormatInfo("ODT", "application/vnd.oasis.opendocument.text"),
    "lit": FormatInfo("LIT", "application/x-ms-reader"),
    "lrf": FormatInfo("LRF", "application/x-sony-bbeb"),
    "pdb": FormatInfo("PDB", "application/vnd.palm"),
}


COMIC_FORMATS = frozenset(fmt for fmt, info in FORMATS.items() if info.reader is comic)


def preview_kind(fmt: str) -> str | None:
    info = FORMATS.get(fmt)
    if info is None or info.preview is None:
        return None
    if info.reader is djvu and not djvu.available():
        return None
    return info.preview


def _reader(fmt: str) -> ModuleType:
    info = FORMATS.get(fmt)
    if info is None or info.reader is None:
        raise FormatError(f"Unsupported format: {fmt}")
    return info.reader


def read_metadata(path: Path, fmt: str) -> BookMetadata:
    info = FORMATS.get(fmt)
    if info is None or info.reader is None:
        return BookMetadata()
    return info.reader.read_metadata(path)


def page_count(path: Path, fmt: str) -> int:
    return _reader(fmt).page_count(path)


def page_source(path: Path, fmt: str, number: int) -> str | None:
    info = FORMATS.get(fmt)
    if info is None or info.reader is not comic:
        return None
    return comic.page_source(path, number)


def page_dimensions(path: Path, fmt: str) -> list[list[float | int] | None]:
    reader = _reader(fmt)
    dimension_reader = getattr(reader, "page_dimensions", None)
    return dimension_reader(path) if dimension_reader else []


def render_pages(path: Path, fmt: str, indices: list[int], width: int) -> dict[int, Image.Image]:
    return _reader(fmt).render_pages(path, indices, width)


def extract_text(path: Path, fmt: str, max_pages: int, page_chars: int) -> TextDocument:
    return _reader(fmt).extract_text(path, max_pages, page_chars)
