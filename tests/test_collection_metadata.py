from types import SimpleNamespace

import pytest

from app.services import catalog, mangadex
from app.services import scanner as scanner_module
from tests import factories

MANGA_ID = "1c2a5f0e-8b3d-4c1a-9f7e-0123456789ab"


def _spy(client) -> dict:
    return client.get("/collections", params={"q": "spy"}).json()["items"][0]


def _item(**attributes) -> dict:
    return {
        "id": MANGA_ID,
        "attributes": {
            "title": {"en": "Spy x Family"},
            "year": 2019,
            "status": "completed",
            "description": {"en": "A spy builds a fake family.", "es": "Un espía forma una familia falsa."},
            "tags": [
                {"attributes": {"group": "genre", "name": {"en": "Comedy"}}},
                {"attributes": {"group": "genre", "name": {"en": "Action"}}},
                {"attributes": {"group": "theme", "name": {"en": "Espionage"}}},
            ],
            **attributes,
        },
        "relationships": [
            {"type": "author", "attributes": {"name": "Endo Tatsuya"}},
            {"type": "artist", "attributes": {"name": "Endo Tatsuya"}},
            {"type": "cover_art", "attributes": {"fileName": "x.jpg"}},
        ],
    }


def test_admins_edit_collection_metadata(scanned, admin, reader):
    spy = _spy(admin)
    url = f"/admin/collections/{spy['id']}"
    form = {
        "name": "Spy × Family",
        "authors": ["Tatsuya Endo", "tatsuya endo", " Ayumi Takahashi "],
        "genres": ["Comedia", "Acción"],
        "first_published": 2019,
        "status": "ongoing",
        "language": "ES",
        "description": "Un espía forma una familia falsa.",
        "mangadex_id": MANGA_ID,
    }
    assert reader.patch(url, json=form).status_code == 403
    assert admin.patch("/admin/collections/99999", json=form).status_code == 404
    assert admin.patch(url, json=form).status_code == 204

    detail = reader.get(f"/collections/{spy['id']}").json()
    assert (detail["name"], detail["status"], detail["language"]) == ("Spy × Family", "ongoing", "es")
    assert detail["authors"] == ["Tatsuya Endo", "Ayumi Takahashi"]
    assert (detail["genres"], detail["first_published"]) == (["Comedia", "Acción"], 2019)
    assert detail["description"] == "Un espía forma una familia falsa."
    assert detail["mangadex_url"] == f"https://mangadex.org/title/{MANGA_ID}"
    assert reader.get("/collections", params={"q": "spy"}).json()["items"][0]["author"] == "Tatsuya Endo"

    # the edits are searchable and survive scans
    for term in ("ayumi", "accion"):
        assert reader.get("/collections", params={"q": term}).json()["total"] == 1, term
    scanner_module.scan_manager.run(deep=True)
    assert reader.get(f"/collections/{spy['id']}").json()["name"] == "Spy × Family"


def test_editing_comic_authors_updates_authorless_volumes(scanned, admin):
    factories.make_cbz(scanned / "Comics" / "Spy Family" / "003.cbz", pages=2)
    scanner_module.scan_manager.run()
    spy = _spy(admin)

    assert admin.patch(
        f"/admin/collections/{spy['id']}",
        json={"authors": ["Tatsuya Endo"]},
    ).status_code == 204

    detail = admin.get(f"/collections/{spy['id']}").json()
    volume = next(book for book in detail["books"] if book["title"] == "003")
    assert [author["name"] for author in volume["authors"]] == ["Tatsuya Endo"]


def test_partial_edits_keep_other_fields_and_blank_values_clear_them(scanned, admin):
    spy = _spy(admin)
    url = f"/admin/collections/{spy['id']}"
    assert admin.patch(url, json={"status": "completed", "first_published": 2019, "authors": ["Endo"]}).status_code == 204
    assert admin.patch(url, json={"language": "es"}).status_code == 204
    detail = admin.get(f"/collections/{spy['id']}").json()
    assert (detail["status"], detail["first_published"], detail["authors"]) == ("completed", 2019, ["Endo"])

    cleared = {"status": None, "first_published": None, "authors": [], "description": ""}
    assert admin.patch(url, json=cleared).status_code == 204
    detail = admin.get(f"/collections/{spy['id']}").json()
    assert (detail["status"], detail["first_published"], detail["authors"], detail["language"]) == (
        None, None, [], "es",
    )
    assert admin.patch(url, json={"name": None}).status_code == 204
    assert detail["name"] == admin.get(f"/collections/{spy['id']}").json()["name"]


@pytest.mark.parametrize(
    "body",
    [
        {"name": ""},
        {"first_published": 1},
        {"first_published": 2200},
        {"status": "terminado"},
        {"mangadex_id": "no-es-un-uuid"},
        {"authors": [""]},
        {"description": "x" * 8001},
    ],
)
def test_invalid_collection_metadata_is_rejected(scanned, admin, body):
    assert admin.patch(f"/admin/collections/{_spy(admin)['id']}", json=body).status_code == 422


def test_metadata_search_suggests_spanish_synopses_from_mangadex(scanned, admin, reader, monkeypatch):
    calls: list[str] = []

    def fetch(url: str) -> dict:
        calls.append(url)
        other = _item(description={"en": "Only English"}, title={"ja-ro": "Otro"}, status="unknown")
        return {"data": [_item(), other, {"id": 5}]}

    monkeypatch.setattr(mangadex, "fetch_json", fetch)
    spy = _spy(admin)
    url = f"/admin/collections/{spy['id']}/metadata-search"
    assert reader.get(url).status_code == 403
    assert admin.get("/admin/collections/99999/metadata-search").status_code == 404

    results = admin.get(url).json()
    assert "title=Spy+Family" in calls[0] and calls[0].startswith("https://api.mangadex.org/manga?")
    assert results[0] == {
        "id": MANGA_ID,
        "title": "Spy x Family",
        "spanish_title": None,
        "year": 2019,
        "status": "completed",
        "volumes": None,
        "chapters": None,
        "authors": ["Endo Tatsuya"],
        "genres": ["Comedia", "Acción"],
        "description": "Un espía forma una familia falsa.",
        "description_language": "es",
        "url": f"https://mangadex.org/title/{MANGA_ID}",
    }
    assert (results[1]["title"], results[1]["description"], results[1]["description_language"]) == (
        "Otro", "Only English", "en",
    )
    assert results[1]["status"] is None
    assert len(results) == 2

    admin.get(url, params={"q": "Hunter x Hunter"})
    assert "title=Hunter+x+Hunter" in calls[1]


def test_metadata_search_reports_mangadex_failures(scanned, admin, monkeypatch):
    def fail(url: str) -> dict:
        raise mangadex.MetadataError("No se pudo contactar con MangaDex.")

    monkeypatch.setattr(mangadex, "fetch_json", fail)
    response = admin.get(f"/admin/collections/{_spy(admin)['id']}/metadata-search")
    assert (response.status_code, response.json()["detail"]) == (502, "No se pudo contactar con MangaDex.")

    monkeypatch.setattr(mangadex, "fetch_json", lambda url: {"data": "nope"})
    assert admin.get(f"/admin/collections/{_spy(admin)['id']}/metadata-search").status_code == 502


def _real_entry() -> dict:
    """Trimmed copy of what GET /manga/{id} returns for My Hero Academia."""
    return {
        "id": "4f3bcae4-2d96-4c9d-932c-90181d9c873e",
        "type": "manga",
        "attributes": {
            "title": {"ja-ro": "Boku no Hero Academia"},
            "altTitles": [
                {"ja": "僕のヒーローアカデミア"},
                {"en": "My Hero Academia"},
                {"es-la": "Mi Academia de Héroes (Latam)"},
                {"es": "Mi Academia de Héroes"},
            ],
            "description": {
                "en": "A boy without a quirk.\n___\n**Note: a takedown notice was sent.**",
                "es": "Un día, un niño de cuatro años.  \n  \nSin embargo, todo cambia.",
            },
            "originalLanguage": "ja",
            "lastVolume": "42",
            "lastChapter": "431",
            "publicationDemographic": "shounen",
            "status": "completed",
            "year": 2014,
            "contentRating": "suggestive",
            "tags": [
                {"attributes": {"group": "genre", "name": {"en": "Sci-Fi"}}},
                {"attributes": {"group": "theme", "name": {"en": "Monsters"}}},
                {"attributes": {"group": "genre", "name": {"en": "Action"}}},
                {"attributes": {"group": "content", "name": {"en": "Gore"}}},
                {"attributes": {"group": "theme", "name": {"en": "School Life"}}},
            ],
            "state": "published",
        },
        "relationships": [
            {"id": "a", "type": "author", "attributes": {"name": "Horikoshi Kohei"}},
            {"id": "a", "type": "artist", "attributes": {"name": "Horikoshi Kohei"}},
            {"id": "c", "type": "cover_art"},
            {"id": "m", "type": "manga", "related": "doujinshi"},
        ],
    }


def test_a_real_mangadex_entry_maps_to_a_candidate():
    entry = _real_entry()
    assert mangadex._candidate(entry) == {
        "id": "4f3bcae4-2d96-4c9d-932c-90181d9c873e",
        "title": "My Hero Academia",
        "spanish_title": "Mi Academia de Héroes",
        "year": 2014,
        "status": "completed",
        "volumes": 42,
        "chapters": 431,
        "authors": ["Horikoshi Kohei"],
        "genres": ["Ciencia ficción", "Acción", "Monstruos", "Vida escolar", "Shōnen"],
        "description": "Un día, un niño de cuatro años.\n\nSin embargo, todo cambia.",
        "description_language": "es",
        "url": "https://mangadex.org/title/4f3bcae4-2d96-4c9d-932c-90181d9c873e",
    }
    english = mangadex._description({"en": entry["attributes"]["description"]["en"]})
    assert english == ("A boy without a quirk.", "en")
    entry["attributes"]["altTitles"] = []
    assert mangadex._candidate(entry)["title"] == "Boku no Hero Academia"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("completed", "completed"), ("ongoing", "ongoing"), ("hiatus", "hiatus"), ("cancelled", "cancelled"),
     (" Completed ", "completed"), ("published", None), ("", None), (None, None)],
)
def test_publication_status_is_taken_from_the_status_attribute(value, expected):
    entry = _real_entry()
    entry["attributes"]["status"] = value
    assert mangadex._candidate(entry)["status"] == expected


def test_availability_compares_the_volumes_owned_with_the_total(scanned, admin, reader):
    spy = _spy(admin)
    url = f"/admin/collections/{spy['id']}"

    def detail() -> dict:
        return reader.get(f"/collections/{spy['id']}").json()

    fields = ("total_volumes", "total_chapters", "owned_volumes", "availability")
    assert tuple(detail()[key] for key in fields) == (None, None, 2, None)
    assert admin.patch(url, json={"total_volumes": 2, "total_chapters": 11}).status_code == 204
    assert tuple(detail()[key] for key in fields) == (2, 11, 2, "available")
    assert admin.patch(url, json={"total_volumes": 5}).status_code == 204
    assert tuple(detail()[key] for key in fields) == (5, 11, 2, "partial")
    assert admin.patch(url, json={"total_volumes": None, "total_chapters": None}).status_code == 204
    assert tuple(detail()[key] for key in fields) == (None, None, 2, None)
    for body in ({"total_volumes": 0}, {"total_chapters": -1}, {"total_volumes": 100001}, {"total_volumes": "x"}):
        assert admin.patch(url, json=body).status_code == 422, body


def test_volume_availability_counts_ranges_and_ignores_specials():
    books = [
        SimpleNamespace(series_index=1, series_index_end=10),
        SimpleNamespace(series_index=11, series_index_end=None),
        SimpleNamespace(series_index=24.1, series_index_end=None),
        SimpleNamespace(series_index=None, series_index_end=None),
    ]
    assert catalog.volume_availability(books, None) == (11, None)
    assert catalog.volume_availability(books, 11) == (11, "available")
    assert catalog.volume_availability(books, 12) == (11, "partial")
    assert catalog.volume_availability(books, 5) == (5, "available")
    assert catalog.volume_availability([], 3) == (0, "partial")


def test_description_prefers_latin_american_spanish_over_english():
    texts = {"en": "English", "es-la": "Latino"}
    assert mangadex._description(texts) == ("Latino", "es")
    assert mangadex._description({"en": "English"}) == ("English", "en")
    assert mangadex._description({"fr": "Français"}) == (None, None)
    assert mangadex._description({"es": "   "}) == (None, None)


def test_clean_description_drops_markdown_and_trailing_link_sections():
    raw = (
        "Un **espía** debe [formar una familia](https://example.org) para su misión.\r\n\r\n\r\n"
        "*Comedia* de acción.\n\n---\n**Links**\n- [Web](https://example.org)\n"
    )
    assert mangadex.clean_description(raw) == (
        "Un espía debe formar una familia para su misión.\n\nComedia de acción."
    )
