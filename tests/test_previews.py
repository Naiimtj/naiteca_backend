from app.config import get_settings


def _book(client, title: str) -> dict:
    items = client.get("/books", params={"q": title}).json()["items"]
    return next(item for item in items if item["title"] == title)


def test_text_reader_serves_pages_and_assets(scanned, reader):
    stone = _book(reader, "Harry Potter y la piedra filosofal")
    manifest = reader.get(f"/books/{stone['id']}/read").json()
    assert manifest["kind"] == "text"
    assert 1 < manifest["page_count"] == len(manifest["pages"])
    assert manifest["pages"][0] == [{"type": "img", "asset": 0}]
    asset = reader.get(f"/books/{stone['id']}/read/assets/0", params={"v": manifest["version"]})
    assert asset.status_code == 200 and asset.headers["content-type"] == "image/webp"
    assert reader.get(f"/books/{stone['id']}/read/assets/9").status_code == 404
    assert reader.get(f"/books/{stone['id']}/read/pages/1").status_code == 404


def test_text_reader_serves_embedded_fonts(scanned, reader, db, monkeypatch):
    from app import formats
    from app.formats.base import TextDocument
    from app.models import Book
    from app.services import previews

    stone = _book(reader, "Harry Potter y la piedra filosofal")
    book = db.get(Book, stone["id"])
    font_data = b"wOF2" + b"private-font" * 12
    monkeypatch.setattr(
        formats,
        "extract_text",
        lambda *_args: TextDocument(
            pages=[[{"type": "p", "runs": [{"t": "Texto", "f": "Book Serif"}]}]],
            assets=[],
            fonts=[{
                "family": "Book Serif",
                "data": font_data,
                "style": "normal",
                "weight": "400",
                "format": "woff2",
                "media_type": "font/woff2",
            }],
        ),
    )
    previews.purge(book.id)

    manifest = reader.get(f"/books/{book.id}/read").json()
    assert manifest["fonts"] == [{
        "asset": 0,
        "family": "Book Serif",
        "style": "normal",
        "weight": "400",
        "format": "woff2",
    }]
    font = reader.get(f"/books/{book.id}/read/fonts/0", params={"v": manifest["version"]})
    assert font.status_code == 200
    assert font.headers["content-type"] == "font/woff2"
    assert font.content == font_data
    assert reader.get(f"/books/{book.id}/read/fonts/1").status_code == 404


def test_comic_reader_serves_every_page(scanned, reader, client):
    spy = _book(reader, "Spy Family - Tomo 01")
    book_id = spy["id"]
    manifest = reader.get(f"/books/{book_id}/read").json()
    assert manifest == {
        "kind": "images",
        "page_count": 20,
        "total_pages": 20,
        "page_dimensions": [[400, 620]] * 20,
        "book_id": book_id,
        "version": manifest["version"],
    }
    first = reader.get(f"/books/{book_id}/read/pages/1")
    assert first.status_code == 200 and first.content[:2] == b"\xff\xd8"
    assert reader.get(f"/books/{book_id}/read/pages/16").status_code == 200
    assert reader.get(f"/books/{book_id}/read/pages/21").status_code == 404
    assert reader.get(f"/books/{book_id}/read/pages/0").status_code == 404
    assert client.get(f"/books/{book_id}/read").status_code == 401
    assert client.get(f"/books/{book_id}/read/pages/16").status_code == 401


def test_reader_ignores_manifests_left_by_the_removed_preview(scanned, reader, db):
    from app.models import Book
    from app.services import previews

    spy = _book(reader, "Spy Family - Tomo 01")
    stale = get_settings().cache_dir / "previews" / str(spy["id"]) / previews.fingerprint(db.get(Book, spy["id"]))
    stale.mkdir(parents=True)
    (stale / "manifest.json").write_text('{"kind": "images", "page_count": 15, "total_pages": 20}', encoding="utf-8")
    assert reader.get(f"/books/{spy['id']}/read").json()["page_count"] == 20


def test_comic_page_render_does_not_hold_database_connection(scanned, reader, monkeypatch):
    from app.db import engine
    from app import formats
    from app.services import previews

    spy = _book(reader, "Spy Family - Tomo 01")
    render_page = previews.page_image
    render_pages = formats.render_pages
    requested = []

    def check_pages(path, fmt, indices, width):
        requested.append(indices)
        return render_pages(path, fmt, indices, width)

    def check_connection(book, number):
        assert engine.pool.checkedout() == 0
        return render_page(book, number)

    monkeypatch.setattr(formats, "render_pages", check_pages)
    monkeypatch.setattr(previews, "page_image", check_connection)
    assert reader.get(f"/books/{spy['id']}/read/pages/16").status_code == 200
    assert requested == [[15]]


def test_concurrent_comic_pages_render_in_parallel_and_only_once(scanned, reader, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from app import formats

    book = _book(reader, "Spy Family - Tomo 01")
    url = f"/books/{book['id']}/read/pages"
    both_rendering = threading.Barrier(2, timeout=3)
    render_pages = formats.render_pages
    rendered = []

    def track_render(path, fmt, indices, width):
        rendered.extend(indices)
        both_rendering.wait()
        return render_pages(path, fmt, indices, width)

    monkeypatch.setattr(formats, "render_pages", track_render)
    with ThreadPoolExecutor(max_workers=3) as pool:
        responses = list(pool.map(reader.get, [f"{url}/1", f"{url}/2", f"{url}/1"]))
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert sorted(rendered) == [0, 1]
    assert responses[0].content == responses[2].content != responses[1].content


def test_file_response_does_not_hold_database_connection(scanned, reader, monkeypatch):
    from fastapi.responses import FileResponse

    from app.db import engine

    spy = _book(reader, "Spy Family - Tomo 01")
    send_file = FileResponse.__call__

    async def check_connection(response, scope, receive, send):
        assert engine.pool.checkedout() == 0
        await send_file(response, scope, receive, send)

    monkeypatch.setattr(FileResponse, "__call__", check_connection)
    assert reader.get(f"/books/{spy['id']}/cover").status_code == 200


def test_reader_requires_download_permission(scanned, reader, admin):
    stone = _book(reader, "Harry Potter y la piedra filosofal")
    book_id = stone["id"]
    assert reader.get(f"/books/{book_id}/read").json()["kind"] == "text"
    assert reader.get(f"/books/{book_id}/read/assets/0").status_code == 200
    assert reader.get(f"/books/{book_id}/read/fonts/0").status_code == 404

    user_id = next(item["id"] for item in admin.get("/admin/users").json() if item["username"] == "lector")
    admin.patch(f"/admin/users/{user_id}", json={"can_download": False})
    assert reader.get(f"/books/{book_id}/read").status_code == 403
    assert reader.get(f"/books/{book_id}/read/assets/0").status_code == 403
    assert reader.get(f"/books/{book_id}/read/fonts/0").status_code == 403
    assert reader.get(f"/books/{book_id}/preview").status_code == 404


def test_pdf_reader(scanned, reader):
    manual = _book(reader, "Manual de estilo")
    manifest = reader.get(f"/books/{manual['id']}/read").json()
    assert (manifest["kind"], manifest["page_count"], manifest["total_pages"]) == ("images", 18, 18)
    assert len(manifest["page_dimensions"]) == 18
    assert all(width > 0 and height > 0 for width, height in manifest["page_dimensions"])
    assert reader.get(f"/books/{manual['id']}/read/pages/3").status_code == 200


def test_reader_requires_authentication(scanned, reader, client):
    spy = _book(reader, "Spy Family - Tomo 01")
    assert client.get(f"/books/{spy['id']}/read").status_code == 401
    assert client.get(f"/books/{spy['id']}/read/pages/1").status_code == 401
    assert client.get(f"/books/{spy['id']}/cover").status_code == 401


def test_changed_file_invalidates_the_reader_cache(scanned, reader):
    from app.services.scanner import scan_manager
    from tests import factories

    spy = _book(reader, "Spy Family - Tomo 01")
    old = reader.get(f"/books/{spy['id']}/read").json()["version"]
    factories.make_cbz(scanned / "Comics" / "Spy Family" / "Spy Family - Tomo 01 (#001-005).cbz", pages=6)
    # rewriting a file in place doesn't change its folder's mtime; a deep scan re-reads it anyway.
    scan_manager.run(deep=True)
    manifest = reader.get(f"/books/{spy['id']}/read").json()
    assert manifest["version"] != old
    assert manifest["page_count"] == 6
