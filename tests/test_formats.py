from app import formats
from app.formats.base import Paginator
from app.formats.html_text import html_to_blocks
from tests import factories


def test_html_text_preserves_safe_source_font_families():
    blocks = html_to_blocks(
        """
        <html><head><style>
          body { font-family: Georgia, serif; }
          .codigo { font-family: monospace; }
        </style></head><body>
          <p>Texto normal.</p><p class="codigo">código literal</p>
        </body></html>
        """
    )
    assert blocks == [
        {"type": "p", "runs": [{"t": "Texto normal.", "f": "Georgia, serif"}]},
        {"type": "p", "runs": [{"t": "código literal", "f": "monospace"}]},
    ]


def test_html_text_preserves_source_layout_special_fonts_and_notes():
    blocks = html_to_blocks(
        """
        <style>
          .title { font-family: 'D-DIN', sans-serif; font-size: 1.5em;
                   font-weight: bold; text-align: center; }
          .cap { float: left; font-family: ZallmanCaps, serif; font-size: 2.5em;
                 font-weight: 100; }
          .ref { font-size: 58%; vertical-align: super; }
          .page-break { page-break-before: always; }
          .note { font-family: 'D-DIN'; font-size: .75em; font-style: italic; }
        </style>
        <p class="title">Oración <span class="cap">A</span>
          <a href="#nota" role="doc-noteref">*</a>
        </p>
        <div class="page-break"></div><br/><br/>
        <aside id="nota" role="doc-footnote">
          <p class="note">Referencia de la nota.</p>
        </aside>
        """
    )

    title = blocks[0]
    assert title["align"] == "center"
    assert title["keep_next"] is True
    assert all(
        "runs" not in block or all(run["t"].strip() for run in block["runs"])
        for block in blocks
    )
    assert title["runs"][0] == {
        "t": "Oración ", "f": "D-DIN, sans-serif", "b": True, "s": 1.5,
    }
    assert title["runs"][1] == {
        "t": "A", "f": "ZallmanCaps, serif", "w": 100, "s": 3.75, "drop": True,
    }
    assert next(run for run in title["runs"] if run.get("link"))["link"] == "nota"
    assert blocks[1] == {"type": "break"}
    note = blocks[2]
    assert note["type"] == "note" and note["id"] == "nota"
    assert note["runs"][0]["i"] is True
    assert note["runs"][0]["s"] == 0.75


def test_html_text_uses_document_heading_target_only_once():
    blocks = html_to_blocks(
        """
        <body><h1>Título</h1><p>Primer párrafo.</p><p>Segundo párrafo.</p></body>
        """,
        heading_targets={None: (1, "Capítulo completo")},
    )

    assert blocks == [
        {
            "type": "h",
            "level": 1,
            "chapter": "Capítulo completo",
            "runs": [{"t": "Título"}],
        },
        {"type": "p", "runs": [{"t": "Primer párrafo."}]},
        {"type": "p", "runs": [{"t": "Segundo párrafo."}]},
    ]


def test_paginator_keeps_source_page_breaks_and_document_starts():
    paginator = Paginator(max_pages=20, page_chars=400)
    first = {"type": "p", "runs": [{"t": "Primero"}]}
    after_break = {"type": "p", "runs": [{"t": "Segundo"}]}
    next_document = {"type": "p", "runs": [{"t": "Tercero"}]}
    paginator.add_document([first, {"type": "break"}, after_break])
    paginator.add_document([next_document])

    assert paginator.finish() == [
        [first],
        [{**after_break, "break_before": True}],
        [{**next_document, "break_before": True}],
    ]


def test_epub_metadata_cover_and_text(tmp_path):
    path = factories.make_epub(
        tmp_path / "libro.epub", "El Hobbit", ["J. R. R. Tolkien"], series="Legendarium", index=4
    )
    meta = formats.read_metadata(path, "epub")
    assert meta.title == "El Hobbit"
    assert meta.authors == ["J. R. R. Tolkien"]
    assert meta.contributors == {"translators": ["Manuel Figueroa"]}
    assert meta.description == "Una gran aventura."
    assert meta.publisher == "Minotauro"
    assert meta.published == "1937-09-21"
    assert meta.language == "es"
    assert meta.isbn == "9788445071413"
    assert (meta.series_name, meta.series_index) == ("Legendarium", 4.0)
    assert meta.tags == ["Fantástico"]
    assert meta.cover and meta.cover.startswith(b"\xff\xd8")

    document = formats.extract_text(path, "epub", max_pages=15, page_chars=1400)
    assert 1 < len(document.pages) <= 15
    assert document.pages[0] == [{"type": "img", "asset": 0}]
    assert len(document.assets) == 1
    heading = document.pages[1][0]
    assert heading["type"] == "h" and heading["runs"][0]["t"] == "Capítulo 1"
    runs = document.pages[1][1]["runs"]
    assert {"t": "en cursiva", "i": True} in runs and {"t": "negrita", "b": True} in runs
    assert all("<" not in run["t"] for page in document.pages for block in page for run in block.get("runs", []))


def test_epub_uses_ncx_targets_as_structured_chapters(tmp_path):
    path = factories.make_epub(
        tmp_path / "capitulos-toc.epub",
        "Libro con índice",
        ["Autora"],
        chapters=2,
        paragraphs=0,
        cover=False,
        toc_chapters=True,
    )

    document = formats.extract_text(path, "epub", max_pages=5, page_chars=1400)
    headings = [
        (block["runs"][0]["t"], block.get("level"), block.get("chapter"))
        for page in document.pages
        for block in page
        if block["type"] == "h"
    ]

    assert headings == [
        ("Capítulo 1", 1, "Capítulo 1"),
        ("Capítulo 2", 1, "Capítulo 2"),
    ]


def test_epub_preserves_font_family_from_linked_stylesheet(tmp_path):
    path = factories.make_epub(
        tmp_path / "fuentes.epub",
        "Libro con fuente",
        ["Autora"],
        chapters=1,
        paragraphs=0,
        cover=False,
        stylesheet="body { font-family: 'Book Serif', Georgia, serif; }",
    )

    document = formats.extract_text(path, "epub", max_pages=5, page_chars=1400)
    prose = document.pages[0][1]
    assert prose["runs"][0]["f"] == '"Book Serif", Georgia, serif'


def test_epub_extracts_embedded_font_from_font_face(tmp_path):
    font_data = b"wOF2" + b"font-signature" * 8
    path = factories.make_epub(
        tmp_path / "fuente-incrustada.epub",
        "Libro con fuente incrustada",
        ["Autora"],
        chapters=1,
        paragraphs=0,
        cover=False,
        stylesheet="""
          @font-face {
            font-family: 'Book Serif';
            src: url('../Fonts/book.woff2') format('woff2');
            font-style: normal;
            font-weight: 400;
          }
          body { font-family: 'Book Serif', Georgia, serif; }
        """,
        font_data=font_data,
    )

    document = formats.extract_text(path, "epub", max_pages=5, page_chars=1400)
    assert document.fonts == [{
        "family": "Book Serif",
        "data": font_data,
        "style": "normal",
        "weight": "400",
        "format": "woff2",
        "media_type": "font/woff2",
    }]


def test_epub_deobfuscates_idpf_embedded_fonts_before_validation(tmp_path):
    font_data = b"wOF2" + b"obfuscated-font" * 90
    path = factories.make_epub(
        tmp_path / "fuente-idpf.epub",
        "Libro con fuente IDPF",
        ["Autora"],
        chapters=1,
        paragraphs=0,
        cover=False,
        stylesheet="""
          @font-face { font-family: 'Book Serif'; src: url('../Fonts/book.woff2') format('woff2'); }
          body { font-family: 'Book Serif'; }
        """,
        font_data=font_data,
        obfuscate_font=True,
    )

    document = formats.extract_text(path, "epub", max_pages=5, page_chars=1400)
    assert document.fonts[0]["data"] == font_data


def test_epub_rejects_remote_and_invalid_embedded_fonts(tmp_path):
    path = factories.make_epub(
        tmp_path / "fuente-no-valida.epub",
        "Libro sin fuente segura",
        ["Autora"],
        chapters=1,
        paragraphs=0,
        cover=False,
        stylesheet="""
          @font-face { font-family: 'Remote'; src: url('https://example.test/x.woff2'); }
          @font-face { font-family: 'Invalid'; src: url('../Fonts/book.woff2'); }
          body { font-family: serif; }
        """,
        font_data=b"not-a-font",
    )

    document = formats.extract_text(path, "epub", max_pages=5, page_chars=1400)
    assert document.fonts == []


def test_cbz_pages_are_naturally_sorted_and_ignore_junk(tmp_path):
    comicinfo = (
        "<ComicInfo><Series>Spy Family</Series><Number>3</Number><Writer>Tatsuya Endo</Writer>"
        "<Summary>Espías</Summary><Year>2020</Year><Month>5</Month><LanguageISO>es</LanguageISO></ComicInfo>"
    )
    path = factories.make_cbz(tmp_path / "comic.cbz", pages=12, comicinfo=comicinfo)
    meta = formats.read_metadata(path, "cbz")
    assert meta.page_count == 12
    assert meta.title == "Spy Family #3"
    assert meta.series_index == 3
    assert meta.authors == ["Tatsuya Endo"]
    assert meta.published == "2020-05"
    assert meta.cover
    pages = formats.render_pages(path, "cbz", [0, 1, 11, 40], 800)
    assert sorted(pages) == [0, 1, 11]
    assert pages[0].size == (400, 620)


def test_cbz_dimensions_only_extend_reads_for_long_headers(tmp_path, monkeypatch):
    import io
    import zipfile

    from PIL import Image

    path = tmp_path / "vertical.cbz"
    tall = factories.image_bytes(size=(600, 4200))
    long_header = io.BytesIO()
    Image.new("RGB", (800, 1600)).save(long_header, "JPEG", comment=b"a" * 8192)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("10.jpg", long_header.getvalue())
        archive.writestr("2.jpg", tall)
        archive.writestr("__MACOSX/._1.jpg", b"junk")
    reads = []
    read = zipfile.ZipExtFile.read

    def track_read(member, size=-1):
        data = read(member, size)
        if member.name == "2.jpg":
            reads.append(len(data))
        return data

    monkeypatch.setattr(zipfile.ZipExtFile, "read", track_read)
    assert formats.page_dimensions(path, "cbz") == [[600, 4200], [800, 1600]]
    assert 0 < sum(reads) < len(tall)


def test_zip_disguised_as_cbr_is_supported(tmp_path):
    path = factories.make_cbz(tmp_path / "comic.cbr", pages=3)
    assert formats.page_count(path, "cbr") == 3


def test_pdf_metadata_and_rendering(tmp_path):
    path = factories.make_pdf(tmp_path / "doc.pdf", pages=5, title="Manual", author="Ana Pérez; Luis Gil")
    meta = formats.read_metadata(path, "pdf")
    assert meta.title == "Manual"
    assert meta.authors == ["Ana Pérez", "Luis Gil"]
    assert meta.page_count == 5
    assert meta.cover
    image = formats.render_pages(path, "pdf", [4], 600)[4]
    assert abs(image.width - 600) <= 1


def test_fb2_metadata_and_text(tmp_path):
    path = factories.make_fb2(tmp_path / "libro.fb2", "La Comunidad del Anillo", ("J. R. R.", "Tolkien"))
    meta = formats.read_metadata(path, "fb2")
    assert meta.title == "La Comunidad del Anillo"
    assert meta.authors == ["J. R. R. Tolkien"]
    assert meta.description == "Primer párrafo.\n\nSegundo párrafo."
    assert (meta.series_name, meta.series_index) == ("El Señor de los Anillos", 1.0)
    assert meta.published == "1954-07-29"
    assert meta.publisher == "Minotauro"
    assert meta.cover
    document = formats.extract_text(path, "fb2", max_pages=15, page_chars=1400)
    assert document.pages[0][0]["type"] == "h"
    assert any(run.get("i") for block in document.pages[0] for run in block.get("runs", []))


def test_mobi_exth_metadata_and_cover(tmp_path):
    cover = factories.image_bytes((1, 2, 3))
    path = factories.make_mobi(tmp_path / "libro.mobi", "Título MOBI", "Autora Ejemplo", cover)
    meta = formats.read_metadata(path, "mobi")
    assert meta.title == "Título MOBI"
    assert meta.authors == ["Autora Ejemplo"]
    assert meta.cover == cover


def test_txt_preview(tmp_path):
    path = tmp_path / "notas.txt"
    path.write_text("Primero.\n\nSegundo párrafo.", encoding="cp1252")
    document = formats.extract_text(path, "txt", max_pages=15, page_chars=1400)
    assert [block["runs"][0]["t"] for block in document.pages[0]] == ["Primero.", "Segundo párrafo."]


def test_preview_kinds():
    assert formats.preview_kind("epub") == "text"
    assert formats.preview_kind("cbr") == "images"
    assert formats.preview_kind("docx") is None
