from app.formats.base import Paginator
from app.services.text import (
    html_to_text,
    name_key,
    normalize,
    normalize_date,
    normalize_isbn,
    normalize_language,
    parse_collection_folder,
    parse_comic_filename,
    parse_series_range,
    person_sort_key,
    slugify,
    sort_key,
    split_title_author,
)


def test_split_title_author_uses_the_book_naming_convention():
    assert split_title_author("Harry Potter y la piedra filosofal - J. K. Rowling") == (
        "Harry Potter y la piedra filosofal",
        "J. K. Rowling",
    )
    assert split_title_author("El Hobbit (ilustrado por Jemima Catlin) - J. R. R. Tolkien")[1] == "J. R. R. Tolkien"
    assert split_title_author("Dune - Parte 2") == ("Dune - Parte 2", None)
    assert split_title_author("Star Wars - La Alta República") == ("Star Wars - La Alta República", None)


def test_collection_folders_split_author_only_for_books():
    assert parse_collection_folder("Harry Potter  - J. K. Rowling", "books") == ("Harry Potter", "J. K. Rowling")
    assert parse_collection_folder("Astérix y Obélix", "comics") == ("Astérix y Obélix", None)


def test_comic_filenames_extract_authors_publisher_year_and_issues():
    parsed = parse_comic_filename("Asterix - El Menhir de Oro (R. Goscinny, A. Uderzo; ed. Salvat; 2020)")
    assert parsed["title"] == "Asterix - El Menhir de Oro"
    assert parsed["authors"] == ["R. Goscinny", "A. Uderzo"]
    assert parsed["publisher"] == "Salvat"
    assert parsed["year"] == "2020"
    spy = parse_comic_filename("Spy Family - Tomo 01 (#001-005)")
    assert spy["title"] == "Spy Family - Tomo 01"
    assert spy["subtitle"] == "#001-005"
    assert parse_comic_filename("Saga (Digital) (Zone-Empire)")["authors"] == []


def test_series_index_parsing():
    assert parse_series_range("Spy Family - Tomo 01 (#001-005)") == (1, None)
    assert parse_series_range("Naruto Vol. 12") == (12, None)
    assert parse_series_range("Spy Family - Capítulo 001") == (1, None)
    assert parse_series_range("Spy Family - Chapter 1") == (1, None)
    assert parse_series_range("03 - El prisionero") == (3, None)
    assert parse_series_range("1984 - George Orwell") == (None, None)
    assert parse_series_range("Fahrenheit 451") == (None, None)
    assert parse_series_range("One Piece 105", allow_trailing=True) == (105, None)
    assert parse_series_range("001", allow_trailing=True) == (1, None)


def test_series_ranges_and_specials():
    assert parse_series_range("01-10 - Lector  Omnisciente", allow_trailing=True) == (1, 10)
    assert parse_series_range("292 - Lector Omnisciente", allow_trailing=True) == (292, None)
    assert parse_series_range("Naruto Tomo 01-03") == (1, 3)
    assert parse_series_range("Lector Omnisciente 11-20", allow_trailing=True) == (11, 20)
    special = "Under the Oak Tree 024_1 (2021) (Digital) (YameteOnii-sama)"
    assert parse_series_range(special, allow_trailing=True) == (24.1, None)
    assert parse_series_range("Under the Oak Tree 064_1 - Mini Episodes", allow_trailing=True) == (64.1, None)
    assert parse_series_range("Under the Oak Tree 024 (2021) (Digital)", allow_trailing=True) == (24, None)
    assert parse_series_range("10-2 - Desordenado", allow_trailing=True) == (10, None)


def test_sort_and_search_keys():
    assert sort_key("El Hobbit") == "hobbit"
    assert sort_key("¿Sueñan los androides?").startswith("suenan")
    assert sort_key("Tomo 2") < sort_key("Tomo 10")
    assert normalize("  Astérix   y ÓBELIX ") == "asterix y obelix"
    assert name_key("J.R.R. Tolkien") == name_key("J. R. R. Tolkien")
    assert person_sort_key("J. K. Rowling") == "rowling j. k."
    assert slugify("Cómics y Manga") == "comics-y-manga"


def test_metadata_normalisers():
    assert html_to_text("<p>Hola <i>mundo</i></p><p>Adiós</p>") == "Hola mundo\n\nAdiós"
    assert html_to_text("&lt;p&gt;Escapado&lt;/p&gt;") == "Escapado"
    assert normalize_date("1997-06-25T22:00:00+00:00") == "1997-06-25"
    assert normalize_date("0101-01-01T00:00:00+00:00") is None
    assert normalize_language("es-ES") == "es"
    assert normalize_language("spa") == "es"
    assert normalize_isbn("978-84-450-7141-3") == "9788445071413"


def _paragraph(text: str) -> dict:
    return {"type": "p", "runs": [{"t": text}]}


def test_paginator_caps_pages_and_continues_split_paragraphs():
    paginator = Paginator(max_pages=15, page_chars=500)
    paginator.add_document([{"type": "h", "level": 1, "runs": [{"t": "Capítulo 1"}]}])
    paginator.add_document([_paragraph("Frase de prueba. " * 400)])
    pages = paginator.finish()
    assert len(pages) == 15
    continued = [block for page in pages for block in page if block.get("cont")]
    assert continued, "long paragraphs should continue on the next page"
    assert all(sum(len(run["t"]) for block in page for run in block.get("runs", [])) <= 500 for page in pages)


def test_paginator_handles_text_without_spaces():
    paginator = Paginator(max_pages=3, page_chars=400)
    paginator.add_document([_paragraph("x" * 5000)])
    assert len(paginator.finish()) == 3


def test_every_document_starts_on_a_new_page():
    paginator = Paginator(max_pages=15, page_chars=1400)
    paginator.add_document([_paragraph("Uno")])
    paginator.add_document([_paragraph("Dos")])
    assert [[block["runs"][0]["t"] for block in page] for page in paginator.finish()] == [["Uno"], ["Dos"]]
