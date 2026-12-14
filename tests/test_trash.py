import errno

from app.services import trash
from app.services.scanner import ScanManager, scan_manager
from tests import factories

HOBBIT = "El Hobbit - J. R. R. Tolkien"


def _book(client, title: str, fmt: str = "epub") -> dict:
    items = client.get("/books", params={"q": title, "size": 10}).json()["items"]
    return next(item for item in items if item["title"] == title and item["format"] == fmt)


def _names(folder) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def test_deleting_a_book_moves_its_files_to_the_trash(scanned, reader, admin):
    hobbit = _book(reader, "El Hobbit")
    reader.put(f"/books/{hobbit['id']}/state", json={"is_favorite": True})
    assert reader.delete(f"/books/{hobbit['id']}").status_code == 403
    assert admin.delete(f"/books/{hobbit['id']}").status_code == 204

    assert _names(scanned / ".papelera" / "Libros" / "_oneshots") == [f"{HOBBIT}.epub", f"{HOBBIT}.jpg"]
    assert _names(scanned / "Libros" / "_oneshots") == ["Manual de estilo.pdf"]
    assert reader.get(f"/books/{hobbit['id']}").status_code == 404
    assert reader.get("/books", params={"favorite": True}).json()["total"] == 0
    libros = next(item for item in reader.get("/libraries").json() if item["slug"] == "libros")
    assert (libros["book_count"], libros["oneshot_count"]) == (3, 1)


def test_a_cover_shared_with_another_format_stays(scanned, admin):
    factories.make_pdf(scanned / "Libros" / "_oneshots" / f"{HOBBIT}.pdf", pages=2)
    scan_manager.run()
    assert admin.delete(f"/books/{_book(admin, 'El Hobbit')['id']}").status_code == 204
    assert _names(scanned / ".papelera" / "Libros" / "_oneshots") == [f"{HOBBIT}.epub"]
    assert (scanned / "Libros" / "_oneshots" / f"{HOBBIT}.jpg").exists()


def test_admins_bulk_delete_everything_a_filter_matches(scanned, reader, admin):
    assert reader.get("/books/ids").status_code == 403
    assert reader.post("/books/delete", json={"book_ids": [1]}).status_code == 403

    ids = admin.get("/books/ids", params={"library": "comics"}).json()
    assert len(ids) == 3
    result = admin.post("/books/delete", json={"book_ids": [*ids, ids[0], 99999]}).json()
    assert sorted(result["deleted"]) == sorted(ids)
    assert result["failed"] == [{"id": 99999, "title": None, "detail": "Libro no encontrado."}]

    comics = next(item for item in admin.get("/libraries").json() if item["slug"] == "comics")
    assert (comics["book_count"], comics["collection_count"]) == (0, 0)
    assert admin.get("/collections", params={"library": "comics"}).json()["items"] == []
    assert _names(scanned / ".papelera" / "Comics" / "Spy Family") == [
        "Spy Family - Tomo 01 (#001-005).cbz",
        "Spy Family - Tomo 02 (#006-011).cbz",
    ]

    scan_manager.run()
    assert [item["slug"] for item in admin.get("/libraries").json()] == ["comics", "libros"]
    assert admin.get("/books").json()["total"] == 4


def test_second_delete_is_rejected_while_one_is_running(scanned, admin):
    book = _book(admin, "El Hobbit")
    with trash.deletion_slot() as acquired:
        assert acquired
        response = admin.post("/books/delete", json={"book_ids": [book["id"]]})
    assert response.status_code == 409
    assert response.json()["detail"] == "Hay una eliminación en curso: espera a que termine."
    assert (scanned / "Libros" / "_oneshots" / f"{HOBBIT}.epub").exists()


def test_admin_can_read_active_deletion_progress(admin):
    trash.begin_deletion(3)
    trash.advance_deletion()
    try:
        assert admin.get("/books/delete/status").json() == {
            "active": True,
            "processed": 1,
            "total": 3,
        }
    finally:
        trash.end_deletion()


def test_bulk_delete_accepts_500_ids_but_rejects_501(admin):
    ids = list(range(1, 501))
    assert admin.post("/books/delete", json={"book_ids": ids}).status_code == 200
    response = admin.post("/books/delete", json={"book_ids": [*ids, 501]})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "book_ids"]


def test_books_whose_files_cannot_move_are_kept(scanned, admin, monkeypatch):
    def read_only(*_args):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr("app.services.trash.shutil.move", read_only)
    hobbit = _book(admin, "El Hobbit")
    assert admin.post("/books/delete", json={"book_ids": [hobbit["id"]]}).json() == {
        "deleted": [],
        "failed": [
            {"id": hobbit["id"], "title": "El Hobbit", "detail": "La carpeta de datos está montada en solo lectura."}
        ],
    }
    assert admin.delete(f"/books/{hobbit['id']}").status_code == 409
    assert admin.get(f"/books/{hobbit['id']}").status_code == 200

    monkeypatch.setattr(ScanManager, "running", property(lambda _self: True))
    assert admin.post("/books/delete", json={"book_ids": [hobbit["id"]]}).status_code == 409
