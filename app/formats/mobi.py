"""MOBI/AZW/AZW3/PRC: metadata from PalmDB + EXTH headers, preview via KindleUnpack."""

import contextlib
import io
import mmap
import shutil
import struct
import tempfile
import threading
from pathlib import Path

from app.formats import epub
from app.formats.base import BookMetadata, FormatError, Paginator, TextDocument
from app.formats.html_text import decode_markup, html_to_blocks
from app.services.text import (
    clean,
    html_to_text,
    normalize_date,
    normalize_isbn,
    normalize_language,
    split_people,
)

_UNPACK_LOCK = threading.Lock()
_IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8")
_NO_INDEX = 0xFFFFFFFF
_HTML_PREVIEW_BYTES = 3 * 1024 * 1024


def _parse(data) -> BookMetadata:
    if len(data) < 86 or data[60:68] not in (b"BOOKMOBI", b"TEXtREAd"):
        raise FormatError("Not a MOBI/PalmDOC file")
    (count,) = struct.unpack_from(">H", data, 76)
    if count == 0 or 78 + count * 8 > len(data):
        raise FormatError("Corrupt PalmDB record list")
    offsets = [struct.unpack_from(">I", data, 78 + index * 8)[0] for index in range(count)]

    def record(index: int) -> bytes:
        if not 0 <= index < count:
            return b""
        start = offsets[index]
        end = offsets[index + 1] if index + 1 < count else len(data)
        return data[start:end] if start <= end <= len(data) else b""

    meta = BookMetadata()
    palm_name = clean(data[:32].split(b"\x00", 1)[0].decode("latin-1").replace("_", " "))
    header = record(0)
    if len(header) < 132 or header[16:20] != b"MOBI":
        meta.title = palm_name or None
        return meta

    (header_length,) = struct.unpack_from(">I", header, 20)
    (encoding,) = struct.unpack_from(">I", header, 28)
    codec = "utf-8" if encoding == 65001 else "cp1252"
    name_offset, name_length = struct.unpack_from(">II", header, 84)
    full_name = clean(header[name_offset : name_offset + name_length].decode(codec, "replace"))
    (first_image,) = struct.unpack_from(">I", header, 108)
    (exth_flags,) = struct.unpack_from(">I", header, 128)

    exth: dict[int, list[bytes]] = {}
    position = 16 + header_length
    if exth_flags & 0x40 and header[position : position + 4] == b"EXTH" and len(header) >= position + 12:
        (record_count,) = struct.unpack_from(">I", header, position + 8)
        cursor = position + 12
        for _ in range(min(record_count, 2000)):
            if cursor + 8 > len(header):
                break
            kind, length = struct.unpack_from(">II", header, cursor)
            if length < 8 or cursor + length > len(header):
                break
            exth.setdefault(kind, []).append(header[cursor + 8 : cursor + length])
            cursor += length

    def values(kind: int) -> list[str]:
        decoded = (clean(value.decode(codec, "replace")) for value in exth.get(kind, []))
        return [value for value in decoded if value]

    titles = values(503)
    meta.title = (titles[0] if titles else full_name or palm_name)[:500] or None
    authors: list[str] = []
    for value in values(100):
        for name in split_people(value):
            if name not in authors:
                authors.append(name)
    meta.authors = authors[:10]
    meta.publisher = next(iter(values(101)), None)
    meta.description = html_to_text(next(iter(values(103)), None))
    meta.isbn = normalize_isbn(next(iter(values(104)), None))
    meta.tags = list(dict.fromkeys(tag for value in values(105) for tag in split_people(value)))[:20]
    meta.published = normalize_date(next(iter(values(106)), None))
    meta.language = normalize_language(next(iter(values(524)), None))

    if first_image != _NO_INDEX:
        for kind in (201, 202):
            if kind not in exth or len(exth[kind][0]) < 4:
                continue
            offset = int.from_bytes(exth[kind][0][:4], "big")
            if offset == _NO_INDEX:
                continue
            raw = record(first_image + offset)
            if raw.startswith(_IMAGE_MAGIC):
                meta.cover = bytes(raw)
                break
    return meta


def read_metadata(path: Path) -> BookMetadata:
    try:
        with open(path, "rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            return _parse(data)
    except (ValueError, struct.error, OSError) as exc:
        raise FormatError(str(exc)) from exc


def _html_document(html_path: Path, root: Path, max_pages: int, page_chars: int) -> TextDocument:
    raw = html_path.read_bytes()[:_HTML_PREVIEW_BYTES]
    paginator = Paginator(max_pages, page_chars)
    paginator.add_document(html_to_blocks(decode_markup(raw), ""))
    pages = paginator.finish()
    base = root.resolve()

    def resolve(src: str, _base: str = "") -> str | None:
        candidate = (html_path.parent / src).resolve()
        return str(candidate) if candidate.is_file() and candidate.is_relative_to(base) else None

    def read(name: str, limit: int) -> bytes:
        data = Path(name).read_bytes()
        if len(data) > limit:
            raise FormatError("Image too large")
        return data

    assets = epub._bind_assets(pages, resolve, read)
    return TextDocument(pages=[page for page in pages if page], assets=assets)


def extract_text(path: Path, max_pages: int, page_chars: int) -> TextDocument:
    from mobi.kindleunpack import unpackBook

    workdir = Path(tempfile.mkdtemp(prefix="naiteca-mobi-"))
    try:
        with _UNPACK_LOCK, contextlib.redirect_stdout(io.StringIO()):
            try:
                unpackBook(str(path), str(workdir), epubver="A")
            except Exception as exc:  # KindleUnpack raises many ad-hoc exception types
                raise FormatError(f"MOBI extraction failed: {exc}") from exc
        epub_path = next((workdir / "mobi8").glob("*.epub"), None)
        if epub_path:
            return epub.extract_text(epub_path, max_pages, page_chars)
        html_path = workdir / "mobi7" / "book.html"
        if html_path.is_file():
            return _html_document(html_path, workdir, max_pages, page_chars)
        raise FormatError("Unsupported MOBI variant")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
