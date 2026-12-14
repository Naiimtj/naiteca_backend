"""Fixed-layout EPUB delivery for comic archives synchronized to Kobo."""

import hashlib
import io
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import zipfile
from PIL import Image, ImageOps

from app.config import get_settings
from app.formats import comic
from app.formats.base import FormatError
from app.models import Book
from app.services.paths import book_file

_CACHE_VERSION = "kobo-comic-epub-1"
_LOCKS: dict[int, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(book_id: int) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(book_id, threading.Lock())


def epub_page_source(number: int) -> str:
    return f"Text/page_{number:04d}.xhtml"


def download_name(book: Book) -> str:
    return f"{Path(book.filename).stem}.epub"


def _cache_revision(book: Book) -> str:
    values = (
        _CACHE_VERSION,
        book.id,
        book.file_size,
        book.file_mtime,
        book.content_hash,
        book.title,
        book.updated_at,
        book.version_language,
        book.series_index,
        book.series_index_end,
        tuple(author.name for author in book.authors),
    )
    return hashlib.sha256("|".join(str(value) for value in values).encode()).hexdigest()[:24]


def _image_payload(data: bytes) -> tuple[bytes, str, str, int, int]:
    try:
        with Image.open(io.BytesIO(data)) as original:
            image_format = original.format
            width, height = original.size
            if image_format == "JPEG":
                return data, "jpg", "image/jpeg", width, height
            if image_format == "PNG":
                return data, "png", "image/png", width, height
            image = ImageOps.exif_transpose(original).convert("RGBA")
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=image.getchannel("A"))
            output = io.BytesIO()
            background.save(output, "JPEG", quality=90, optimize=True)
            return output.getvalue(), "jpg", "image/jpeg", width, height
    except (OSError, Image.DecompressionBombError) as exc:
        raise FormatError("No se pudo leer una página del cómic.") from exc


def _container_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="EPUB/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""


def _metadata_xml(book: Book) -> str:
    language = escape(book.language or book.version_language)
    title = escape(book.title)
    creators = "".join(
        f"    <dc:creator>{escape(author.name)}</dc:creator>\n"
        for author in book.authors
    )
    modified = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    series = ""
    if book.collection is not None:
        series = f'    <meta name="calibre:series" content={quoteattr(book.collection.name)}/>' + "\n"
        if book.series_index is not None:
            series += (
                f'    <meta name="calibre:series_index" content={quoteattr(str(book.series_index))}/>'
                + "\n"
            )
    return f"""    <dc:identifier id="book-id">naiteca-kobo-{book.id}</dc:identifier>
    <dc:title>{title}</dc:title>
    <dc:language>{language}</dc:language>
{creators}    <meta property="dcterms:modified">{modified}</meta>
    <meta property="rendition:layout">pre-paginated</meta>
    <meta property="rendition:orientation">auto</meta>
    <meta property="rendition:spread">auto</meta>
{series}"""


def _page_xml(source: str, width: int, height: int, number: int) -> str:
    title = f"Página {number}"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" lang="es">
<head>
  <title>{title}</title>
  <meta name="viewport" content="width={width}, height={height}"/>
  <style>html,body{{margin:0;padding:0;width:100%;height:100%;background:#fff}}img{{display:block;width:100%;height:100%;object-fit:contain}}</style>
</head>
<body><img src="{source}" alt="{title}"/></body>
</html>"""


def _build_epub(book: Book, source_path: Path, target: Path) -> None:
    page_names = comic.page_sources(source_path)
    if not page_names:
        raise FormatError("El cómic no contiene páginas.")
    total = len(page_names)
    manifest = ['    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>']
    spine = []
    page_metadata: dict[int, tuple[str, str]] = {}
    for number in range(1, total + 1):
        manifest.append(
            f'    <item id="page-{number:04d}" href="Text/page_{number:04d}.xhtml" '
            'media-type="application/xhtml+xml" properties="rendition:layout-pre-paginated"/>'
        )
        spine.append(f'    <itemref idref="page-{number:04d}"/>')

    with zipfile.ZipFile(target, "w", allowZip64=True) as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr(
            "META-INF/container.xml",
            _container_xml(),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        for number, _name, raw in comic.iter_page_members(source_path):
            if number in page_metadata:
                raise FormatError("El cómic contiene miembros duplicados.")
            payload, extension, media_type, width, height = _image_payload(raw)
            image_href = f"Images/page_{number:04d}.{extension}"
            page_metadata[number] = (image_href, media_type)
            archive.writestr(
                f"EPUB/{image_href}",
                payload,
                compress_type=zipfile.ZIP_DEFLATED,
            )
            archive.writestr(
                f"EPUB/Text/page_{number:04d}.xhtml",
                _page_xml(f"../{image_href}", width, height, number),
                compress_type=zipfile.ZIP_DEFLATED,
            )
        if len(page_metadata) != total:
            raise FormatError("No se pudieron leer todas las páginas del cómic.")
        for number, (image_href, media_type) in sorted(page_metadata.items()):
            manifest.append(
                f'    <item id="image-{number:04d}" href="{image_href}" media-type="{media_type}"'
                + (" properties=\"cover-image\"" if number == 1 else "")
                + "/>"
            )
        package = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id" prefix="rendition: http://www.idpf.org/vocab/rendition/#">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
{_metadata_xml(book)}  </metadata>
  <manifest>
{chr(10).join(manifest)}
  </manifest>
  <spine page-progression-direction="ltr">
{chr(10).join(spine)}
  </spine>
</package>"""
        archive.writestr("EPUB/content.opf", package, compress_type=zipfile.ZIP_DEFLATED)
        nav_items = "\n".join(
            f'      <li><a href="Text/page_{number:04d}.xhtml">Página {number}</a></li>'
            for number in range(1, total + 1)
        )
        archive.writestr(
            "EPUB/nav.xhtml",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="es">
<head><title>Índice</title></head>
<body><nav epub:type="toc" id="toc"><ol>
{nav_items}
</ol></nav></body></html>""",
            compress_type=zipfile.ZIP_DEFLATED,
        )


def epub_path(book: Book) -> Path:
    source = book_file(book)
    root = get_settings().cache_dir / "kobo-comics" / str(book.id)
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{_cache_revision(book)}.epub"
    if target.is_file():
        return target
    with _lock_for(book.id):
        if target.is_file():
            return target
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            _build_epub(book, source, temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    return target
