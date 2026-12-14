"""EPUB 2/3 metadata, cover and text preview extraction."""

import hashlib
import posixpath
import re
import zipfile
from pathlib import Path
from urllib.parse import unquote
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeET

from app.formats.base import (
    IMAGE_EXTENSIONS,
    MAX_DOCUMENT_BYTES,
    MAX_MEMBER_BYTES,
    MAX_PREVIEW_ASSETS,
    BookMetadata,
    FormatError,
    Paginator,
    TextDocument,
)
from app.formats.html_text import (
    decode_markup,
    font_family_from_declarations,
    html_to_blocks,
)
from app.services.text import (
    clean,
    html_to_text,
    normalize_date,
    normalize_isbn,
    normalize_language,
)

_CONTRIBUTOR_ROLES = {"trl": "translators", "ill": "illustrators", "edt": "editors"}
_BARE_AMPERSAND = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
_MAX_STYLESHEET_BYTES = 2 * 1024 * 1024
_MAX_EMBEDDED_FONT_BYTES = 8 * 1024 * 1024
_MAX_EMBEDDED_FONTS_BYTES = 24 * 1024 * 1024
_MAX_EMBEDDED_FONTS = 12
_FONT_FACE = re.compile(r"@font-face\s*\{([^{}]*)\}", re.IGNORECASE | re.DOTALL)
_FONT_URL = re.compile(r"url\(\s*(['\"]?)([^)'\"]+)\1\s*\)", re.IGNORECASE)
_FONT_DESCRIPTORS = {
    "style": re.compile(r"(?:^|;)\s*font-style\s*:\s*([^;]+)", re.IGNORECASE),
    "weight": re.compile(r"(?:^|;)\s*font-weight\s*:\s*([^;]+)", re.IGNORECASE),
}
_FONT_EXTENSIONS = {".woff2", ".woff", ".ttf", ".otf"}
_IMAGE_SRC = re.compile(
    r"""<(?:\w+:)?(?:img|image)\b[^>]*?\b(?:src|xlink:href|href)\s*=\s*["']([^"']+)["']""",
    re.IGNORECASE,
)


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _attr(element: Element, name: str) -> str | None:
    for key, value in element.attrib.items():
        if key.rsplit("}", 1)[-1].lower() == name:
            return value
    return None


def parse_xml(raw: bytes) -> Element:
    try:
        return SafeET.fromstring(raw)
    except ParseError:
        text = _BARE_AMPERSAND.sub("&amp;", decode_markup(raw))
        text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
        try:
            return SafeET.fromstring(text)
        except ParseError as exc:
            raise FormatError(f"Invalid XML: {exc}") from exc


def _embedded_font_type(path: str, data: bytes) -> tuple[str, str] | None:
    if data.startswith(b"wOF2"):
        return "woff2", "font/woff2"
    if data.startswith(b"wOFF"):
        return "woff", "font/woff"
    if data.startswith(b"OTTO"):
        return "otf", "font/otf"
    if data[:4] in {b"\0\1\0\0", b"true", b"typ1"}:
        return "ttf", "font/ttf"
    extension = posixpath.splitext(path)[1].lower()
    if extension in _FONT_EXTENSIONS:
        return None
    return None


def _font_descriptor(declarations: str, name: str, default: str) -> str:
    match = _FONT_DESCRIPTORS[name].search(declarations)
    value = (match.group(1).strip().lower() if match else default)
    pattern = (
        r"(?:normal|italic|oblique)"
        if name == "style"
        else r"(?:normal|bold|[1-9]00(?:\s+[1-9]00)?)"
    )
    return value if re.fullmatch(pattern, value) else default


class EpubPackage:
    """Parsed view of an EPUB container (OPF metadata, manifest and spine)."""

    def __init__(self, archive: zipfile.ZipFile) -> None:
        self.archive = archive
        self.members = {info.filename: info for info in archive.infolist() if not info.is_dir()}
        self._lower = {name.lower(): name for name in self.members}
        self.opf_path = self._find_opf()
        self.opf_dir = posixpath.dirname(self.opf_path)
        root = parse_xml(self.read(self.opf_path, MAX_DOCUMENT_BYTES))
        self.unique_identifier = _attr(root, "unique-identifier")
        self.metadata_items: list[Element] = []
        self.manifest: dict[str, dict] = {}
        self.spine: list[str] = []
        self.toc_id: str | None = None
        self.guide: list[dict] = []
        for element in root.iter():
            name = _local(element.tag)
            if name == "metadata":
                self.metadata_items = list(element)
            elif name == "item":
                item_id = _attr(element, "id") or ""
                href = _attr(element, "href") or ""
                self.manifest[item_id] = {
                    "id": item_id,
                    "href": href,
                    "path": self.resolve(href) if href else None,
                    "media_type": (_attr(element, "media-type") or "").lower(),
                    "properties": (_attr(element, "properties") or "").lower().split(),
                }
            elif name == "spine":
                self.toc_id = _attr(element, "toc")
            elif name == "itemref":
                idref = _attr(element, "idref")
                if idref:
                    self.spine.append(idref)
            elif name == "reference":
                self.guide.append(
                    {"type": (_attr(element, "type") or "").lower(), "href": _attr(element, "href")}
                )
        self.obfuscated_fonts = self._obfuscated_fonts()

    def _find_opf(self) -> str:
        container = self._lower.get("meta-inf/container.xml")
        if container:
            try:
                root = parse_xml(self.read(container, MAX_DOCUMENT_BYTES))
                for element in root.iter():
                    if _local(element.tag) == "rootfile":
                        path = self.resolve(_attr(element, "full-path") or "", base_dir="")
                        if path:
                            return path
            except FormatError:
                pass
        for name in self.members:
            if name.lower().endswith(".opf"):
                return name
        raise FormatError("EPUB without OPF package")

    def resolve(self, href: str, base_dir: str | None = None) -> str | None:
        base = self.opf_dir if base_dir is None else base_dir
        target = posixpath.normpath(posixpath.join(base, unquote(href.split("#")[0]))).lstrip("/")
        if target in self.members:
            return target
        return self._lower.get(target.lower())

    def read(self, name: str, limit: int = MAX_MEMBER_BYTES) -> bytes:
        info = self.members.get(name)
        if info is None:
            raise FormatError(f"Missing member {name}")
        if info.file_size > limit:
            raise FormatError(f"Member too large: {name}")
        return self.archive.read(info)

    def _obfuscated_fonts(self) -> dict[str, bytes]:
        identifier = next(
            (
                clean(element.text)
                for element in self.metadata_items
                if _local(element.tag) == "identifier"
                and _attr(element, "id") == self.unique_identifier
                and clean(element.text)
            ),
            None,
        )
        encryption_path = self._lower.get("meta-inf/encryption.xml")
        if not identifier or not encryption_path:
            return {}
        try:
            encryption = parse_xml(self.read(encryption_path, MAX_DOCUMENT_BYTES))
        except FormatError:
            return {}
        key = hashlib.sha1(identifier.encode("utf-8")).digest()
        obfuscated: dict[str, bytes] = {}
        for element in encryption.iter():
            if _local(element.tag) != "encrypteddata":
                continue
            method = next(
                (_attr(child, "algorithm") for child in element.iter() if _local(child.tag) == "encryptionmethod"),
                None,
            )
            reference = next(
                (_attr(child, "uri") for child in element.iter() if _local(child.tag) == "cipherreference"),
                None,
            )
            if method != "http://www.idpf.org/2008/embedding" or not reference:
                continue
            path = self.resolve(reference, base_dir="")
            if path:
                obfuscated[path] = key
        return obfuscated

    def read_font(self, name: str, limit: int) -> bytes:
        data = self.read(name, limit)
        key = self.obfuscated_fonts.get(name)
        if key is None:
            return data
        prefix = min(1040, len(data))
        restored = bytes(
            value ^ key[index % len(key)] for index, value in enumerate(data[:prefix])
        )
        return restored + data[prefix:]

    def _first_image_in(self, document_path: str | None) -> str | None:
        if not document_path:
            return None
        if document_path.lower().endswith(IMAGE_EXTENSIONS):
            return document_path
        try:
            markup = decode_markup(self.read(document_path, MAX_DOCUMENT_BYTES))
        except FormatError:
            return None
        match = _IMAGE_SRC.search(markup)
        return self.resolve(match.group(1), posixpath.dirname(document_path)) if match else None

    def cover_path(self) -> str | None:
        images = [item for item in self.manifest.values() if item["media_type"].startswith("image/")]
        for item in images:
            if "cover-image" in item["properties"] and item["path"]:
                return item["path"]
        cover_id = next(
            (
                _attr(element, "content")
                for element in self.metadata_items
                if _local(element.tag) == "meta" and (_attr(element, "name") or "").lower() == "cover"
            ),
            None,
        )
        if cover_id:
            item = self.manifest.get(cover_id)
            if item and item["path"] and item["media_type"].startswith("image/"):
                return item["path"]
            resolved = self.resolve(cover_id)
            if resolved and resolved.lower().endswith(IMAGE_EXTENSIONS):
                return resolved
        for reference in self.guide:
            if reference["type"] == "cover" and reference["href"]:
                found = self._first_image_in(self.resolve(reference["href"]))
                if found:
                    return found
        for item in images:
            if "cover" in f"{item['id']} {item['href']}".lower() and item["path"]:
                return item["path"]
        if self.spine:
            first = self.manifest.get(self.spine[0])
            return self._first_image_in(first["path"] if first else None)
        return None

    def chapter_targets(self) -> dict[str, dict[str | None, tuple[int, str | None]]]:
        toc = self.manifest.get(self.toc_id or "")
        if toc is None:
            toc = next(
                (
                    item
                    for item in self.manifest.values()
                    if "nav" in item["properties"]
                    or item["media_type"] == "application/x-dtbncx+xml"
                ),
                None,
            )
        if toc is None or toc["path"] is None:
            return {}
        try:
            root = parse_xml(self.read(toc["path"], MAX_DOCUMENT_BYTES))
        except FormatError:
            return {}
        targets: dict[str, dict[str | None, tuple[int, str | None]]] = {}

        def add_target(src: str | None, level: int, label: str | None) -> None:
            if not src:
                return
            href, separator, fragment = src.partition("#")
            path = self.resolve(
                href.split("?", 1)[0], posixpath.dirname(toc["path"])
            )
            if not path:
                return
            anchor = unquote(fragment) if separator else None
            levels = targets.setdefault(path, {})
            candidate_level = max(1, min(level, 6))
            current = levels.get(anchor)
            if current is None or candidate_level < current[0]:
                levels[anchor] = (candidate_level, label or None)

        if toc["media_type"] == "application/x-dtbncx+xml" or toc["path"].lower().endswith(".ncx"):
            nav_map = next(
                (element for element in root.iter() if _local(element.tag) == "navmap"),
                None,
            )

            def visit_ncx(points: list[Element], level: int) -> None:
                for point in points:
                    content = next(
                        (child for child in point if _local(child.tag) == "content"),
                        None,
                    )
                    nav_label = next(
                        (child for child in point if _local(child.tag) == "navlabel"),
                        None,
                    )
                    label = (
                        re.sub(r"\s+", " ", "".join(nav_label.itertext())).strip()
                        if nav_label is not None
                        else None
                    )
                    add_target(
                        _attr(content, "src") if content is not None else None,
                        level,
                        label,
                    )
                    visit_ncx(
                        [child for child in point if _local(child.tag) == "navpoint"],
                        level + 1,
                    )

            if nav_map is not None:
                visit_ncx(
                    [child for child in nav_map if _local(child.tag) == "navpoint"],
                    1,
                )
        else:
            nav = next(
                (
                    element
                    for element in root.iter()
                    if _local(element.tag) == "nav"
                    and "toc" in (_attr(element, "type") or "").lower().split()
                ),
                None,
            )
            if nav is not None:
                def visit_list(node: Element, level: int) -> None:
                    for child in node:
                        if _local(child.tag) != "li":
                            continue
                        anchor = next(
                            (item for item in child if _local(item.tag) == "a"),
                            None,
                        )
                        label = (
                            re.sub(r"\s+", " ", "".join(anchor.itertext())).strip()
                            if anchor is not None
                            else None
                        )
                        add_target(
                            _attr(anchor, "href") if anchor is not None else None,
                            level,
                            label,
                        )
                        nested = next(
                            (item for item in child if _local(item.tag) in {"ol", "ul"}),
                            None,
                        )
                        if nested is not None:
                            visit_list(nested, level + 1)

                root_list = next(
                    (item for item in nav.iter() if _local(item.tag) in {"ol", "ul"}),
                    None,
                )
                if root_list is not None:
                    visit_list(root_list, 1)
        return targets

    def stylesheets(self) -> list[tuple[str, str]]:
        styles: list[tuple[str, str]] = []
        total = 0
        for item in self.manifest.values():
            path = item["path"]
            if not path or (
                item["media_type"] != "text/css"
                and not path.lower().endswith(".css")
            ):
                continue
            try:
                raw = self.read(path, MAX_DOCUMENT_BYTES)
            except FormatError:
                continue
            if total + len(raw) > _MAX_STYLESHEET_BYTES:
                break
            styles.append((path, decode_markup(raw)))
            total += len(raw)
        return styles

    def stylesheet_text(self) -> str:
        return "\n".join(css for _path, css in self.stylesheets())

    def embedded_fonts(self, stylesheets: list[tuple[str, str]]) -> list[dict]:
        fonts: list[dict] = []
        seen: set[tuple[str, str, str, str]] = set()
        total = 0
        for stylesheet_path, css in stylesheets:
            for block in _FONT_FACE.findall(css):
                family_list = font_family_from_declarations(block)
                if not family_list:
                    continue
                family = family_list.split(",", 1)[0].strip().strip("\"'")
                for match in _FONT_URL.finditer(block):
                    source = unquote(match.group(2).strip())
                    if source.startswith(("data:", "http:", "https:", "//")):
                        continue
                    path = self.resolve(source, posixpath.dirname(stylesheet_path))
                    if (
                        not path
                        or posixpath.splitext(path)[1].lower() not in _FONT_EXTENSIONS
                    ):
                        continue
                    style = _font_descriptor(block, "style", "normal")
                    weight = _font_descriptor(block, "weight", "normal")
                    descriptor = (path, family, style, weight)
                    if descriptor in seen:
                        continue
                    try:
                        data = self.read_font(path, _MAX_EMBEDDED_FONT_BYTES)
                    except FormatError:
                        continue
                    font_type = _embedded_font_type(path, data)
                    if font_type is None or total + len(data) > _MAX_EMBEDDED_FONTS_BYTES:
                        continue
                    font_format, media_type = font_type
                    fonts.append({
                        "family": family,
                        "data": data,
                        "style": style,
                        "weight": weight,
                        "format": font_format,
                        "media_type": media_type,
                    })
                    seen.add(descriptor)
                    total += len(data)
                    break
                if len(fonts) >= _MAX_EMBEDDED_FONTS:
                    return fonts
        return fonts

    def metadata(self) -> BookMetadata:
        meta = BookMetadata()
        refines: dict[str, dict[str, str]] = {}
        for element in self.metadata_items:
            target = _attr(element, "refines")
            prop = _attr(element, "property")
            if _local(element.tag) == "meta" and target and prop:
                refines.setdefault(target.lstrip("#"), {})[prop.lower()] = clean(element.text)

        tags: list[str] = []
        collections: dict[str, str] = {}
        for element in self.metadata_items:
            name = _local(element.tag)
            text = clean(element.text)
            element_id = _attr(element, "id") or ""
            if name == "title" and text and not meta.title:
                meta.title = text[:500]
            elif name in ("creator", "contributor") and text:
                role = (_attr(element, "role") or refines.get(element_id, {}).get("role") or "").lower()
                if name == "creator" and role in ("", "aut"):
                    if text not in meta.authors:
                        meta.authors.append(text)
                elif role in _CONTRIBUTOR_ROLES:
                    meta.contributors.setdefault(_CONTRIBUTOR_ROLES[role], []).append(text)
            elif name == "description" and element.text:
                meta.description = html_to_text(element.text)
            elif name == "publisher" and text:
                meta.publisher = text[:255]
            elif name == "language" and not meta.language:
                meta.language = normalize_language(text)
            elif name == "date" and not meta.published:
                event = (_attr(element, "event") or "").lower()
                if event in ("", "publication", "original-publication", "issued"):
                    meta.published = normalize_date(text)
            elif name == "identifier" and not meta.isbn:
                scheme = (_attr(element, "scheme") or "").lower()
                if scheme == "isbn" or "isbn" in text.lower():
                    meta.isbn = normalize_isbn(text.rsplit(":", 1)[-1])
            elif name == "subject" and text and text not in tags:
                tags.append(text[:120])
            elif name == "meta":
                meta_name = (_attr(element, "name") or "").lower()
                content = clean(_attr(element, "content"))
                prop = (_attr(element, "property") or "").lower()
                if meta_name == "calibre:series" and content:
                    meta.series_name = content[:255]
                elif meta_name == "calibre:series_index" and content:
                    meta.series_index = _as_float(content)
                elif prop == "belongs-to-collection" and text:
                    collections[element_id] = text
        if not meta.series_name and collections:
            element_id, name = next(iter(collections.items()))
            meta.series_name = name[:255]
            meta.series_index = _as_float(refines.get(element_id, {}).get("group-position"))
        meta.tags = tags[:20]
        return meta


def _as_float(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None


def read_metadata(path: Path) -> BookMetadata:
    try:
        with zipfile.ZipFile(path) as archive:
            package = EpubPackage(archive)
            meta = package.metadata()
            cover = package.cover_path()
            if cover:
                try:
                    meta.cover = package.read(cover)
                except FormatError:
                    meta.cover = None
            return meta
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise FormatError(str(exc)) from exc


def extract_package_text(package: EpubPackage, max_pages: int, page_chars: int) -> TextDocument:
    paginator = Paginator(max_pages, page_chars)
    stylesheets = package.stylesheets()
    stylesheet = "\n".join(css for _path, css in stylesheets)
    chapter_targets = package.chapter_targets()
    for idref in package.spine:
        if paginator.full:
            break
        item = package.manifest.get(idref)
        if not item or not item["path"]:
            continue
        if "html" not in item["media_type"] and not item["path"].lower().endswith(
            (".xhtml", ".html", ".htm")
        ):
            continue
        try:
            raw = package.read(item["path"], MAX_DOCUMENT_BYTES)
        except FormatError:
            continue
        paginator.add_document(
            html_to_blocks(
                decode_markup(raw),
                posixpath.dirname(item["path"]),
                stylesheet,
                chapter_targets.get(item["path"], {}),
            )
        )
    pages = paginator.finish()
    assets = _bind_assets(pages, package.resolve, package.read)
    return TextDocument(
        pages=[page for page in pages if page],
        assets=assets,
        fonts=package.embedded_fonts(stylesheets),
    )


def _bind_assets(pages: list[list[dict]], resolve, read) -> list[bytes]:
    """Replace image ``src`` references with indexes into the returned asset list."""
    assets: list[bytes] = []
    seen: dict[str, int] = {}
    for page in pages:
        bound = []
        for block in page:
            if block["type"] != "img":
                bound.append(block)
                continue
            path = resolve(block["src"], "")
            if path and path not in seen and len(assets) < MAX_PREVIEW_ASSETS:
                try:
                    assets.append(read(path, 15 * 1024 * 1024))
                    seen[path] = len(assets) - 1
                except FormatError:
                    pass
            if path in seen:
                bound.append({"type": "img", "asset": seen[path]})
        page[:] = bound
    return assets


def extract_text(path: Path, max_pages: int, page_chars: int) -> TextDocument:
    try:
        with zipfile.ZipFile(path) as archive:
            return extract_package_text(EpubPackage(archive), max_pages, page_chars)
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise FormatError(str(exc)) from exc
