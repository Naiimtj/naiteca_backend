"""PDF metadata, cover and page rendering through PDFium.

PDFium is not thread-safe, so every call goes through ``PDFIUM_LOCK``.
"""

import io
import re
import threading
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image

from app.formats.base import BookMetadata, FormatError
from app.services.text import clean, split_people

PDFIUM_LOCK = threading.RLock()
_JUNK_TITLE = re.compile(
    r"^(untitled|sin t[ií]tulo|microsoft word\b|documento?\d*$)|\.(docx?|pdf|indd|qxd|rtf|odt|tex|dvi)$",
    re.IGNORECASE,
)


def _open(path: Path) -> pdfium.PdfDocument:
    try:
        return pdfium.PdfDocument(str(path))
    except pdfium.PdfiumError as exc:
        raise FormatError(str(exc)) from exc


def _render(document: pdfium.PdfDocument, index: int, width: int) -> Image.Image:
    page = document[index]
    try:
        page_width, _ = page.get_size()
        scale = max(0.25, min(4.0, width / max(page_width, 1.0)))
        return page.render(scale=scale).to_pil().convert("RGB")
    finally:
        page.close()


def read_metadata(path: Path) -> BookMetadata:
    with PDFIUM_LOCK:
        document = _open(path)
        try:
            info = document.get_metadata_dict(skip_empty=True)
            meta = BookMetadata(page_count=len(document))
            title = clean(info.get("Title"))
            if title and not _JUNK_TITLE.search(title):
                meta.title = title[:500]
            meta.authors = split_people(clean(info.get("Author")))[:10]
            if len(document):
                buffer = io.BytesIO()
                _render(document, 0, 900).save(buffer, "JPEG", quality=90)
                meta.cover = buffer.getvalue()
            return meta
        finally:
            document.close()


def page_count(path: Path) -> int:
    with PDFIUM_LOCK:
        document = _open(path)
        try:
            return len(document)
        finally:
            document.close()


def page_dimensions(path: Path) -> list[list[float]]:
    with PDFIUM_LOCK:
        document = _open(path)
        try:
            dimensions = []
            for index in range(len(document)):
                page = document[index]
                try:
                    dimensions.append(list(page.get_size()))
                finally:
                    page.close()
            return dimensions
        finally:
            document.close()


def render_pages(path: Path, indices: list[int], width: int) -> dict[int, Image.Image]:
    with PDFIUM_LOCK:
        document = _open(path)
        try:
            total = len(document)
            return {index: _render(document, index, width) for index in indices if 0 <= index < total}
        finally:
            document.close()
