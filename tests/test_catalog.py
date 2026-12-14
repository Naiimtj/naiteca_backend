from datetime import timedelta
from io import BytesIO
from urllib.parse import quote
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from app.models import Book, User, UserBookState, utcnow
from app.routers.common import get_state
from app.services import downloads, nas
from app.services.scanner import scan_manager
from tests import factories
from tests.conftest import create_user, login


def _book(client, title: str) -> dict:
    items = client.get("/books", params={"q": title, "size": 5}).json()["items"]
    return next(item for item in items if item["title"] == title)


def test_libraries_and_facets(scanned, reader):
    libraries = reader.get("/libraries").json()
    assert [(item["slug"], item["kind"]) for item in libraries] == [("comics", "comics"), ("libros", "books")]
    books = next(item for item in libraries if item["slug"] == "libros")
    assert (books["book_count"], books["collection_count"], books["oneshot_count"]) == (4, 1, 2)
    assert "folder" not in books

    facets = reader.get("/libraries/libros/facets").json()
    assert {item["label"] for item in facets["authors"]} == {"J. K. Rowling", "J. R. R. Tolkien", "Ana Pérez"}
    assert {item["value"]: item["count"] for item in facets["formats"]} == {"epub": 3, "pdf": 1}
    assert facets["languages"] == [{"value": "es", "label": "es", "count": 3}]
    assert reader.get("/libraries/no-existe").status_code == 404


def test_comic_collection_genre_facets_and_filter(scanned, reader, admin):
    comics = {"library": "comics"}
    asterix, spy = reader.get("/collections", params=comics).json()["items"]
    for series, genres in [(asterix, ["Aventura", "Comedia"]), (spy, ["Aventura espacial", "Comedia"])]:
        assert admin.patch(f"/admin/collections/{series['id']}", json={"genres": genres}).status_code == 204

    facets = reader.get("/libraries/comics/collection-genres")
    assert facets.status_code == 200
    assert facets.json() == [
        {"value": "Aventura", "label": "Aventura", "count": 1},
        {"value": "Aventura espacial", "label": "Aventura espacial", "count": 1},
        {"value": "Comedia", "label": "Comedia", "count": 2},
    ]
    assert reader.get("/libraries/libros/collection-genres").json() == []
    assert reader.get("/libraries/comics/facets").json()["genres"] == [
        {"value": "Aventura", "label": "Aventura", "count": 1},
        {"value": "Aventura espacial", "label": "Aventura espacial", "count": 2},
        {"value": "Comedia", "label": "Comedia", "count": 3},
    ]

    filtered = reader.get("/collections", params={**comics, "genre": "Aventura", "size": 1}).json()
    assert (filtered["total"], filtered["pages"]) == (1, 1)
    assert [item["id"] for item in filtered["items"]] == [asterix["id"]]
    assert reader.get("/collections", params={**comics, "genre": "Aventura", "q": "spy"}).json()["total"] == 0

    volumes = reader.get("/books", params={**comics, "genre": "Aventura"}).json()
    assert volumes["total"] == 1
    assert all(item["collection"]["id"] == asterix["id"] for item in volumes["items"])
    assert reader.get("/books", params={**comics, "genre": "Comedia"}).json()["total"] == 3

    spy_volume = reader.get(f"/collections/{spy['id']}").json()["books"][0]
    assert admin.patch(
        f"/admin/books/{spy_volume['id']}", json={"tags": ["Solo este tomo"]}
    ).status_code == 204
    assert {item["value"]: item["count"] for item in reader.get(
        "/libraries/comics/facets"
    ).json()["genres"]}["Solo este tomo"] == 1
    assert reader.get("/books", params={**comics, "genre": "Solo este tomo"}).json()[
        "total"
    ] == 1
    assert reader.get(
        "/collections", params={**comics, "genre": "Solo este tomo"}
    ).json()["total"] == 1
    assert admin.get("/books/ids", params={**comics, "genre": "Solo este tomo"}).json() == [
        spy_volume["id"]
    ]


def test_collections_list_and_detail(scanned, reader):
    page = reader.get("/collections", params={"library": "comics"}).json()
    assert [item["name"] for item in page["items"]] == ["Astérix y Obélix", "Spy Family"]
    descending = reader.get(
        "/collections", params={"library": "comics", "order": "desc"}
    ).json()
    assert [item["name"] for item in descending["items"]] == [
        "Spy Family",
        "Astérix y Obélix",
    ]
    spy = page["items"][1]
    assert spy["book_count"] == 2 and len(spy["preview"]) == 2
    assert spy["poster"]["available"] is False

    detail = reader.get(f"/collections/{spy['id']}").json()
    assert [book["series_index"] for book in detail["books"]] == [1, 2]
    assert detail["download_size"] == sum(
        source.stat().st_size for source in (scanned / "Comics" / "Spy Family").glob("*.cbz")
    )
    asterix = page["items"][0]
    poster = reader.get(f"/collections/{asterix['id']}/poster", params={"v": asterix["poster"]["version"]})
    assert poster.status_code == 200 and poster.headers["content-type"] == "image/webp"
    assert "immutable" in poster.headers["cache-control"]


def test_collection_editions_keep_language_progress_and_downloads_separate(scanned, reader):
    folder = scanned / "Comics" / "Spy Family"
    factories.make_cbz(folder / "en" / "Spy Family - Volume 01.cbz", pages=2)
    assert scan_manager.run().errors == []
    first = _book(reader, "Spy Family - Tomo 01")
    collection_url = f"/collections/{first['collection']['id']}"

    spanish = reader.get(collection_url).json()
    assert spanish["available_languages"] == ["es", "en"]
    assert spanish["selected_language"] == "es"
    assert spanish["book_count"] == 2
    for volume in spanish["books"]:
        assert reader.put(f"/books/{volume['id']}/state", json={"status": "read"}).status_code == 200
    assert reader.get(collection_url).json()["read_count"] == 2

    state = reader.put(f"{collection_url}/state", json={"language": "en"})
    assert state.status_code == 200
    english = reader.get(collection_url).json()
    assert english["selected_language"] == "en"
    assert english["book_count"] == 1
    assert english["read_count"] == 0
    assert english["books"][0]["version_language"] == "en"
    assert english["books"][0]["state"]["status"] == "unread"
    assert reader.get("/books", params={"collection": first["collection"]["id"]}).json()["total"] == 1

    book_id = english["books"][0]["id"]
    assert reader.get(f"/books/{book_id}").json()["neighbors"] == {"previous": None, "next": None}
    response = reader.get(f"{collection_url}/download")
    with ZipFile(BytesIO(response.content)) as archive:
        assert archive.namelist() == ["Spy Family - Volume 01.cbz"]

    create_user("otra-idioma")
    other = login("otra-idioma")
    assert other.get(collection_url).json()["selected_language"] == "es"
    assert other.get(f"/books/{book_id}").json()["state"]["status"] == "unread"
    assert reader.put(f"{collection_url}/state", json={"language": "fr"}).status_code == 422


def test_book_detail_only_offers_languages_with_the_same_series_number(scanned, reader):
    folder = scanned / "Comics" / "Spy Family"
    factories.make_cbz(folder / "en" / "Spy Family - Volume 01.cbz", pages=2)
    factories.make_cbz(folder / "en" / "Spy Family - Volume 03.cbz", pages=2)
    assert scan_manager.run().errors == []
    spanish_first = _book(reader, "Spy Family - Tomo 01")
    collection_id = spanish_first["collection"]["id"]
    english_books = reader.get(
        "/books", params={"collection": collection_id, "edition": "en"}
    ).json()["items"]
    english_first = next(item for item in english_books if item["series_index"] == 1)
    english_only = next(item for item in english_books if item["series_index"] == 3)

    assert {
        edition["version_language"]
        for edition in reader.get(f"/books/{english_first['id']}").json()["editions"]
    } == {"es", "en"}
    assert reader.get(f"/books/{english_only['id']}").json()["editions"] == [
        {"id": english_only["id"], "version_language": "en"}
    ]


def test_oneshot_folder_uses_one_selected_edition_in_the_standalone_view(scanned, reader):
    folder = scanned / "Libros" / "_oneshots" / "El Silmarillion - J. R. R. Tolkien"
    factories.make_epub(
        folder / "El Silmarillion - J. R. R. Tolkien.epub",
        "El Silmarillion", ["J. R. R. Tolkien"],
    )
    factories.make_epub(
        folder / "en" / "The Silmarillion - J. R. R. Tolkien.epub",
        "The Silmarillion", ["J. R. R. Tolkien"], language="en",
    )
    assert scan_manager.run().errors == []

    library = next(item for item in reader.get("/libraries").json() if item["slug"] == "libros")
    assert library["oneshot_count"] == 3
    collections = reader.get("/collections", params={"library": "libros"}).json()["items"]
    assert [item["name"] for item in collections] == ["Harry Potter"]

    spanish = reader.get(
        "/books",
        params={"library": "libros", "oneshots": True, "q": "Silmarillion"},
    ).json()
    assert spanish["total"] == 1
    assert spanish["items"][0]["version_language"] == "es"
    collection_id = spanish["items"][0]["collection"]["id"]
    spanish_detail = reader.get(f"/books/{spanish['items'][0]['id']}").json()
    assert {item["version_language"] for item in spanish_detail["editions"]} == {"es", "en"}

    assert reader.put(
        f"/collections/{collection_id}/state", json={"language": "en"},
    ).status_code == 200
    english = reader.get(
        "/books",
        params={"library": "libros", "oneshots": True, "q": "Silmarillion"},
    ).json()
    assert english["total"] == 1
    assert english["items"][0]["title"] == "The Silmarillion"
    assert english["items"][0]["version_language"] == "en"
    assert english["items"][0]["collection"]["id"] == collection_id
    english_detail = reader.get(f"/books/{english['items'][0]['id']}").json()
    assert {item["version_language"] for item in english_detail["editions"]} == {"es", "en"}


def test_book_listing_filters_and_sorting(scanned, reader):
    oneshots = reader.get("/books", params={"library": "libros", "oneshots": True}).json()
    assert [item["title"] for item in oneshots["items"]] == ["El Hobbit", "Manual de estilo"]

    search = reader.get("/books", params={"q": "camara SECRETA"}).json()
    assert [item["title"] for item in search["items"]] == ["Harry Potter y la cámara secreta"]

    by_author = reader.get("/books", params={"library": "libros", "sort": "author"}).json()
    assert by_author["items"][0]["authors"][0]["name"] == "Ana Pérez"

    series = reader.get("/books", params={"library": "comics", "sort": "series"}).json()
    assert [item["title"] for item in series["items"]][-2:] == ["Spy Family - Tomo 01", "Spy Family - Tomo 02"]

    paged = reader.get("/books", params={"size": 3, "page": 2}).json()
    assert (paged["total"], paged["pages"], len(paged["items"])) == (7, 3, 3)

    pdfs = reader.get("/books", params={"format": "pdf"}).json()
    assert pdfs["total"] == 1


def test_book_detail_cover_and_neighbours(scanned, reader):
    stone = _book(reader, "Harry Potter y la piedra filosofal")
    detail = reader.get(f"/books/{stone['id']}").json()
    assert detail["description"] == "Una gran aventura."
    assert detail["collection"]["name"] == "Harry Potter"
    assert detail["neighbors"]["previous"] is None
    assert detail["neighbors"]["next"]["title"] == "Harry Potter y la cámara secreta"
    assert detail["contributors"] == {"translators": ["Manuel Figueroa"]}
    assert detail["preview_kind"] == "text"
    assert detail["format_label"] == "EPUB"
    assert {tag["name"] for tag in detail["tags"]} == {"Fantástico", "Juvenil"}

    cover = reader.get(f"/books/{stone['id']}/cover", params={"size": "full"})
    assert cover.status_code == 200 and cover.content[:4] == b"RIFF"
    assert reader.get("/books/99999").status_code == 404


def test_comics_without_their_own_cover_show_the_collection_poster(scanned, reader):
    asterix = _book(reader, "Asterix - El Menhir de Oro")
    assert asterix["cover"]["available"] is True  # page one, hidden by the placeholder
    assert asterix["placeholder"]["collection_id"] == asterix["collection"]["id"]
    assert (asterix["placeholder"]["poster"]["available"], asterix["placeholder"]["book_id"]) == (True, None)
    comics = reader.get("/collections", params={"library": "comics"}).json()["items"]
    assert comics[0]["preview"][0]["placeholder"] == asterix["placeholder"]

    # without a collection poster page one stays; books and sidecar covers are untouched
    spy = _book(reader, "Spy Family - Tomo 01")
    assert spy["cover"]["available"] is True and spy["placeholder"] is None
    assert _book(reader, "Harry Potter y la piedra filosofal")["placeholder"] is None
    folder = scanned / "Comics" / "Astérix y Obélix"
    sidecar = folder / "Asterix - El Menhir de Oro (R. Goscinny, A. Uderzo; ed. Salvat; 2020).jpg"
    sidecar.write_bytes(factories.image_bytes())
    scan_manager.run(deep=True)
    asterix = _book(reader, "Asterix - El Menhir de Oro")
    assert asterix["cover"]["available"] is True and asterix["placeholder"] is None


def test_download_and_permission(scanned, reader, admin):
    hobbit = _book(reader, "El Hobbit")
    response = reader.get(f"/books/{hobbit['id']}/download")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/epub+zip"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment") and quote("El Hobbit - J. R. R. Tolkien.epub") in disposition
    assert response.content[:2] == b"PK"
    assert reader.get(f"/books/{hobbit['id']}").json()["state"]["downloaded_at"] is not None

    user_id = next(item["id"] for item in admin.get("/admin/users").json() if item["username"] == "lector")
    admin.patch(f"/admin/users/{user_id}", json={"can_download": False})
    assert reader.get(f"/books/{hobbit['id']}/download").status_code == 403
    assert reader.get(f"/books/{hobbit['id']}").json()["can_download"] is False


def test_collection_download(scanned, reader, admin):
    first = _book(reader, "Spy Family - Tomo 01")
    collection_id = first["collection"]["id"]
    collection = reader.get(f"/collections/{collection_id}").json()
    books = [reader.get(f"/books/{book['id']}").json() for book in collection["books"]]
    response = reader.get(f"/collections/{collection_id}/download")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["cache-control"] == "private, no-store"
    assert quote("Spy Family.zip") in response.headers["content-disposition"]
    with ZipFile(BytesIO(response.content)) as archive:
        assert archive.namelist() == [book["filename"] for book in books]
        assert archive.testzip() is None
        for book in books:
            original = scanned / "Comics" / "Spy Family" / book["filename"]
            assert archive.read(book["filename"]) == original.read_bytes()
            state = reader.get(f"/books/{book['id']}").json()["state"]
            assert state["downloaded_at"] is not None
            assert state["status"] == "unread"
    user_id = next(item["id"] for item in admin.get("/admin/users").json() if item["username"] == "lector")
    admin.patch(f"/admin/users/{user_id}", json={"can_download": False})
    assert reader.get(f"/collections/{collection_id}/download").status_code == 403


def test_collection_download_requires_login_and_library_access(scanned, reader, client, db):
    first = _book(reader, "Spy Family - Tomo 01")
    endpoint = f"/collections/{first['collection']['id']}/download"
    assert client.get(endpoint).status_code == 401
    assert reader.get("/collections/999999/download").status_code == 404
    user = db.scalars(select(User).where(User.username == "lector")).one()
    user.restrict_libraries = True
    db.commit()
    assert reader.get(endpoint).status_code == 404


def test_collection_download_excludes_missing_books(scanned, reader):
    first = _book(reader, "Spy Family - Tomo 01")
    folder = scanned / "Comics" / "Spy Family"
    (folder / "Spy Family - Tomo 02 (#006-011).cbz").unlink()
    assert scan_manager.run().errors == []
    detail = reader.get(f"/collections/{first['collection']['id']}").json()
    assert detail["download_size"] == (folder / "Spy Family - Tomo 01 (#001-005).cbz").stat().st_size
    endpoint = f"/collections/{first['collection']['id']}/download"
    response = reader.get(endpoint)
    assert response.status_code == 200
    with ZipFile(BytesIO(response.content)) as archive:
        assert archive.namelist() == ["Spy Family - Tomo 01 (#001-005).cbz"]
    (folder / "Spy Family - Tomo 01 (#001-005).cbz").unlink()
    assert reader.get(endpoint).status_code == 404


@pytest.mark.parametrize("filenames", [
    ("../mismo.cbz", "../mismo.cbz"),
    ("Volumen.CBZ", "volumen.cbz"),
    ("..\\tomo\n.cbz", "..\\tomo\n.cbz"),
])
def test_collection_download_uses_safe_unique_names(scanned, reader, db, filenames):
    first = _book(reader, "Spy Family - Tomo 01")
    books = list(db.scalars(select(Book).where(Book.collection_id == first["collection"]["id"])))
    for book, filename in zip(books, filenames, strict=True):
        book.filename = filename
    db.commit()
    response = reader.get(f"/collections/{first['collection']['id']}/download")
    assert response.status_code == 200
    with ZipFile(BytesIO(response.content)) as archive:
        names = archive.namelist()
        assert len(names) == len({name.casefold() for name in names}) == 2
        assert all("/" not in name and "\\" not in name and "\n" not in name for name in names)
        assert archive.testzip() is None


def test_collection_download_never_reads_outside_data(scanned, reader, db):
    first = _book(reader, "Spy Family - Tomo 01")
    (scanned.parent / "private.cbz").write_bytes(b"private file")
    db.get(Book, first["id"]).relative_path = "../../private.cbz"
    db.commit()
    response = reader.get(f"/collections/{first['collection']['id']}/download")
    assert response.status_code == 404
    assert "private file" not in response.text


def test_collection_download_reports_unavailable_nas(scanned, reader, monkeypatch):
    first = _book(reader, "Spy Family - Tomo 01")

    def unavailable(book):
        raise nas.NASUnavailable("El NAS no está disponible.")

    monkeypatch.setattr(downloads, "book_file", unavailable)
    response = reader.get(f"/collections/{first['collection']['id']}/download")
    assert response.status_code == 503
    assert response.json()["detail"] == "El NAS no está disponible."


def test_collection_download_streams_one_file_at_a_time(scanned, reader, db, monkeypatch):
    first = _book(reader, "Spy Family - Tomo 01")
    books = list(db.scalars(select(Book).where(Book.collection_id == first["collection"]["id"])))
    source = scanned / "large.cbz"
    source.write_bytes(b"x" * (3 * 1024 * 1024))
    resolved = []

    def resolve(book):
        resolved.append(book.id)
        return source

    monkeypatch.setattr(downloads, "book_file", resolve)
    archive = downloads.collection_zip(books)
    assert resolved == []
    first_chunk = next(archive)
    assert first_chunk.startswith(b"PK")
    assert len(first_chunk) < 1024 * 1024 + 1024
    assert len(next(archive)) == 1024 * 1024
    archive.close()
    assert resolved == [books[0].id]


def test_reading_state_favourites_and_home(scanned, reader):
    hobbit = _book(reader, "El Hobbit")
    spy = _book(reader, "Spy Family - Tomo 01")
    assert reader.put(f"/books/{hobbit['id']}/state", json={"status": "read", "is_favorite": True}).status_code == 200
    state = reader.put(f"/books/{spy['id']}/state", json={"status": "reading"}).json()
    assert state["status"] == "reading" and state["read_at"] is None

    progress = reader.put(f"/books/{spy['id']}/state", json={"reading_page": 7, "reading_total": 20})
    assert progress.status_code == 200
    assert (progress.json()["reading_page"], progress.json()["reading_total"]) == (7, 20)
    assert reader.get(f"/books/{spy['id']}").json()["state"]["reading_page"] == 7
    assert reader.get(f"/books/{spy['id']}").status_code == 200

    read = reader.get("/books", params={"status": "read"}).json()
    assert [item["title"] for item in read["items"]] == ["El Hobbit"]
    favourites = reader.get("/books", params={"favorite": True}).json()
    assert favourites["total"] == 1
    unread = reader.get("/books", params={"status": "unread"}).json()
    assert unread["total"] == 5

    home = reader.get("/home").json()
    assert [item["title"] for item in home["reading"]] == ["Spy Family - Tomo 01"]
    assert {shelf["library"]["slug"] for shelf in home["recent"]} == {"libros", "comics"}
    assert home["stats"] == {"books": 7, "collections": 3, "read": 1, "favorites": 1}
    assert reader.get("/me/stats").json()["read"] == 1

    collection = reader.get(f"/collections/{spy['collection']['id']}").json()
    assert collection["read_count"] == 0


def test_home_reading_can_be_hidden_without_losing_progress(scanned, reader):
    spy = _book(reader, "Spy Family - Tomo 01")
    reader.put(
        f"/books/{spy['id']}/state",
        json={
            "status": "reading",
            "is_favorite": True,
            "reading_page": 7,
            "reading_total": 20,
        },
    )

    hidden = reader.put(
        f"/books/{spy['id']}/state", json={"hidden_from_reading": True}
    )
    assert hidden.status_code == 200
    assert hidden.json()["hidden_from_reading"] is True
    assert reader.get("/home").json()["reading"] == []

    state = reader.get(f"/books/{spy['id']}").json()["state"]
    assert state["status"] == "reading"
    assert state["is_favorite"] is True
    assert state["reading_page"] == 7
    assert state["reading_total"] == 20

    restored = reader.put(
        f"/books/{spy['id']}/state", json={"status": "reading"}
    ).json()
    assert restored["hidden_from_reading"] is False
    assert [item["title"] for item in reader.get("/home").json()["reading"]] == [
        "Spy Family - Tomo 01"
    ]
    assert restored["reading_page"] == 7
    assert restored["reading_total"] == 20
    assert restored["is_favorite"] is True


def test_book_reader_font_is_stored_per_book(scanned, reader):
    first = _book(reader, "El Hobbit")
    second = _book(reader, "Spy Family - Tomo 01")
    default_font = reader.get("/auth/me").json()["reader_font_family"]

    first_state = reader.put(
        f"/books/{first['id']}/state", json={"reader_font_family": "book"}
    ).json()
    second_state = reader.put(
        f"/books/{second['id']}/state", json={"reader_font_family": "literata"}
    ).json()

    assert first_state["reader_font_family"] == "book"
    assert second_state["reader_font_family"] == "literata"
    assert reader.get(f"/books/{first['id']}").json()["state"]["reader_font_family"] == "book"
    assert reader.get(f"/books/{second['id']}").json()["state"]["reader_font_family"] == "literata"
    assert reader.get("/auth/me").json()["reader_font_family"] == default_font

    cleared = reader.put(
        f"/books/{first['id']}/state", json={"reader_font_family": None}
    )
    assert cleared.status_code == 200
    assert cleared.json()["reader_font_family"] is None
    assert reader.get(f"/books/{first['id']}").json()["state"]["reader_font_family"] is None
    assert reader.put(
        f"/books/{first['id']}/state", json={"reader_font_family": "unknown"}
    ).status_code == 422


def test_home_lists_what_reaches_the_collections_the_user_started(scanned, reader, db):
    def news(client) -> list[str]:
        return [item["title"] for item in client.get("/home").json()["collection_news"]]

    spy = _book(reader, "Spy Family - Tomo 01")
    stone = _book(reader, "Harry Potter y la piedra filosofal")
    reader.put(f"/books/{spy['id']}/state", json={"status": "reading"})
    reader.put(f"/books/{stone['id']}/state", json={"status": "read"})
    # the other volumes were already there when the reader started
    assert news(reader) == []

    comics = scanned / "Comics"
    factories.make_cbz(comics / "Spy Family" / "Spy Family - Tomo 03 (#012-017).cbz", pages=3)
    factories.make_cbz(comics / "Spy Family" / "Spy Family - Tomo 04 (#018-023).cbz", pages=3)
    factories.make_cbz(comics / "Astérix y Obélix" / "Asterix - La Hoz de Oro.cbz", pages=3)
    factories.make_epub(
        scanned / "Libros" / "Harry Potter  - J. K. Rowling" / "Harry Potter y el prisionero de Azkaban.epub",
        "Harry Potter y el prisionero de Azkaban", ["J. K. Rowling"], series="Harry Potter", index=3,
    )
    assert scan_manager.run().errors == []
    azkaban = db.scalars(select(Book).where(Book.title == "Harry Potter y el prisionero de Azkaban")).one()
    azkaban.added_at = utcnow() + timedelta(minutes=1)
    db.commit()

    # latest arrival first, each collection in reading order; Astérix was never started
    assert news(reader) == ["Harry Potter y el prisionero de Azkaban", "Spy Family - Tomo 03", "Spy Family - Tomo 04"]
    create_user("otra")
    assert news(login("otra")) == []

    third = f"/books/{_book(reader, 'Spy Family - Tomo 03')['id']}/state"
    reader.put(third, json={"status": "reading"})
    assert news(reader) == ["Harry Potter y el prisionero de Azkaban", "Spy Family - Tomo 04"]
    assert [item["title"] for item in reader.get("/home").json()["reading"]][0] == "Spy Family - Tomo 03"
    reader.put(third, json={"status": "unread"})
    assert "Spy Family - Tomo 03" in news(reader)

    # with nothing reading or read the collection is dropped, and starting again moves the date
    reader.put(f"/books/{spy['id']}/state", json={"status": "unread"})
    assert news(reader) == ["Harry Potter y el prisionero de Azkaban"]
    reader.put(f"/books/{spy['id']}/state", json={"status": "read"})
    assert news(reader) == ["Harry Potter y el prisionero de Azkaban"]


def test_marking_a_whole_collection_unread_drops_it_even_with_vanished_volumes(scanned, reader):
    first = _book(reader, "Spy Family - Tomo 01")
    second = _book(reader, "Spy Family - Tomo 02")
    reader.put(f"/books/{first['id']}/state", json={"status": "read"})
    reader.put(f"/books/{second['id']}/state", json={"status": "reading"})
    folder = scanned / "Comics" / "Spy Family"
    factories.make_cbz(folder / "Spy Family - Tomo 03 (#012-017).cbz", pages=3)
    (folder / "Spy Family - Tomo 01 (#001-005).cbz").unlink()
    assert scan_manager.run().errors == []
    assert [item["title"] for item in reader.get("/home").json()["collection_news"]] == ["Spy Family - Tomo 03"]

    # «Seleccionar todos» only reaches the volumes that are still listed
    volumes = reader.get("/books", params={"collection": first["collection"]["id"]}).json()["items"]
    assert [item["title"] for item in volumes] == ["Spy Family - Tomo 02", "Spy Family - Tomo 03"]
    for item in volumes:
        assert reader.put(f"/books/{item['id']}/state", json={"status": "unread"}).status_code == 200
    assert reader.get("/home").json()["collection_news"] == []


def test_states_are_private_to_each_user(scanned, reader):
    hobbit = _book(reader, "El Hobbit")
    reader.put(f"/books/{hobbit['id']}/state", json={"is_favorite": True})
    create_user("otra")
    other = login("otra")
    assert other.get(f"/books/{hobbit['id']}").json()["state"]["is_favorite"] is False


def test_reading_modes_follow_the_collection_unless_the_book_overrides_it(scanned, reader):
    spy = _book(reader, "Spy Family - Tomo 01")
    collection = f"/collections/{spy['collection']['id']}"
    assert reader.get(f"/books/{spy['id']}").json()["collection_reading_mode"] is None
    assert reader.put(f"{collection}/state", json={"reading_mode": "vertical"}).status_code == 422
    assert reader.put(f"{collection}/state", json={"reading_mode": "webtoon"}).json() == {"reading_mode": "webtoon"}
    assert reader.put(f"{collection}/state", json={"language": "es"}).json() == {"reading_mode": "webtoon"}
    assert reader.get(collection).json()["reading_mode"] == "webtoon"
    detail = reader.get(f"/books/{spy['id']}").json()
    assert (detail["collection_reading_mode"], detail["state"]["reading_mode"]) == ("webtoon", None)

    state = f"/books/{spy['id']}/state"
    assert reader.put(state, json={"reading_mode": "oriental"}).json()["reading_mode"] == "oriental"
    assert reader.put(state, json={"is_favorite": True}).json()["reading_mode"] == "oriental"
    assert reader.put(state, json={"reading_mode": None}).json()["reading_mode"] is None

    create_user("otra")
    assert login("otra").get(collection).json()["reading_mode"] is None
    assert reader.put(f"{collection}/state", json={"reading_mode": None}).status_code == 200
    assert reader.get(collection).json()["reading_mode"] is None


def test_bookmarks_are_persisted_per_user(scanned, reader, db):
    hobbit = _book(reader, "El Hobbit")
    path = f"/books/{hobbit['id']}"
    assert reader.get(path).json()["state"]["bookmarks"] == []

    saved = reader.put(f"{path}/state", json={"bookmarks": [0.25, 1.0]})
    assert saved.status_code == 200
    assert saved.json()["bookmarks"] == [0.25, 1.0]
    assert reader.get(path).json()["state"]["bookmarks"] == [0.25, 1.0]
    stored = db.scalars(select(UserBookState).where(UserBookState.book_id == hobbit["id"])).one()
    assert stored.bookmarks == [0.25, 1.0]

    create_user("otra")
    other = login("otra")
    assert other.get(path).json()["state"]["bookmarks"] == []
    assert reader.put(f"{path}/state", json={"bookmarks": [-0.1]}).status_code == 422
    assert reader.put(f"{path}/state", json={"bookmarks": [0.25] * 201}).status_code == 422
    assert reader.put(f"{path}/state", json={"bookmarks": None}).status_code == 200
    assert reader.get(path).json()["state"]["bookmarks"] == [0.25, 1.0]
    assert reader.put(f"{path}/state", json={"bookmarks": []}).json()["bookmarks"] == []


def test_state_creation_tolerates_a_concurrent_request(scanned, reader, db):
    hobbit = _book(reader, "El Hobbit")
    assert reader.put(f"/books/{hobbit['id']}/state", json={"status": "read"}).status_code == 200
    user = db.scalars(select(User).where(User.username == "lector")).one()
    real_get = db.get
    stale_lookups = []

    def stale_get(entity, key, **kwargs):
        # The first lookup runs before the other request commits its row.
        if entity is UserBookState and not stale_lookups:
            stale_lookups.append(key)
            return None
        return real_get(entity, key, **kwargs)

    db.get = stale_get
    state = get_state(db, user, hobbit["id"])
    state.is_favorite = True
    db.commit()
    assert stale_lookups and state.status == "read" and state.is_favorite is True


def test_global_search(scanned, reader):
    results = reader.get("/search", params={"q": "tolkien"}).json()
    assert [item["title"] for item in results["books"]] == ["El Hobbit"]
    assert [item["name"] for item in results["authors"]] == ["J. R. R. Tolkien"]
    spy = reader.get("/search", params={"q": "spy"}).json()
    assert spy["books"] == []
    assert [item["name"] for item in spy["collections"]] == ["Spy Family"]
    assert reader.get(
        "/books", params={"q": "spy", "exclude_comic_volumes": True}
    ).json()["items"] == []
    author = reader.get(f"/authors/{results['authors'][0]['id']}").json()
    assert author["book_count"] == 1


def test_hidden_libraries_are_only_visible_to_admins(scanned, reader, admin):
    comics = next(item for item in admin.get("/admin/libraries").json() if item["slug"] == "comics")
    assert comics["folder"] == "Comics"
    admin.patch(f"/admin/libraries/{comics['id']}", json={"is_visible": False, "name": "Tebeos"})
    assert [item["slug"] for item in reader.get("/libraries").json()] == ["libros"]
    assert reader.get("/books", params={"library": "comics"}).status_code == 404
    assert reader.get("/books").json()["total"] == 4
    assert {item["name"] for item in admin.get("/libraries").json()} == {"Tebeos", "Libros"}


def test_admin_can_restrict_the_libraries_a_user_sees(scanned, reader, admin):
    user_id = next(item["id"] for item in admin.get("/admin/users").json() if item["username"] == "lector")
    libraries = {item["slug"]: item["id"] for item in admin.get("/admin/libraries").json()}
    assert admin.get("/admin/users").json()[0]["restrict_libraries"] is False
    assert {item["slug"] for item in reader.get("/libraries").json()} == {"libros", "comics"}

    assert admin.patch(f"/admin/users/{user_id}", json={"restrict_libraries": True}).status_code == 400
    assert admin.patch(
        f"/admin/users/{user_id}", json={"restrict_libraries": True, "library_ids": [99999]}
    ).status_code == 400
    saved = admin.patch(
        f"/admin/users/{user_id}", json={"restrict_libraries": True, "library_ids": [libraries["libros"]]}
    )
    assert saved.status_code == 200
    assert (saved.json()["restrict_libraries"], saved.json()["library_ids"]) == (True, [libraries["libros"]])

    assert [item["slug"] for item in reader.get("/libraries").json()] == ["libros"]
    assert reader.get("/libraries/comics").status_code == 404
    assert reader.get("/books").json()["total"] == 4
    assert reader.get("/collections").json()["total"] == 1
    assert reader.get("/home").json()["stats"]["books"] == 4
    assert reader.get("/search", params={"q": "spy"}).json()["collections"] == []
    spy = next(
        item
        for item in admin.get("/books", params={"library": "comics"}).json()["items"]
        if item["title"] == "Spy Family - Tomo 01"
    )
    assert reader.get(f"/books/{spy['id']}").status_code == 404

    # clearing the restriction keeps the selection but shows everything again
    admin.patch(f"/admin/users/{user_id}", json={"restrict_libraries": False})
    assert {item["slug"] for item in reader.get("/libraries").json()} == {"libros", "comics"}
    assert admin.get("/admin/users").json()[1]["library_ids"] == [libraries["libros"]]
