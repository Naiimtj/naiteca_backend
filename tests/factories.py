"""Builders for small but valid sample books used by the tests."""

import hashlib
import io
import struct
import zipfile
from pathlib import Path

from PIL import Image

LOREM = (
    "En un agujero en el suelo vivía un hobbit. No un agujero húmedo, sucio y repugnante, "
    "con restos de gusanos y olor a fango, ni tampoco un agujero seco, desnudo y arenoso. "
    "Era un agujero hobbit, y eso significa comodidad. "
)


def image_bytes(color: tuple[int, int, int] = (180, 60, 40), size=(600, 900), fmt: str = "JPEG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, fmt)
    return buffer.getvalue()


def make_epub(
    path: Path,
    title: str,
    authors: list[str],
    *,
    series: str | None = None,
    index: float | None = None,
    description: str | None = "<p>Una <em>gran</em> aventura.</p>",
    chapters: int = 4,
    paragraphs: int = 12,
    cover: bool = True,
    subjects: tuple[str, ...] = ("Fantástico",),
    language: str = "es",
    stylesheet: str | None = None,
    font_data: bytes | None = None,
    obfuscate_font: bool = False,
    toc_chapters: bool = False,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    creators = "".join(f'<dc:creator opf:role="aut">{name}</dc:creator>' for name in authors)
    metas = ""
    if series:
        metas += f'<meta name="calibre:series" content="{series}"/>'
    if index is not None:
        metas += f'<meta name="calibre:series_index" content="{index}"/>'
    if cover:
        metas += '<meta name="cover" content="cover-image"/>'
    manifest = ['<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>']
    if stylesheet:
        manifest.append('<item id="styles" href="Styles/style.css" media-type="text/css"/>')
    if font_data:
        manifest.append('<item id="book-font" href="Fonts/book.woff2" media-type="font/woff2"/>')
    spine = []
    if cover:
        manifest.append('<item id="cover-image" href="Images/cover.jpg" media-type="image/jpeg"/>')
        manifest.append('<item id="cover" href="Text/cover.xhtml" media-type="application/xhtml+xml"/>')
        spine.append('<itemref idref="cover"/>')
    for number in range(1, chapters + 1):
        manifest.append(f'<item id="c{number}" href="Text/cap%C3%ADtulo{number}.xhtml" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="c{number}"/>')
    opf = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="BookId" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title>{title}</dc:title>{creators}
    <dc:contributor opf:role="trl">Manuel Figueroa</dc:contributor>
    <dc:description>{(description or "").replace("<", "&lt;").replace(">", "&gt;")}</dc:description>
    <dc:publisher>Minotauro</dc:publisher>
    <dc:date>1937-09-21T00:00:00+00:00</dc:date>
    <dc:date opf:event="modification">2016-07-18</dc:date>
    <dc:language>{language}</dc:language>
    <dc:identifier id="BookId" opf:scheme="ISBN">978-84-450-7141-3</dc:identifier>
    {"".join(f"<dc:subject>{subject}</dc:subject>" for subject in subjects)}
    {metas}
  </metadata>
  <manifest>{"".join(manifest)}</manifest>
  <spine toc="ncx">{"".join(spine)}</spine>
</package>"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>",
        )
        archive.writestr("OEBPS/content.opf", opf)
        if toc_chapters:
            navpoints = "".join(
                f"""<navPoint id="navpoint-{number}" playOrder="{number}">
  <navLabel><text>Capítulo {number}</text></navLabel>
  <content src="Text/cap%C3%ADtulo{number}.xhtml#chapter-{number}"/>
</navPoint>"""
                for number in range(1, chapters + 1)
            )
            archive.writestr(
                "OEBPS/toc.ncx",
                f'<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>{navpoints}</navMap></ncx>',
            )
        else:
            archive.writestr("OEBPS/toc.ncx", "<ncx/>")
        if stylesheet:
            archive.writestr("OEBPS/Styles/style.css", stylesheet)
        if font_data:
            stored_font = font_data
            if obfuscate_font:
                key = hashlib.sha1(b"978-84-450-7141-3").digest()
                prefix = bytes(value ^ key[index % len(key)] for index, value in enumerate(font_data[:1040]))
                stored_font = prefix + font_data[1040:]
                archive.writestr(
                    "META-INF/encryption.xml",
                    """<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
  <enc:EncryptedData>
    <enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>
    <enc:CipherData><enc:CipherReference URI="OEBPS/Fonts/book.woff2"/></enc:CipherData>
  </enc:EncryptedData>
</encryption>""",
                )
            archive.writestr("OEBPS/Fonts/book.woff2", stored_font)
        if cover:
            archive.writestr("OEBPS/Images/cover.jpg", image_bytes((40, 90, 160)))
            archive.writestr(
                "OEBPS/Text/cover.xhtml",
                '<html xmlns="http://www.w3.org/1999/xhtml"><body><div>'
                '<img src="../Images/cover.jpg" alt="Portada"/></div></body></html>',
            )
        for number in range(1, chapters + 1):
            body = "".join(f"<p>{LOREM * 3}</p>" for _ in range(paragraphs))
            archive.writestr(
                f"OEBPS/Text/capítulo{number}.xhtml",
                f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml">'
                f"<head><title>Capítulo {number}</title>"
                f"{'<link rel=\"stylesheet\" href=\"../Styles/style.css\"/>' if stylesheet else ''}"
                f"<style>p{{margin:0}}</style></head>"
                f"<body>{f'<p id=\"chapter-{number}\" class=\"chapter-title\">Capítulo {number}</p>' if toc_chapters else f'<h1>Capítulo {number}</h1>'}"
                f"<p>Texto <i>en cursiva</i> y <b>negrita</b>.</p>{body}</body></html>",
            )
    return path


def make_cbz(path: Path, pages: int = 20, comicinfo: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for number in range(pages, 0, -1):
            archive.writestr(f"capitulo/{number}.jpg", image_bytes((number * 10 % 255, 120, 90), (400, 620)))
        archive.writestr("__MACOSX/._1.jpg", b"junk")
        if comicinfo:
            archive.writestr("ComicInfo.xml", comicinfo)
    return path


def make_pdf(path: Path, pages: int = 20, title: str | None = None, author: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    images = [Image.new("RGB", (595, 842), (250, 250 - number * 5, 240)) for number in range(pages)]
    options = {"save_all": True, "append_images": images[1:]}
    if title:
        options["title"] = title
    if author:
        options["author"] = author
    images[0].save(path, "PDF", **options)
    return path


def make_fb2(path: Path, title: str, author: tuple[str, str], paragraphs: int = 40) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    import base64

    cover = base64.b64encode(image_bytes((20, 120, 60))).decode()
    body = "".join(f"<p>{LOREM} <emphasis>fin</emphasis></p>" for _ in range(paragraphs))
    path.write_text(
        f"""<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">
  <description>
    <title-info>
      <genre>sf_fantasy</genre>
      <author><first-name>{author[0]}</first-name><last-name>{author[1]}</last-name></author>
      <book-title>{title}</book-title>
      <annotation><p>Primer párrafo.</p><p>Segundo párrafo.</p></annotation>
      <date value="1954-07-29">1954</date>
      <coverpage><image l:href="#cover.jpg"/></coverpage>
      <lang>es</lang>
      <sequence name="El Señor de los Anillos" number="1"/>
    </title-info>
    <publish-info><publisher>Minotauro</publisher><year>1978</year></publish-info>
  </description>
  <body><section><title><p>Libro primero</p></title>{body}</section></body>
  <binary id="cover.jpg" content-type="image/jpeg">{cover}</binary>
</FictionBook>""",
        encoding="utf-8",
    )
    return path


def make_mobi(path: Path, title: str, author: str, cover: bytes) -> Path:
    """Minimal MOBI with an EXTH header (author, updated title, cover offset)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = b"<html><body><p>Hola mundo</p></body></html>"
    records_exth = [(100, author.encode()), (503, title.encode()), (201, (0).to_bytes(4, "big"))]
    exth_body = b"".join(struct.pack(">II", kind, 8 + len(data)) + data for kind, data in records_exth)
    exth = b"EXTH" + struct.pack(">II", 12 + len(exth_body), len(records_exth)) + exth_body
    exth += b"\0" * (-len(exth) % 4)
    header_length = 232
    full_name = title.encode()
    palmdoc = struct.pack(">HHIHHHH", 1, 0, len(text), 1, 4096, 0, 0)
    mobi = bytearray(header_length)
    mobi[0:4] = b"MOBI"
    struct.pack_into(">III", mobi, 4, header_length, 2, 65001)
    struct.pack_into(">II", mobi, 84 - 16, 16 + header_length + len(exth), len(full_name))
    struct.pack_into(">I", mobi, 108 - 16, 2)
    struct.pack_into(">I", mobi, 128 - 16, 0x40)
    record0 = palmdoc + bytes(mobi) + exth + full_name + b"\0\0"
    records = [record0, text, cover]
    offset = 78 + 8 * len(records) + 2
    table = b""
    for index, record in enumerate(records):
        table += struct.pack(">IB3s", offset, 0, index.to_bytes(3, "big"))
        offset += len(record)
    header = struct.pack(
        ">32sHHIIIIII4s4sIIH", title.encode()[:31], 0, 0, 0, 0, 0, 0, 0, 0, b"BOOK", b"MOBI", 0, 0, len(records)
    )
    path.write_bytes(header + table + b"\0\0" + b"".join(records))
    return path
