import gzip
import os
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pymysql
import pytest

from app.config import get_settings
from app.db import Base
from app.migrations import head_revision
from app.routers import admin as admin_router
from app.services import backups, covers
from app.services import scanner as scanner_module
from tests import factories


def _write_dump(tier: str, name: str, mtime: int) -> None:
    folder = get_settings().backup_dir / tier
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(gzip.compress(b"-- dump"))
    os.utime(path, (mtime, mtime))


def test_backups_are_listed_newest_first_and_downloadable(admin):
    _write_dump("daily", "daily_20260101_020000.sql.gz", 1_767_225_600)
    _write_dump("yearly", "yearly_20260101_043000.sql.gz", 1_767_240_000)
    listed = admin.get("/admin/backups").json()
    assert [(item["tier"], item["name"]) for item in listed] == [
        ("yearly", "yearly_20260101_043000.sql.gz"),
        ("daily", "daily_20260101_020000.sql.gz"),
    ]
    download = admin.get("/admin/backups/daily/daily_20260101_020000.sql.gz")
    assert download.status_code == 200 and gzip.decompress(download.content) == b"-- dump"


def test_backup_downloads_reject_traversal(admin):
    assert admin.get("/admin/backups/daily/..%2F..%2Fetc%2Fpasswd").status_code == 404
    assert admin.get("/admin/backups/secret/whatever.sql.gz").status_code == 404


def test_manual_backup_requires_mysql(admin):
    response = admin.post("/admin/backups")
    assert response.status_code == 503
    assert "MySQL" in response.json()["detail"]


def test_scan_endpoint_and_stats(library, admin, monkeypatch):
    monkeypatch.setattr(
        scanner_module.scan_manager,
        "start",
        lambda library_id=None, deep=False: bool(scanner_module.scan_manager.run(library_id, deep)),
    )
    started = admin.post("/admin/scan", json={})
    assert started.status_code == 202
    status = admin.get("/admin/scan").json()
    assert (status["state"], status["added"], status["errors"]) == ("idle", 7, [])

    stats = admin.get("/admin/stats").json()
    assert stats["totals"]["books"] == 7 and stats["totals"]["users"] == 1
    assert {item["format"] for item in stats["formats"]} == {"epub", "pdf", "cbz", "cbr"}
    assert sum(item["size_bytes"] for item in stats["libraries"]) == stats["totals"]["size_bytes"] > 0


def test_admin_metadata_edit_locks_the_book(scanned, admin):
    hobbit = next(item for item in admin.get("/books", params={"q": "hobbit"}).json()["items"])
    response = admin.patch(
        f"/admin/books/{hobbit['id']}",
        json={"title": "El Hobbit (edición revisada)", "authors": ["J. R. R. Tolkien", "Alan Lee"], "tags": ["Clásico"]},
    )
    assert response.status_code == 204
    detail = admin.get(f"/books/{hobbit['id']}").json()
    assert detail["title"] == "El Hobbit (edición revisada)"
    assert [author["name"] for author in detail["authors"]] == ["J. R. R. Tolkien", "Alan Lee"]
    assert [tag["name"] for tag in detail["tags"]] == ["Clásico"]
    assert detail["metadata_locked"] is True

    cleared = admin.patch(
        f"/admin/books/{hobbit['id']}",
        json={"subtitle": None, "description": "", "publisher": " ", "published": "", "isbn": None, "language": None},
    )
    assert cleared.status_code == 204
    assert admin.patch(f"/admin/books/{hobbit['id']}", json={"published": "ayer"}).status_code == 422

    scanner_module.scan_manager.run()
    assert admin.get(f"/books/{hobbit['id']}").json()["title"] == "El Hobbit (edición revisada)"
    assert admin.get("/books", params={"q": "alan lee"}).json()["total"] == 1


def test_admin_metadata_edit_accepts_number_ranges(scanned, admin):
    items = admin.get("/books", params={"library": "comics"}).json()["items"]
    spy = next(item for item in items if item["title"] == "Spy Family - Tomo 01")
    url = f"/admin/books/{spy['id']}"
    assert admin.patch(url, json={"series_index": 1, "series_index_end": 5}).status_code == 204
    detail = admin.get(f"/books/{spy['id']}").json()
    assert (detail["series_index"], detail["series_index_end"]) == (1, 5)
    assert admin.patch(url, json={"series_index": 5, "series_index_end": 5}).status_code == 422
    assert admin.patch(url, json={"series_index": 8}).status_code == 422
    assert admin.patch(url, json={"series_index": 2, "series_index_end": None}).status_code == 204
    assert admin.get(f"/books/{spy['id']}").json()["series_index_end"] is None


def _asterix(client) -> dict:
    return client.get("/books", params={"q": "menhir"}).json()["items"][0]


def test_admins_upload_and_remove_book_covers(scanned, admin, reader, monkeypatch):
    book_id = _asterix(admin)["id"]
    url = f"/admin/books/{book_id}/cover"
    png = {"content": factories.image_bytes((10, 200, 30), fmt="PNG"), "headers": {"Content-Type": "image/png"}}
    assert reader.put(url, **png).status_code == 403
    assert admin.put(url, content=b"<svg/>", headers={"Content-Type": "image/svg+xml"}).status_code == 415
    assert admin.put(url, content=b"no es una imagen", headers={"Content-Type": "image/png"}).status_code == 422
    assert admin.put("/admin/books/99999/cover", **png).status_code == 404
    assert admin.put(url, **png).status_code == 204

    detail = admin.get(f"/books/{book_id}").json()
    assert (detail["cover_source"], detail["placeholder"], detail["cover"]["available"]) == ("upload", None, True)
    covers.cover_path("custom", book_id, "thumb").unlink()  # rebuilt from the database copy
    image = admin.get(f"/books/{book_id}/cover", params={"v": detail["cover"]["version"]})
    assert image.status_code == 200 and image.content[:4] == b"RIFF"
    scanner_module.scan_manager.run(deep=True)
    assert admin.get(f"/books/{book_id}").json()["cover_source"] == "upload"

    monkeypatch.setattr(admin_router, "MAX_COVER_BYTES", 10)
    assert admin.put(url, **png).status_code == 413
    assert admin.delete(url).status_code == 204
    detail = admin.get(f"/books/{book_id}").json()
    assert detail["cover_source"] == "embedded" and detail["placeholder"] is not None
    assert not covers.cover_path("custom", book_id, "full").exists()


def test_admins_choose_poster_or_first_page_covers(scanned, admin, reader):
    asterix = _asterix(admin)
    collection_id = asterix["collection"]["id"]
    detail = admin.get(f"/books/{asterix['id']}").json()
    assert (detail["cover_mode"], detail["collection_cover_mode"]) == (None, "poster")
    assert reader.put(f"/admin/collections/{collection_id}/cover-mode", json={"mode": "page"}).status_code == 403
    assert admin.put(f"/admin/collections/{collection_id}/cover-mode", json={"mode": "otra"}).status_code == 422

    assert admin.put(f"/admin/collections/{collection_id}/cover-mode", json={"mode": "page"}).status_code == 204
    assert admin.get(f"/collections/{collection_id}").json()["cover_mode"] == "page"
    book = admin.get(f"/books/{asterix['id']}").json()
    assert (book["placeholder"], book["cover"]["available"], book["collection_cover_mode"]) == (None, True, "page")

    assert admin.put(f"/admin/books/{asterix['id']}/cover-mode", json={"mode": "poster"}).status_code == 204
    assert admin.get(f"/books/{asterix['id']}").json()["placeholder"]["collection_id"] == collection_id
    # choosing for the whole collection again resets the exceptions of its volumes
    assert admin.put(f"/admin/collections/{collection_id}/cover-mode", json={"mode": "page"}).status_code == 204
    book = admin.get(f"/books/{asterix['id']}").json()
    assert (book["cover_mode"], book["placeholder"]) == (None, None)


def test_poster_covers_without_a_collection_image_blur_the_first_volume(scanned, admin):
    spy = admin.get("/collections", params={"q": "spy"}).json()["items"][0]
    detail = admin.get(f"/collections/{spy['id']}").json()
    first, second = detail["books"]
    assert (detail["poster"]["available"], detail["cover_mode"], second["placeholder"]) == (False, "page", None)

    assert admin.put(f"/admin/collections/{spy['id']}/cover-mode", json={"mode": "poster"}).status_code == 204
    detail = admin.get(f"/collections/{spy['id']}").json()
    expected = {"collection_id": spy["id"], "poster": first["cover"], "book_id": first["id"]}
    assert [book["placeholder"] for book in detail["books"]] == [expected, expected]
    # the collection card and page keep showing page one of the first volume
    assert all(book["cover"]["available"] for book in detail["books"])
    assert admin.get("/collections", params={"q": "spy"}).json()["items"][0]["preview"][1]["placeholder"] == expected
    assert admin.get(f"/books/{second['id']}").json()["placeholder"] == expected
    shelf = admin.post("/shelves", json={"name": "Espías"}).json()
    assert admin.post(f"/shelves/{shelf['id']}/books", json={"book_id": second["id"]}).status_code == 204
    assert admin.get("/shelves").json()[0]["preview"][0]["placeholder"] == expected

    # an image next to the file still wins
    folder = scanned / "Comics" / "Spy Family"
    (folder / "Spy Family - Tomo 02 (#006-011).png").write_bytes(factories.image_bytes(fmt="PNG"))
    scanner_module.scan_manager.run(deep=True)
    tomo = admin.get(f"/books/{second['id']}").json()
    assert (tomo["cover_source"], tomo["placeholder"]) == ("sidecar", None)


def test_admins_upload_and_remove_collection_images(scanned, admin, reader):
    collections = admin.get("/collections", params={"library": "comics"}).json()["items"]
    asterix, spy = (f"/collections/{item['id']}" for item in collections)
    url = f"/admin{spy}/poster"
    png = {"content": factories.image_bytes((10, 30, 200), fmt="PNG"), "headers": {"Content-Type": "image/png"}}
    assert admin.get(asterix).json()["poster_source"] == "folder"
    assert reader.put(url, **png).status_code == 403
    assert admin.put(url, content=b"<svg/>", headers={"Content-Type": "image/svg+xml"}).status_code == 415
    assert admin.put("/admin/collections/99999/poster", **png).status_code == 404
    assert admin.put(url, **png).status_code == 204

    detail = admin.get(spy).json()
    assert (detail["poster_source"], detail["poster"]["available"], detail["cover_mode"]) == ("upload", True, "poster")
    # comics without their own image now show the uploaded image with their number
    assert detail["books"][0]["placeholder"]["poster"] == detail["poster"]
    spy_id = detail["id"]
    covers.cover_path("custom-collections", spy_id, "thumb").unlink()
    image = admin.get(f"{spy}/poster", params={"v": detail["poster"]["version"]})
    assert image.status_code == 200 and image.content[:4] == b"RIFF"
    scanner_module.scan_manager.run(deep=True)
    assert admin.get(spy).json()["poster_source"] == "upload"

    assert admin.delete(url).status_code == 204
    detail = admin.get(spy).json()
    assert (detail["poster_source"], detail["poster"]["available"]) == (None, False)
    assert detail["books"][0]["placeholder"] is None
    assert not covers.cover_path("custom-collections", spy_id, "full").exists()


def test_library_edit_form_payload_is_accepted(scanned, admin):
    libros = next(item for item in admin.get("/admin/libraries").json() if item["folder"] == "Libros")
    url = f"/admin/libraries/{libros['id']}"
    form = {"name": "Biblioteca familiar", "kind": "books", "description": None, "is_visible": True, "sort_order": 0}
    response = admin.patch(url, json=form)
    assert response.status_code == 200
    assert (response.json()["name"], response.json()["description"]) == ("Biblioteca familiar", None)
    assert admin.patch(url, json={"description": "  "}).json()["description"] is None
    assert admin.patch(url, json={"description": "x" * 501}).status_code == 422


@pytest.mark.parametrize(("folder", "title", "replacement"), [
    ("Libros", "El Hobbit", "Libros nuevos"),
    ("Comics", "Spy Family - Tomo 01", "Comics nuevos"),
])
def test_deleted_library_keeps_identity_and_reader_state_on_reimport(
    scanned, admin, reader, folder, title, replacement,
):
    library = next(item for item in admin.get("/admin/libraries").json() if item["folder"] == folder)
    books = admin.get("/books", params={"library": library["slug"]}).json()["items"]
    book = next(item for item in books if item["title"] == title)
    original_ids = {item["id"] for item in books}
    collection_id = book["collection"]["id"] if book["collection"] else None
    assert admin.patch(
        f"/admin/books/{book['id']}",
        json={"description": "Metadatos conservados"},
    ).status_code == 204
    user_id = reader.get("/auth/me").json()["id"]
    assert admin.patch(
        f"/admin/users/{user_id}",
        json={"restrict_libraries": True, "library_ids": [library["id"]]},
    ).status_code == 200
    assert reader.put(f"/books/{book['id']}/state", json={
        "status": "read", "is_favorite": True, "reading_page": 1,
        "reading_total": 20, "bookmarks": [0.25],
    }).status_code == 200

    deleted = admin.delete(f"/admin/libraries/{library['id']}")

    assert deleted.status_code == 204
    assert reader.get("/libraries").json() == []
    assert reader.get(f"/books/{book['id']}").status_code == 404
    managed = next(item for item in admin.get("/admin/users").json() if item["id"] == user_id)
    assert managed["library_ids"] == []
    assert all(item["id"] != library["id"] for item in admin.get("/admin/libraries").json())
    assert all(item["id"] != library["id"] for item in admin.get("/admin/stats").json()["libraries"])

    assert scanner_module.scan_manager.run().errors == []
    assert all(item["id"] != library["id"] for item in admin.get("/admin/libraries").json())

    (scanned / folder).rename(scanned / replacement)
    status = scanner_module.scan_manager.run(deep=True)

    assert status.errors == []
    assert (status.added, status.removed) == (0, 0)
    restored_library = next(
        item for item in admin.get("/admin/libraries").json()
        if item["folder"] == replacement
    )
    restored_ids = {
        item["id"]
        for item in admin.get("/books", params={"library": restored_library["slug"]}).json()["items"]
    }
    assert restored_ids == original_ids
    assert admin.patch(
        f"/admin/users/{user_id}", json={"restrict_libraries": False}
    ).status_code == 200
    detail = reader.get(f"/books/{book['id']}").json()
    assert detail["description"] == "Metadatos conservados"
    if collection_id is not None:
        assert detail["collection"]["id"] == collection_id
    state = detail["state"]
    assert state["status"] == "read"
    assert state["is_favorite"] is True
    assert state["bookmarks"] == [0.25]


# ------------------------------------------------------------------- restores
def _dump_text(*, revision: str = "0008_drop_last_viewed", extra: str = "", end: bool = True, library_columns: tuple[str, ...] = (), book_columns: tuple[str, ...] = (), user_columns: tuple[str, ...] = ()) -> bytes:
    added = {
        name: "".join(f"  `{column}` text DEFAULT NULL,\n" for column in columns)
        for name, columns in (("users", user_columns), ("libraries", library_columns), ("books", book_columns))
    }
    tables = "".join(
        f"DROP TABLE IF EXISTS `{name}`;\n"
        f"CREATE TABLE `{name}` (\n  `id` int NOT NULL,\n"
        f"{added[name]}  PRIMARY KEY (`id`)\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;\n"
        f"LOCK TABLES `{name}` WRITE;\n/*!40000 ALTER TABLE `{name}` DISABLE KEYS */;\n"
        f"INSERT INTO `{name}` VALUES (1),(2);\n/*!40000 ALTER TABLE `{name}` ENABLE KEYS */;\nUNLOCK TABLES;\n"
        for name in ("users", "libraries", "books")
    )
    text = (
        "-- MariaDB dump 10.19\n/*M!999999\\- enable the sandbox mode */ \n"
        "/*!40101 SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='NO_AUTO_VALUE_ON_ZERO' */;\n"
        "/*!40103 SET TIME_ZONE='+00:00' */;\n"
        f"{tables}"
        "DROP TABLE IF EXISTS `alembic_version`;\n"
        "CREATE TABLE `alembic_version` (\n  `version_num` varchar(32) NOT NULL\n) ENGINE=InnoDB;\n"
        f"INSERT INTO `alembic_version` VALUES ('{revision}');\n{extra}"
    )
    return (text + ("-- Dump completed on 2026-11-03  2:30:01\n" if end else "")).encode()


def _dump_file(tmp_path, content: bytes):
    path = tmp_path / "dump.sql.gz"
    path.write_bytes(gzip.compress(content))
    return path


def _inspect(path, *, strict_schema: bool = False) -> str:
    with path.open("rb") as source:
        return backups.inspect_dump(source, strict_schema=strict_schema)


def test_a_complete_mysqldump_file_passes_inspection(tmp_path):
    path = _dump_file(tmp_path, _dump_text())
    assert _inspect(path) == "0008_drop_last_viewed"
    with path.open("rb") as source:
        statements = list(backups._statements(source))
    # the MariaDB sandbox comment line must not swallow the statement that follows it
    assert statements[0].startswith("/*!40101 SET @OLD_SQL_MODE")
    assert not any(statement.startswith("/*M!") for statement in statements)


def _current_schema_dump(*, omit_table: str | None = None, omit_column: str | None = None) -> bytes:
    tables = []
    for table in Base.metadata.sorted_tables:
        if table.name == omit_table:
            continue
        columns = ",\n".join(
            f"  `{column.name}` text DEFAULT NULL"
            for column in table.columns
            if f"{table.name}.{column.name}" != omit_column
        )
        tables.append(
            f"CREATE TABLE `{table.name}` (\n{columns}\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;\n"
        )
    return (
        "".join(tables)
        + "CREATE TABLE `alembic_version` (\n  `version_num` varchar(32) NOT NULL\n) ENGINE=InnoDB;\n"
        + f"INSERT INTO `alembic_version` VALUES ('{head_revision()}');\n"
        + "-- Dump completed on 2026-12-12  2:30:01\n"
    ).encode()


@pytest.mark.parametrize("omission", [None, "book_covers", "book_authors.position", "user_book_states.is_favorite"])
def test_sql_backups_require_every_current_table_and_column(tmp_path, omission):
    omit_table = omission if omission in Base.metadata.tables else None
    omit_column = omission if "." in (omission or "") else None
    path = _dump_file(tmp_path, _current_schema_dump(
        omit_table=omit_table,
        omit_column=omit_column,
    ))
    if omission is None:
        assert _inspect(path, strict_schema=True) == head_revision()
    else:
        with pytest.raises(backups.InvalidBackup, match="esquema completo"):
            _inspect(path, strict_schema=True)


@pytest.mark.parametrize("missing", [None, "shelves", "shelf_books", "shelf_shares", "user_follows"])
def test_current_dumps_require_shelf_sharing_and_following_tables(tmp_path, missing):
    extra = "".join(
        f"CREATE TABLE `{table}` (\n  `id` int NOT NULL\n) ENGINE=InnoDB;\n"
        for table in ("shelves", "shelf_books", "shelf_shares", "user_follows") if table != missing
    )
    path = _dump_file(tmp_path, _dump_text(revision="0015_shelf_sharing", extra=extra))
    if missing:
        with pytest.raises(backups.InvalidBackup, match=missing):
            _inspect(path)
    else:
        assert _inspect(path) == "0015_shelf_sharing"


def test_dumps_before_sharing_remain_compatible(tmp_path):
    path = _dump_file(tmp_path, _dump_text(revision="0014_home_sections"))
    assert _inspect(path) == "0014_home_sections"


@pytest.mark.parametrize("missing", [None, "accepted_at", "follower_id", "status", "read_at", "user_book_states"])
def test_approval_dumps_require_consent_and_reading_activity(tmp_path, missing):
    definitions = {
        "shelves": ["id"],
        "shelf_books": ["id"],
        "shelf_shares": ["id"],
        "user_follows": ["follower_id", "followed_id", "created_at", "accepted_at"],
        "user_book_states": ["user_id", "book_id", "status", "read_at", "updated_at"],
    }
    extra = ""
    for table, names in definitions.items():
        if table == missing:
            continue
        columns = ",\n".join(f"  `{name}` varchar(100) DEFAULT NULL" for name in names if name != missing)
        extra += f"CREATE TABLE `{table}` (\n{columns}\n) ENGINE=InnoDB;\n"
    path = _dump_file(tmp_path, _dump_text(revision="0016_follow_approval", extra=extra))
    if missing:
        with pytest.raises(backups.InvalidBackup, match=missing):
            _inspect(path)
    else:
        assert _inspect(path) == "0016_follow_approval"


@pytest.mark.parametrize("missing", [None, "source_url", "source_key", "source_username", "source_password", "source_error"])
def test_nas_dumps_require_the_saved_connection_columns(tmp_path, missing):
    definitions = {
        "shelves": ["id"], "shelf_books": ["id"], "shelf_shares": ["id"],
        "user_follows": ["follower_id", "followed_id", "created_at", "accepted_at"],
        "user_book_states": ["user_id", "book_id", "status", "read_at", "updated_at"],
    }
    extra = ""
    for table, names in definitions.items():
        columns = ",\n".join(f"  `{name}` varchar(100) DEFAULT NULL" for name in names)
        extra += f"CREATE TABLE `{table}` (\n{columns}\n) ENGINE=InnoDB;\n"
    source_columns = tuple(
        name for name in ("source_url", "source_key", "source_username", "source_password", "source_error")
        if name != missing
    )
    path = _dump_file(tmp_path, _dump_text(revision="0017_nas_libraries", extra=extra, library_columns=source_columns))
    if missing:
        with pytest.raises(backups.InvalidBackup, match=missing):
            _inspect(path)
    else:
        assert _inspect(path) == "0017_nas_libraries"


@pytest.mark.parametrize(("revision", "missing"), [
    (revision, missing)
    for revision, privacy_columns in (
        ("0018_library_sources", ()),
        ("0019_follow_privacy", ("share_reading", "share_read")),
    )
    for missing in (None, "library_sources", "library_id", "password_encrypted", "source_id", "poster_source_id", *privacy_columns)
])
def test_multi_source_dumps_require_origins_and_file_ownership(tmp_path, missing, revision):
    definitions = {
        "shelves": ["id"], "shelf_books": ["id"], "shelf_shares": ["id"],
        "user_follows": ["follower_id", "followed_id", "created_at", "accepted_at"],
        "user_book_states": ["user_id", "book_id", "status", "read_at", "updated_at"],
        "collections": ["id", "poster_source_id"],
        "library_sources": [
            "id", "library_id", "url", "url_hash", "username", "password_encrypted",
            "available", "error", "book_count", "collection_count", "last_scanned_at",
        ],
    }
    if revision == "0019_follow_privacy":
        definitions["user_follows"].extend(["share_reading", "share_read"])
    extra = ""
    for table, names in definitions.items():
        if table != missing:
            columns = ",\n".join(f"  `{name}` varchar(100) DEFAULT NULL" for name in names if name != missing)
            extra += f"CREATE TABLE `{table}` (\n{columns}\n) ENGINE=InnoDB;\n"
    path = _dump_file(tmp_path, _dump_text(
        revision=revision, extra=extra,
        library_columns=("poster_source_id",), book_columns=() if missing == "source_id" else ("source_id",),
    ))
    if missing:
        with pytest.raises(backups.InvalidBackup, match=missing):
            _inspect(path)
    else:
        assert _inspect(path) == revision


_TYPOGRAPHY_COLUMNS = ("reader_margins", "reader_line_height", "reader_font_family", "reader_letter_spacing")


@pytest.mark.parametrize(("revision", "missing"), [
    (revision, missing)
    for revision, typography_columns in (("0020_user_avatars", ()), ("0021_reader_typography", _TYPOGRAPHY_COLUMNS))
    for missing in (None, "user_avatars", "avatar_version", *typography_columns)
])
def test_profile_photo_and_reader_dumps_require_their_fields(tmp_path, missing, revision):
    definitions = {
        "shelves": ["id"], "shelf_books": ["id"], "shelf_shares": ["id"],
        "user_follows": ["follower_id", "followed_id", "created_at", "accepted_at", "share_reading", "share_read"],
        "user_book_states": ["user_id", "book_id", "status", "read_at", "updated_at"],
        "collections": ["id", "poster_source_id"],
        "library_sources": [
            "id", "library_id", "url", "url_hash", "username", "password_encrypted",
            "available", "error", "book_count", "collection_count", "last_scanned_at",
        ],
        "user_avatars": ["user_id", "data", "updated_at"],
    }
    extra = ""
    for table, names in definitions.items():
        if table != missing:
            columns = ",\n".join(f"  `{name}` varchar(100) DEFAULT NULL" for name in names)
            extra += f"CREATE TABLE `{table}` (\n{columns}\n) ENGINE=InnoDB;\n"
    user_columns = ("avatar_version",)
    if revision == "0021_reader_typography":
        user_columns += _TYPOGRAPHY_COLUMNS
    path = _dump_file(tmp_path, _dump_text(
        revision=revision, extra=extra, library_columns=("poster_source_id",),
        book_columns=("source_id",), user_columns=tuple(name for name in user_columns if name != missing),
    ))
    if missing:
        with pytest.raises(backups.InvalidBackup, match=missing):
            _inspect(path)
    else:
        assert _inspect(path) == revision


@pytest.mark.parametrize("missing", [
    None, "version_language", "user_collection_states", "reading_mode", "preferred_language",
])
def test_collection_language_dumps_require_edition_fields(tmp_path, missing):
    definitions = {
        "shelves": ["id"],
        "shelf_books": ["id"],
        "shelf_shares": ["id"],
        "user_follows": ["follower_id", "followed_id", "created_at", "accepted_at", "share_reading", "share_read"],
        "user_book_states": ["user_id", "book_id", "status", "read_at", "updated_at"],
        "collections": ["id", "poster_source_id"],
        "library_sources": [
            "id", "library_id", "url", "url_hash", "username", "password_encrypted",
            "available", "error", "book_count", "collection_count", "last_scanned_at",
        ],
        "user_avatars": ["user_id", "data", "updated_at"],
        "user_collection_states": ["user_id", "collection_id", "reading_mode", "preferred_language"],
    }
    extra = ""
    for table, names in definitions.items():
        if table == missing:
            continue
        columns = ",\n".join(
            f"  `{name}` varchar(100) DEFAULT NULL" for name in names if name != missing
        )
        extra += f"CREATE TABLE `{table}` (\n{columns}\n) ENGINE=InnoDB;\n"
    path = _dump_file(tmp_path, _dump_text(
        revision="0022_collection_languages",
        extra=extra,
        library_columns=("poster_source_id",),
        book_columns=tuple(
            name for name in ("source_id", "version_language") if name != missing
        ),
        user_columns=(
            "avatar_version", "reader_margins", "reader_line_height",
            "reader_font_family", "reader_letter_spacing",
        ),
    ))
    if missing:
        with pytest.raises(backups.InvalidBackup, match=missing):
            _inspect(path)
    else:
        assert _inspect(path) == "0022_collection_languages"


_PERSONALIZED_READER_COLUMNS = (
    "reader_tap_to_turn", "reader_brightness",
    "reader_bold", "reader_word_spacing", "reader_paragraph_spacing",
    "reader_columns", "reader_justify", "reader_customization",
)
_KOBO_DUMP_READER_COLUMNS = {
    "0023_kobo_sync": (),
    "0024_reader_tap_to_turn": ("reader_tap_to_turn",),
    "0025_shelf_collections": ("reader_tap_to_turn",),
    "0026_home_reader_personalization": _PERSONALIZED_READER_COLUMNS,
    "0027_book_reader_fonts": _PERSONALIZED_READER_COLUMNS,
    "0028_nas_scan_cache": _PERSONALIZED_READER_COLUMNS,
    "0029_federated_shelves": _PERSONALIZED_READER_COLUMNS,
}


@pytest.mark.parametrize(("revision", "missing"), [
    (revision, missing)
    for revision, reader_columns in _KOBO_DUMP_READER_COLUMNS.items()
    for missing in (
        None, "kobo_devices", "token_hash", "kobo_device_books", "revision",
        "kobo_reading_states", "progress_percent", "data", "shelf_collections",
        "shelf_external_items", "source_hash",
        "hidden_from_reading", "reader_font_family", "dir_mtimes", *reader_columns,
    )
])
def test_kobo_dumps_require_devices_catalog_delta_and_reading_state(tmp_path, missing, revision):
    definitions = {
        "shelves": ["id"],
        "shelf_books": ["id"],
        "shelf_shares": ["id"],
        "user_follows": [
            "follower_id", "followed_id", "created_at", "accepted_at",
            "share_reading", "share_read",
        ],
        "user_book_states": [
            "user_id", "book_id", "status", "read_at", "updated_at",
            "hidden_from_reading", "reader_font_family",
        ],
        "collections": ["id", "poster_source_id"],
        "library_sources": [
            "id", "library_id", "url", "url_hash", "username", "password_encrypted",
            "available", "error", "book_count", "collection_count", "last_scanned_at",
            "dir_mtimes",
        ],
        "user_avatars": ["user_id", "data", "updated_at"],
        "user_collection_states": [
            "user_id", "collection_id", "reading_mode", "preferred_language",
        ],
        "kobo_devices": [
            "id", "user_id", "name", "token_hash", "created_at", "last_sync_at",
        ],
        "kobo_device_books": [
            "device_id", "book_id", "revision", "state_revision", "updated_at",
        ],
        "kobo_reading_states": [
            "user_id", "book_id", "progress_percent", "data", "updated_at",
        ],
        "shelf_collections": ["shelf_id", "collection_id", "added_at"],
        "shelf_external_items": [
            "id", "shelf_id", "item_type", "source_hash", "server_url",
            "server_alias", "external_id", "title", "subtitle", "authors",
            "library_kind", "added_at",
        ],
    }
    extra = ""
    for table, names in definitions.items():
        if table == missing:
            continue
        columns = ",\n".join(
            f"  `{name}` varchar(100) DEFAULT NULL" for name in names if name != missing
        )
        extra += f"CREATE TABLE `{table}` (\n{columns}\n) ENGINE=InnoDB;\n"
    path = _dump_file(tmp_path, _dump_text(
        revision=revision,
        extra=extra,
        library_columns=("poster_source_id",),
        book_columns=("source_id", "version_language"),
        user_columns=("avatar_version", *_TYPOGRAPHY_COLUMNS, *(
            name for name in _KOBO_DUMP_READER_COLUMNS[revision] if name != missing
        )),
    ))
    required = True
    if missing == "shelf_collections":
        required = revision in {
            "0025_shelf_collections",
            "0026_home_reader_personalization",
            "0027_book_reader_fonts",
            "0028_nas_scan_cache",
            "0029_federated_shelves",
        }
    elif missing in {"shelf_external_items", "source_hash"}:
        required = revision == "0029_federated_shelves"
    elif missing == "hidden_from_reading":
        required = revision in {
            "0026_home_reader_personalization",
            "0027_book_reader_fonts",
            "0028_nas_scan_cache",
            "0029_federated_shelves",
        }
    elif missing == "reader_font_family":
        required = revision in {
            "0027_book_reader_fonts",
            "0028_nas_scan_cache",
            "0029_federated_shelves",
        }
    elif missing == "dir_mtimes":
        required = revision in {
            "0028_nas_scan_cache",
            "0029_federated_shelves",
        }
    if missing and required:
        with pytest.raises(backups.InvalidBackup, match=missing):
            _inspect(path)
    else:
        assert _inspect(path) == revision


def test_manual_backup_contains_only_mysql_even_when_local_books_exist(monkeypatch, data_dir):
    extra = "".join(
        f"CREATE TABLE `{table}` (\n  `id` int NOT NULL\n) ENGINE=InnoDB;\n"
        for table in ("shelves", "shelf_books", "shelf_shares", "user_follows")
    )
    content = _dump_text(revision="0015_shelf_sharing", extra=extra)
    monkeypatch.setattr(backups.shutil, "which", lambda command: "/test/mysqldump")
    monkeypatch.setattr(backups.subprocess, "Popen", lambda *args, **kwargs: SimpleNamespace(
        stdout=BytesIO(content), wait=lambda timeout: 0,
    ))
    book = data_dir / "Libros" / "ejemplo.epub"
    book.parent.mkdir(parents=True)
    book.write_bytes(b"book payload must not be archived")

    saved = backups._dump("manual", backups.MANUAL_KEEP)
    path = get_settings().backup_dir / "manual" / saved["name"]

    assert path.name.endswith(".sql.gz")
    assert gzip.decompress(path.read_bytes()) == content
    assert b"book payload must not be archived" not in path.read_bytes()


@pytest.mark.parametrize("complete", [True, False])
def test_manual_dumps_are_verified_before_publication(monkeypatch, complete):
    extra = "".join(
        f"CREATE TABLE `{table}` (\n  `id` int NOT NULL\n) ENGINE=InnoDB;\n"
        for table in ("shelves", "shelf_books", "shelf_shares", "user_follows")
    ) if complete else ""
    content = _dump_text(revision="0015_shelf_sharing", extra=extra)
    monkeypatch.setattr(backups.shutil, "which", lambda command: "/test/mysqldump")
    monkeypatch.setattr(backups.subprocess, "Popen", lambda *args, **kwargs: SimpleNamespace(
        stdout=BytesIO(content), wait=lambda timeout: 0,
    ))
    directory = get_settings().backup_dir / "manual"
    if complete:
        saved = backups._dump("manual", backups.MANUAL_KEEP)
        assert _inspect(directory / saved["name"]) == "0015_shelf_sharing"
    else:
        with pytest.raises(backups.InvalidBackup, match="incompleta"):
            backups._dump("manual", backups.MANUAL_KEEP)
        assert list(directory.glob("*.sql.gz")) == []
    assert list(directory.glob("*.tmp")) == []


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (_dump_text(end=False), "incompleta"),
        (_dump_text(revision="9999_from_the_future"), "más reciente"),
        (_dump_text(extra="\\! touch /tmp/pwned;\n"), "no permitida"),
        (_dump_text(extra="\\! touch /tmp/pwned\nUNLOCK TABLES;\n"), "no permitida"),
        (_dump_text(extra="GRANT ALL ON *.* TO 'x'@'%';\n"), "no permitida"),
        (_dump_text(extra="/*!40101 SET GLOBAL max_connections=1 */;\n"), "no permitida"),
        (_dump_text(extra="/*!40101 SET @x=1, GLOBAL max_connections=1 */;\n"), "no permitida"),
        (_dump_text(extra="SET autocommit=0;\n"), "no permitida"),
        (_dump_text(extra="INSERT INTO `users` VALUES (3)\n"), "mitad"),
        (_dump_text().replace(b"alembic_version", b"other_table"), "no es una copia"),
        (b"-- just a comment\n-- Dump completed\n", "no es una copia"),
    ],
)
def test_unsafe_or_incomplete_dumps_are_rejected(tmp_path, content, message):
    with pytest.raises(backups.InvalidBackup, match=message):
        _inspect(_dump_file(tmp_path, content))


def test_corrupt_gzip_is_rejected(tmp_path):
    path = tmp_path / "dump.sql.gz"
    path.write_bytes(b"this is not gzip")
    with pytest.raises(backups.InvalidBackup, match="dañado"):
        _inspect(path)
    path.write_bytes(gzip.compress(_dump_text())[:-20])
    with pytest.raises(backups.InvalidBackup):
        _inspect(path)


def test_restore_endpoint_checks_the_confirmation_and_needs_mysql(admin):
    _write_dump("daily", "naiteca_daily_20260101_020000.sql.gz", 1_767_225_600)
    url = "/admin/backups/daily/naiteca_daily_20260101_020000.sql.gz/restore"
    assert admin.post("/admin/backups/daily/missing.sql.gz/restore", json={"confirm": "missing.sql.gz"}).status_code == 404
    assert admin.post(url, json={}).status_code == 422
    wrong = admin.post(url, json={"confirm": "otra.sql.gz"})
    assert wrong.status_code == 400 and "nombre exacto" in wrong.json()["detail"]
    sqlite = admin.post(url, json={"confirm": "naiteca_daily_20260101_020000.sql.gz"})
    assert sqlite.status_code == 503 and "MySQL" in sqlite.json()["detail"]


def test_restore_endpoint_requires_an_administrator(reader):
    response = reader.post("/admin/backups/daily/x.sql.gz/restore", json={"confirm": "x.sql.gz"})
    assert response.status_code == 403


def test_restore_endpoint_reports_errors_with_their_status(admin, monkeypatch):
    _write_dump("daily", "naiteca_daily_20260101_020000.sql.gz", 1_767_225_600)

    def busy(tier, path):
        raise backups.BackupBusy("Ya hay una restauración en curso.")

    monkeypatch.setattr(backups, "restore_backup", busy)
    response = admin.post(
        "/admin/backups/daily/naiteca_daily_20260101_020000.sql.gz/restore",
        json={"confirm": "naiteca_daily_20260101_020000.sql.gz"},
    )
    assert response.status_code == 409 and "en curso" in response.json()["detail"]


class _Restore:
    """Replaces the MySQL-only steps of a restore with recorders."""

    def __init__(self, monkeypatch, tmp_path, *, failing=(), safety: bytes | None = None):
        self.calls: list[tuple] = []
        self.failing = failing
        self.safety = _dump_text() if safety is None else safety
        self.path = _dump_file(tmp_path, _dump_text())
        monkeypatch.setattr(backups, "_require_mysql", lambda action: None)
        monkeypatch.setattr(backups, "_dump", self.dump)
        monkeypatch.setattr(backups, "_replay", self.replay)
        monkeypatch.setattr(backups, "run_migrations", lambda: self.calls.append(("migrate",)))
        monkeypatch.setattr(backups, "_highest_token_version", lambda: 7)
        monkeypatch.setattr(backups, "_revoke_sessions", lambda floor: self.calls.append(("revoke", floor)))
        monkeypatch.setattr(scanner_module.scan_manager, "start", lambda library_id=None, deep=False: True)

    def dump(self, label, keep):
        path = get_settings().backup_dir / "manual" / f"naiteca_{label}_20260101_000000.sql.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(self.safety))
        self.calls.append(("dump", label, keep))
        return backups._describe("manual", path)

    def replay(self, source):
        name = Path(source.name).name
        self.calls.append(("replay", name))
        if name in self.failing:
            raise backups.BackupError("MySQL rechazó la restauración: boom")


def test_sql_restore_never_changes_local_library_files(monkeypatch, tmp_path, data_dir):
    steps = _Restore(monkeypatch, tmp_path)
    book = data_dir / "Libros" / "archivo-original.epub"
    book.parent.mkdir(parents=True)
    book.write_bytes(b"this file is outside the SQL backup")
    cached = [get_settings().cache_dir / name / "preserved" for name in (
        "covers", "previews", "kobo-comics", "nas",
    )]
    for path in cached:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stale")

    backups.restore_backup("daily", steps.path)

    assert book.read_bytes() == b"this file is outside the SQL backup"
    assert all(path.exists() for path in cached)


def test_restore_takes_a_safety_copy_then_replays_migrates_and_revokes_sessions(monkeypatch, tmp_path):
    steps = _Restore(monkeypatch, tmp_path)
    stale_upload = covers.cover_path("custom", 1, "full")
    stale_upload.parent.mkdir(parents=True, exist_ok=True)
    stale_upload.write_bytes(b"cover uploaded after the backup")
    result = backups.restore_backup("daily", steps.path)
    assert steps.calls == [
        ("dump", "prerestore", backups.SAFETY_KEEP),
        ("replay", "dump.sql.gz"),
        ("migrate",),
        ("revoke", 7),
    ]
    assert result["safety_backup"]["name"] == "naiteca_prerestore_20260101_000000.sql.gz"
    assert (result["restored"]["name"], result["source_revision"]) == ("dump.sql.gz", "0008_drop_last_viewed")
    assert not stale_upload.exists()


def test_restore_replays_the_checked_file_even_if_it_is_pruned_meanwhile(monkeypatch, tmp_path):
    steps = _Restore(monkeypatch, tmp_path)
    replayed: list[str] = []

    def dump_and_prune(label, keep):
        steps.path.unlink()
        return steps.dump(label, keep)

    monkeypatch.setattr(backups, "_dump", dump_and_prune)
    monkeypatch.setattr(backups, "_replay", lambda source: replayed.extend(backups._statements(source)))
    result = backups.restore_backup("daily", steps.path)
    assert not steps.path.exists() and result["restored"]["name"] == "dump.sql.gz"
    assert any(statement.startswith("INSERT INTO `books`") for statement in replayed)


def test_a_restore_that_could_not_start_is_not_rolled_back(monkeypatch, tmp_path):
    steps = _Restore(monkeypatch, tmp_path)

    def locked(source):
        steps.calls.append(("replay", Path(source.name).name))
        raise backups.RestoreNotApplied("La base de datos no ha cambiado (Lock wait timeout exceeded).")

    monkeypatch.setattr(backups, "_replay", locked)
    with pytest.raises(backups.RestoreNotApplied):
        backups.restore_backup("daily", steps.path)
    assert steps.calls == [("dump", "prerestore", backups.SAFETY_KEEP), ("replay", "dump.sql.gz")]
    assert not backups._marker().exists()


class _FakeCursor:
    def __init__(self, failing: str):
        self.failing = failing
        self.executed: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, sql: str) -> None:
        self.executed.append(sql)
        if sql.startswith(self.failing):
            raise pymysql.err.OperationalError(1205, "Lock wait timeout exceeded")

    def fetchall(self):
        return [("books",), ("users",)]


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor):
        self._cursor = cursor

    def cursor(self) -> _FakeCursor:
        return self._cursor

    def close(self) -> None:
        pass


@pytest.mark.parametrize("failing", ["DROP TABLE", "INSERT INTO `books`"])
def test_replay_tells_whether_the_database_was_modified(monkeypatch, tmp_path, failing):
    cursor = _FakeCursor(failing)
    monkeypatch.setattr(backups, "_connect", lambda: _FakeConnection(cursor))
    with _dump_file(tmp_path, _dump_text()).open("rb") as source, pytest.raises(backups.BackupError) as raised:
        backups._replay(source)
    assert cursor.executed[1] == "DROP TABLE IF EXISTS `books`, `users`"
    assert isinstance(raised.value, backups.RestoreNotApplied) is (failing == "DROP TABLE")


def test_a_failed_restore_goes_back_to_the_safety_copy(monkeypatch, tmp_path):
    steps = _Restore(monkeypatch, tmp_path, failing=("dump.sql.gz",))
    with pytest.raises(backups.RestoreFailed, match="sigue como estaba"):
        backups.restore_backup("daily", steps.path)
    assert steps.calls == [
        ("dump", "prerestore", backups.SAFETY_KEEP),
        ("replay", "dump.sql.gz"),
        ("replay", "naiteca_prerestore_20260101_000000.sql.gz"),
    ]
    assert not backups._marker().exists()


def test_a_failed_rollback_points_to_the_safety_copy(monkeypatch, tmp_path):
    steps = _Restore(monkeypatch, tmp_path, failing=("dump.sql.gz", "naiteca_prerestore_20260101_000000.sql.gz"))
    with pytest.raises(backups.RestoreFailed, match="naiteca_prerestore_20260101_000000"):
        backups.restore_backup("daily", steps.path)
    # kept so that the next start of the API retries the rollback
    assert backups._marker().read_text(encoding="utf-8") == "naiteca_prerestore_20260101_000000.sql.gz"


def test_a_restore_stays_marked_until_it_finishes(monkeypatch, tmp_path):
    steps = _Restore(monkeypatch, tmp_path)
    marked = []

    def replay(source):
        marked.append(backups._marker().read_text(encoding="utf-8"))
        steps.replay(source)

    monkeypatch.setattr(backups, "_replay", replay)
    backups.restore_backup("daily", steps.path)
    assert marked == ["naiteca_prerestore_20260101_000000.sql.gz"]
    assert not backups._marker().exists()


def test_an_invalid_safety_copy_stops_the_restore_before_any_change(monkeypatch, tmp_path):
    steps = _Restore(monkeypatch, tmp_path, safety=_dump_text(end=False))
    with pytest.raises(backups.RestoreNotApplied, match="no ha cambiado"):
        backups.restore_backup("daily", steps.path)
    assert steps.calls == [("dump", "prerestore", backups.SAFETY_KEEP)]
    assert not backups._marker().exists()


def test_startup_goes_back_to_the_safety_copy_of_an_interrupted_restore(monkeypatch, tmp_path):
    steps = _Restore(monkeypatch, tmp_path)
    safety = steps.dump("prerestore", backups.SAFETY_KEEP)["name"]
    backups._mark_restore(safety)
    backups.recover_interrupted_restore()
    backups.recover_interrupted_restore()
    assert steps.calls[1:] == [("replay", safety)]
    assert not backups._marker().exists()


def test_startup_stops_if_an_interrupted_restore_cannot_be_undone(monkeypatch, tmp_path):
    _Restore(monkeypatch, tmp_path)
    backups._mark_restore("naiteca_prerestore_20990101_000000.sql.gz")
    with pytest.raises(backups.RestoreFailed, match="quedó a medias"):
        backups.recover_interrupted_restore()
    assert backups._marker().exists()


def test_restore_does_nothing_for_an_invalid_dump_or_a_busy_server(monkeypatch, tmp_path):
    steps = _Restore(monkeypatch, tmp_path)
    broken = tmp_path / "broken.sql.gz"
    broken.write_bytes(b"nope")
    with pytest.raises(backups.InvalidBackup):
        backups.restore_backup("daily", broken)

    monkeypatch.setattr(type(scanner_module.scan_manager), "running", property(lambda self: True))
    with pytest.raises(backups.BackupBusy, match="escaneo"):
        backups.restore_backup("daily", steps.path)
    assert steps.calls == []

    monkeypatch.undo()
    assert backups._lock.acquire(blocking=False)
    try:
        monkeypatch.setattr(backups, "_require_mysql", lambda action: None)
        with pytest.raises(backups.BackupBusy, match="en curso"):
            backups.restore_backup("daily", steps.path)
    finally:
        backups._lock.release()


def test_scans_cannot_start_while_paused():
    manager = scanner_module.scan_manager
    with manager.paused() as idle:
        assert idle and manager.start() is False
    assert manager._paused is False
