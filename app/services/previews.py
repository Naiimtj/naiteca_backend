"""Reader pages of a book, rendered on demand and cached on disk.

Image formats (PDF, comics, DjVu) render page images; reflowable formats
(EPUB, MOBI, FB2, TXT) are paginated into structured text blocks.
"""

import json
import logging
import os
import shutil
import threading
import time
from pathlib import Path

from app import formats
from app.config import get_settings
from app.formats.base import FormatError
from app.models import Book
from app.services.covers import decode_image, resized, save_atomic
from app.services.paths import book_file

logger = logging.getLogger("naiteca.previews")

PAGE_WIDTH = 1200
ASSET_WIDTH = 1100
READ_CACHE_VERSION = "read-6"
FONT_TYPES = {
    "woff2": "font/woff2",
    "woff": "font/woff",
    "ttf": "font/ttf",
    "otf": "font/otf",
}

_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()
_last_cleanup = 0.0


class PreviewUnavailable(Exception):
    pass


def _lock_for(book_id: int) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(book_id, threading.Lock())


def fingerprint(book: Book) -> str:
    return f"{book.file_size:x}-{int(book.file_mtime):x}"


def _root() -> Path:
    return get_settings().cache_dir / "previews"


def _directory(book: Book) -> Path:
    # The removed 15-page preview cached one level up; its manifests must not pass as whole books.
    return _root() / str(book.id) / fingerprint(book) / READ_CACHE_VERSION


def purge(book_id: int) -> None:
    shutil.rmtree(_root() / str(book_id), ignore_errors=True)


def _write_json(target: Path, payload: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, target)


def _write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.tmp")
    temporary.write_bytes(data)
    os.replace(temporary, target)


def _read_manifest(target: Path) -> dict:
    try:
        os.utime(target)
    except OSError:
        pass
    return json.loads(target.read_text(encoding="utf-8"))


def _build(book: Book, directory: Path) -> dict:
    settings = get_settings()
    kind = formats.preview_kind(book.format)
    path = book_file(book)
    if kind == "images":
        dimensions = formats.page_dimensions(path, book.format)
        total = len(dimensions) or formats.page_count(path, book.format)
        manifest = {"kind": "images", "page_count": total, "total_pages": total}
        if dimensions:
            manifest["page_dimensions"] = dimensions
        return manifest

    document = formats.extract_text(path, book.format, 10000, settings.preview_page_chars)
    stored: dict[int, int] = {}
    for index, data in enumerate(document.assets):
        image = decode_image(data, ASSET_WIDTH)
        if image is None:
            continue
        save_atomic(resized(image, ASSET_WIDTH), directory / f"asset-{len(stored)}.webp", "WEBP", quality=80)
        stored[index] = len(stored)
    pages = []
    for page in document.pages:
        blocks = [
            {"type": "img", "asset": stored[block["asset"]]} if block["type"] == "img" else block
            for block in page
            if block["type"] != "img" or block["asset"] in stored
        ]
        if blocks:
            pages.append(blocks)
    fonts = []
    for font in document.fonts:
        font_format = font.get("format")
        data = font.get("data")
        family = font.get("family")
        if (
            font_format not in FONT_TYPES
            or not isinstance(data, bytes)
            or not isinstance(family, str)
            or len(family) > 80
        ):
            continue
        asset = len(fonts)
        _write_bytes(directory / f"font-{asset}.{font_format}", data)
        fonts.append({
            "asset": asset,
            "family": family,
            "style": font.get("style", "normal"),
            "weight": font.get("weight", "normal"),
            "format": font_format,
        })
    return {"kind": "text", "page_count": len(pages), "pages": pages, "fonts": fonts}


def get_manifest(book: Book) -> dict:
    if formats.preview_kind(book.format) is None:
        return {"kind": "unavailable", "page_count": 0}
    directory = _directory(book)
    target = directory / "manifest.json"
    if target.exists():
        return _read_manifest(target)
    with _lock_for(book.id):
        if target.exists():
            return _read_manifest(target)
        directory.mkdir(parents=True, exist_ok=True)
        try:
            manifest = _build(book, directory)
        except FormatError as exc:
            logger.warning("Preview failed for book %s (%s): %s", book.id, book.relative_path, exc)
            manifest = {"kind": "unavailable", "page_count": 0}
        except OSError as exc:
            raise PreviewUnavailable() from exc
        if not manifest["page_count"]:
            manifest = {"kind": "unavailable", "page_count": 0}
        _write_json(target, manifest)
    _enforce_cache_limit()
    return manifest


def page_image(book: Book, number: int) -> Path:
    manifest = get_manifest(book)
    if manifest["kind"] != "images" or not 1 <= number <= manifest["page_count"]:
        raise PreviewUnavailable()
    directory = _directory(book)
    target = directory / f"page-{number:02d}.jpg"
    if target.exists():
        return target
    with _lock_for(book.id):
        if not target.exists():
            try:
                images = formats.render_pages(book_file(book), book.format, [number - 1], PAGE_WIDTH)
            except (FormatError, OSError) as exc:
                logger.warning("Page render failed for book %s: %s", book.id, exc)
                raise PreviewUnavailable() from exc
            for index, image in images.items():
                page = resized(image.convert("RGB"), PAGE_WIDTH)
                save_atomic(
                    page, directory / f"page-{index + 1:02d}.jpg", "JPEG",
                    quality=82, progressive=True, optimize=True,
                )
    if not target.exists():
        raise PreviewUnavailable()
    return target


def asset_image(book: Book, index: int) -> Path:
    manifest = get_manifest(book)
    target = _directory(book) / f"asset-{index}.webp"
    if manifest["kind"] != "text" or index < 0 or not target.exists():
        raise PreviewUnavailable()
    return target


def font_file(book: Book, index: int) -> tuple[Path, str]:
    manifest = get_manifest(book)
    if manifest["kind"] != "text" or index < 0:
        raise PreviewUnavailable()
    font = next(
        (item for item in manifest.get("fonts", []) if item.get("asset") == index),
        None,
    )
    if not font or font.get("format") not in FONT_TYPES:
        raise PreviewUnavailable()
    target = _directory(book) / f"font-{index}.{font['format']}"
    if not target.is_file():
        raise PreviewUnavailable()
    return target, FONT_TYPES[font["format"]]


def _enforce_cache_limit() -> None:
    """Drop the least recently used previews once the cache exceeds its budget."""
    global _last_cleanup
    if time.monotonic() - _last_cleanup < 600:
        return
    _last_cleanup = time.monotonic()
    limit = get_settings().preview_cache_max_mb * 1024 * 1024
    root = _root()
    if not root.is_dir():
        return
    entries = []
    total = 0
    for book_dir in root.iterdir():
        size = sum(item.stat().st_size for item in book_dir.rglob("*") if item.is_file())
        manifests = list(book_dir.glob("*/read*/manifest.json"))
        used = max((item.stat().st_mtime for item in manifests), default=0.0)
        entries.append((used, size, book_dir))
        total += size
    if total <= limit:
        return
    for _used, size, book_dir in sorted(entries):
        if total <= limit * 0.8:
            break
        shutil.rmtree(book_dir, ignore_errors=True)
        total -= size
