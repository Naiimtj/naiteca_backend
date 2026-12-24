"""Comic archives: CBZ (zipfile) and CBR/CB7/CBT (libarchive, RAR4/RAR5/7z/tar)."""

import io
import posixpath
import zipfile
from collections.abc import Iterator
from pathlib import Path

import libarchive
from PIL import Image

from app.formats.base import IMAGE_EXTENSIONS, MAX_MEMBER_BYTES, BookMetadata, FormatError
from app.formats.epub import _local, parse_xml
from app.services.text import (
    clean,
    html_to_text,
    natural_key,
    normalize_date,
    normalize_language,
)

_COMICINFO_MAX = 1024 * 1024
_IMAGE_HEADER_INITIAL = 4096
_IMAGE_HEADER_MAX = 256 * 1024


def _is_page(name: str) -> bool:
    lower = name.lower()
    base = posixpath.basename(lower)
    return lower.endswith(IMAGE_EXTENSIONS) and not base.startswith(".") and "__macosx" not in lower


def _entry_name(entry: libarchive.ArchiveEntry) -> str:
    name = entry.pathname
    return name.decode("cp1252", "replace") if isinstance(name, bytes) else name or ""


def _zip_pages(archive: zipfile.ZipFile) -> list[str]:
    return sorted(filter(_is_page, archive.namelist()), key=natural_key)


def _scan(path: Path) -> tuple[list[str], bytes | None]:
    """Return the naturally sorted page names and the raw ComicInfo.xml (if any)."""
    names: list[str] = []
    comicinfo: bytes | None = None
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    if posixpath.basename(info.filename).lower() == "comicinfo.xml":
                        if info.file_size <= _COMICINFO_MAX:
                            comicinfo = archive.read(info)
                    elif _is_page(info.filename):
                        names.append(info.filename)
        else:
            with libarchive.file_reader(str(path)) as archive:
                for entry in archive:
                    if not entry.isfile:
                        continue
                    name = _entry_name(entry)
                    if posixpath.basename(name).lower() == "comicinfo.xml":
                        if (entry.size or 0) <= _COMICINFO_MAX:
                            comicinfo = b"".join(entry.get_blocks())
                    elif _is_page(name):
                        names.append(name)
    except (zipfile.BadZipFile, libarchive.ArchiveError, OSError) as exc:
        raise FormatError(str(exc)) from exc
    return sorted(names, key=natural_key), comicinfo


def _read(path: Path, wanted: set[str]) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                for name in wanted:
                    info = archive.getinfo(name)
                    if info.file_size <= MAX_MEMBER_BYTES:
                        found[name] = archive.read(info)
        else:
            with libarchive.file_reader(str(path)) as archive:
                for entry in archive:
                    name = _entry_name(entry)
                    if entry.isfile and name in wanted and (entry.size or 0) <= MAX_MEMBER_BYTES:
                        found[name] = b"".join(entry.get_blocks())
                        if len(found) == len(wanted):
                            break
    except (zipfile.BadZipFile, KeyError, libarchive.ArchiveError, OSError) as exc:
        raise FormatError(str(exc)) from exc
    return found


def _people(value: str | None) -> list[str]:
    return [clean(name) for name in (value or "").split(",") if clean(name)]


def _comicinfo(raw: bytes) -> BookMetadata:
    root = parse_xml(raw)
    fields = {_local(element.tag): clean(element.text) for element in root}
    meta = BookMetadata()
    series, number = fields.get("series"), fields.get("number")
    meta.title = fields.get("title") or (f"{series} #{number}" if series and number else series)
    meta.series_name = series or None
    try:
        meta.series_index = float(number) if number else None
    except ValueError:
        meta.series_index = None
    meta.authors = _people(fields.get("writer"))
    artists = _people(fields.get("penciller")) + _people(fields.get("inker"))
    if artists:
        meta.contributors["artists"] = list(dict.fromkeys(artists))
    if fields.get("translator"):
        meta.contributors["translators"] = _people(fields.get("translator"))
    meta.description = html_to_text(fields.get("summary"))
    meta.publisher = fields.get("publisher") or None
    year, month, day = fields.get("year"), fields.get("month"), fields.get("day")
    if year:
        parts = [year] + [part.zfill(2) for part in (month, day) if part]
        meta.published = normalize_date("-".join(parts))
    meta.tags = list(dict.fromkeys(_people(fields.get("genre")) + _people(fields.get("tags"))))[:20]
    meta.language = normalize_language(fields.get("languageiso"))
    return meta


def read_metadata(path: Path) -> BookMetadata:
    pages, comicinfo = _scan(path)
    meta = BookMetadata()
    if comicinfo:
        try:
            meta = _comicinfo(comicinfo)
        except FormatError:
            meta = BookMetadata()
    meta.page_count = len(pages)
    if pages:
        meta.cover = _read(path, {pages[0]}).get(pages[0])
    return meta


def _dimensions(data: bytes) -> tuple[int, int] | None:
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            return (width, height) if width > 0 and height > 0 else None
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def _zip_dimensions(archive: zipfile.ZipFile, name: str) -> list[int] | None:
    try:
        with archive.open(name) as member:
            header = member.read(_IMAGE_HEADER_INITIAL)
            size = _dimensions(header)
            if size is None and len(header) == _IMAGE_HEADER_INITIAL:
                size = _dimensions(header + member.read(_IMAGE_HEADER_MAX - len(header)))
    except (KeyError, OSError, RuntimeError):
        return None
    return list(size) if size else None


def page_dimensions(path: Path) -> list[list[int] | None]:
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                return [_zip_dimensions(archive, name) for name in _zip_pages(archive)]
        pages, _ = _scan(path)
        positions = {name: index for index, name in enumerate(pages)}
        dimensions: list[list[int] | None] = [None] * len(pages)
        with libarchive.file_reader(str(path)) as archive:
            for entry in archive:
                if not entry.isfile:
                    continue
                name = _entry_name(entry)
                index = positions.get(name)
                if index is None:
                    continue
                prefix = bytearray()
                for block in entry.get_blocks():
                    prefix.extend(block[: _IMAGE_HEADER_MAX - len(prefix)])
                    if len(prefix) >= _IMAGE_HEADER_MAX:
                        break
                size = _dimensions(bytes(prefix))
                dimensions[index] = list(size) if size else None
    except (zipfile.BadZipFile, libarchive.ArchiveError, OSError) as exc:
        raise FormatError(str(exc)) from exc
    return dimensions


def page_count(path: Path) -> int:
    return len(_scan(path)[0])


def page_sources(path: Path) -> list[str]:
    return _scan(path)[0]


def page_source(path: Path, number: int) -> str | None:
    pages = page_sources(path)
    return pages[number - 1] if 1 <= number <= len(pages) else None


def iter_page_members(path: Path) -> Iterator[tuple[int, str, bytes]]:
    pages = page_sources(path)
    positions = {name: index for index, name in enumerate(pages, start=1)}
    if zipfile.is_zipfile(path):
        try:
            with zipfile.ZipFile(path) as archive:
                for name in pages:
                    info = archive.getinfo(name)
                    if info.file_size > MAX_MEMBER_BYTES:
                        raise FormatError("Página de cómic demasiado grande.")
                    yield positions[name], name, archive.read(name)
            return
        except (zipfile.BadZipFile, KeyError, OSError) as exc:
            raise FormatError(str(exc)) from exc
    try:
        with libarchive.file_reader(str(path)) as archive:
            for entry in archive:
                if not entry.isfile:
                    continue
                name = _entry_name(entry)
                number = positions.get(name)
                if number is None:
                    continue
                chunks = []
                size = 0
                for block in entry.get_blocks():
                    size += len(block)
                    if size > MAX_MEMBER_BYTES:
                        raise FormatError("Página de cómic demasiado grande.")
                    chunks.append(block)
                yield number, name, b"".join(chunks)
    except (libarchive.ArchiveError, OSError) as exc:
        raise FormatError(str(exc)) from exc


def _page_data(path: Path, indices: list[int]) -> dict[int, bytes]:
    if zipfile.is_zipfile(path):
        try:
            with zipfile.ZipFile(path) as archive:
                pages = _zip_pages(archive)
                return {
                    index: archive.read(pages[index]) for index in indices
                    if 0 <= index < len(pages) and archive.getinfo(pages[index]).file_size <= MAX_MEMBER_BYTES
                }
        except (zipfile.BadZipFile, KeyError, OSError, RuntimeError) as exc:
            raise FormatError(str(exc)) from exc
    pages, _ = _scan(path)
    wanted = {index: pages[index] for index in indices if 0 <= index < len(pages)}
    data = _read(path, set(wanted.values()))
    return {index: data[name] for index, name in wanted.items() if name in data}


def render_pages(path: Path, indices: list[int], width: int) -> dict[int, Image.Image]:
    images: dict[int, Image.Image] = {}
    for index, data in _page_data(path, indices).items():
        try:
            image = Image.open(io.BytesIO(data))
            if image.format == "JPEG" and width > 0:
                image.draft("RGB", (width, 1))
            image.load()
            images[index] = image
        except (OSError, Image.DecompressionBombError):
            continue
    return images
