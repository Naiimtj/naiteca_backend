import os
import shutil

from sqlalchemy import func, select

from app.models import Author, Book, Collection, Library, User, UserBookState
from app.services import covers
from app.services.scanner import scan_manager
from tests import factories


def _books(db) -> dict[str, Book]:
    return {book.filename: book for book in db.scalars(select(Book))}


def test_scan_discovers_libraries_collections_and_books(scanned, db):
    libraries = {library.folder: library for library in db.scalars(select(Library))}
    assert libraries["Libros"].kind == "books"
    assert libraries["Comics"].kind == "comics"
    assert libraries["Libros"].book_count == 4
    assert libraries["Libros"].collection_count == 1
    assert libraries["Comics"].collection_count == 2

    collections = {collection.name: collection for collection in db.scalars(select(Collection))}
    potter = collections["Harry Potter"]
    assert potter.author_hint == "J. K. Rowling"
    assert potter.book_count == 2
    assert potter.poster_file == "Harry Potter  - J. K. Rowling/poster.jpg"
    assert covers.cover_path("collections", potter.id, "thumb").exists()
    assert collections["Astérix y Obélix"].poster_color is not None

    books = _books(db)
    hobbit = books["El Hobbit - J. R. R. Tolkien.epub"]
    assert hobbit.collection_id is None
    assert hobbit.cover_source == "sidecar"
    assert int(hobbit.cover_color[1:3], 16) > 150
    assert [author.name for author in hobbit.authors] == ["J. R. R. Tolkien"]
    assert hobbit.sort_title == "hobbit"

    stone = books["Harry Potter y la piedra filosofal - J. K. Rowling.epub"]
    assert stone.title == "Harry Potter y la piedra filosofal"
    assert stone.series_index == 1
    assert stone.cover_source == "embedded"
    assert {tag.name for tag in stone.tags} == {"Fantástico", "Juvenil"}

    spy = books["Spy Family - Tomo 01 (#001-005).cbz"]
    assert spy.title == "Spy Family - Tomo 01"
    assert spy.subtitle == "#001-005"
    assert spy.series_index == 1
    assert spy.page_count == 20

    asterix = books["Asterix - El Menhir de Oro (R. Goscinny, A. Uderzo; ed. Salvat; 2020).cbr"]
    assert [author.name for author in asterix.authors] == ["R. Goscinny", "A. Uderzo"]
    assert (asterix.publisher, asterix.published) == ("Salvat", "2020")

    pdf = books["Manual de estilo.pdf"]
    assert pdf.page_count == 18
    assert [author.name for author in pdf.authors] == ["Ana Pérez"]
    assert ".DS_Store" not in books


def test_scan_reconciles_library_folder_casing(scanned, db):
    library = db.scalar(select(Library).where(Library.folder == "Comics"))
    library.folder = "comics"
    db.commit()

    result = scan_manager.run()

    assert result.errors == []
    db.expire_all()
    assert db.get(Library, library.id).folder == "Comics"
    assert db.scalar(select(func.count()).select_from(Library)) == 2


def test_scan_keeps_english_files_as_separate_editions(scanned, db):
    comics = scanned / "Comics" / "Spy Family"
    books = scanned / "Libros" / "Harry Potter  - J. K. Rowling"
    factories.make_cbz(comics / "en" / "Spy Family - Volume 01.cbz", pages=2)
    factories.make_epub(
        books / "en" / "Harry Potter and the Philosopher's Stone.epub",
        "Harry Potter and the Philosopher's Stone", ["J. K. Rowling"], language="en",
    )

    assert scan_manager.run().errors == []
    db.expire_all()
    spanish_comic = db.scalar(select(Book).where(Book.filename == "Spy Family - Tomo 01 (#001-005).cbz"))
    english_comic = db.scalar(select(Book).where(Book.filename == "Spy Family - Volume 01.cbz"))
    spanish_book = db.scalar(select(Book).where(Book.filename == "Harry Potter y la piedra filosofal - J. K. Rowling.epub"))
    english_book = db.scalar(select(Book).where(Book.filename == "Harry Potter and the Philosopher's Stone.epub"))

    assert spanish_comic.collection_id == english_comic.collection_id
    assert spanish_book.collection_id == english_book.collection_id
    assert (spanish_comic.version_language, english_comic.version_language) == ("es", "en")
    assert (spanish_book.version_language, english_book.version_language) == ("es", "en")
    assert spanish_comic.id != english_comic.id
    assert spanish_book.id != english_book.id


def test_scan_groups_oneshot_editions_below_their_book_folder(scanned, db):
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
    db.expire_all()
    spanish = db.scalar(select(Book).where(Book.filename == "El Silmarillion - J. R. R. Tolkien.epub"))
    english = db.scalar(select(Book).where(Book.filename == "The Silmarillion - J. R. R. Tolkien.epub"))
    flat = db.scalar(select(Book).where(Book.filename == "Manual de estilo.pdf"))

    assert spanish.collection_id is not None
    assert spanish.collection_id == english.collection_id
    assert spanish.collection.folder == "_oneshots/El Silmarillion - J. R. R. Tolkien"
    assert (spanish.version_language, english.version_language) == ("es", "en")
    assert flat.collection_id is None


def test_comic_volumes_inherit_collection_authors(scanned, db):
    collection = db.scalar(select(Collection).where(Collection.name == "Spy Family"))
    collection.authors = ["Tatsuya Endo"]
    db.commit()
    factories.make_cbz(scanned / "Comics" / "Spy Family" / "003.cbz", pages=2)

    scan_manager.run()
    db.expire_all()
    volume = db.scalar(select(Book).where(Book.filename == "003.cbz"))

    assert [author.name for author in volume.authors] == ["Tatsuya Endo"]


def test_rescan_is_incremental(scanned, db):
    status = scan_manager.run()
    assert (status.added, status.updated, status.removed) == (0, 0, 0)
    assert status.processed == status.total == 7


def test_incremental_scan_repairs_missing_collection_poster_cache(scanned, db, admin):
    collection = db.scalar(select(Collection).where(Collection.name == "Astérix y Obélix"))
    for size in covers.COVER_SIZES:
        covers.cover_path("collections", collection.id, size).unlink()

    assert admin.get(f"/collections/{collection.id}/poster").status_code == 404

    status = scan_manager.run()

    assert (status.added, status.updated, status.removed) == (0, 0, 0)
    assert admin.get(f"/collections/{collection.id}/poster").status_code == 200
    assert all(covers.cover_path("collections", collection.id, size).is_file() for size in covers.COVER_SIZES)


def test_incremental_scan_discovers_undetected_collection_poster(scanned, db):
    collection = db.scalar(select(Collection).where(Collection.name == "Astérix y Obélix"))
    collection.poster_file = collection.poster_mtime = collection.poster_color = None
    collection.poster_source_id = None
    db.commit()
    for size in covers.COVER_SIZES:
        covers.cover_path("collections", collection.id, size).unlink()

    result = scan_manager.run()

    assert (result.added, result.updated, result.removed) == (0, 0, 0)
    db.expire_all()
    refreshed = db.get(Collection, collection.id)
    assert refreshed.poster_file == "Astérix y Obélix/poster.webp"
    assert all(covers.cover_path("collections", collection.id, size).is_file() for size in covers.COVER_SIZES)


def test_scan_restores_an_empty_custom_book_collection_poster_once(scanned, db, admin, monkeypatch):
    collection = db.scalar(select(Collection).where(Collection.name == "Harry Potter"))
    url = f"/collections/{collection.id}/poster"
    uploaded = admin.put(f"/admin{url}", content=factories.image_bytes(fmt="PNG"), headers={"Content-Type": "image/png"})
    assert uploaded.status_code == 204
    thumb = covers.cover_path("custom-collections", collection.id, "thumb")
    expected = thumb.read_bytes()
    thumb.write_bytes(b"")
    stores = []
    store = covers.store_cover

    def track_store(kind, entity_id, data):
        stores.append((kind, entity_id))
        return store(kind, entity_id, data)

    monkeypatch.setattr(covers, "store_cover", track_store)
    for _ in range(2):
        assert scan_manager.run(collection.library_id).errors == []
        assert thumb.read_bytes() == expected
        assert admin.get(url).content == expected
    assert stores == [("custom-collections", collection.id)]


def test_scan_keeps_partial_poster_and_repairs_other_collections(scanned, db):
    potter = db.scalar(select(Collection).where(Collection.name == "Harry Potter"))
    asterix = db.scalar(select(Collection).where(Collection.name == "Astérix y Obélix"))
    version = potter.poster_version
    full = covers.cover_path("collections", potter.id, "full")
    preserved = full.read_bytes()
    (scanned / potter.library.folder / potter.poster_file).unlink()
    for collection in (potter, asterix):
        covers.cover_path("collections", collection.id, "thumb").unlink()

    result = scan_manager.run()

    assert len(result.errors) == 1 and potter.folder in result.errors[0]
    db.refresh(potter)
    assert potter.poster_file is not None and potter.poster_version == version
    assert full.read_bytes() == preserved
    assert not covers.cover_path("collections", potter.id, "thumb").exists()
    assert covers.cover_path("collections", asterix.id, "thumb").is_file()


def test_deep_scan_rereads_unchanged_files(scanned, db):
    spy = _books(db)["Spy Family - Tomo 01 (#001-005).cbz"]
    # what an archive reader that failed on this file left behind
    spy.page_count = spy.cover_source = spy.cover_color = None
    db.commit()
    scan_manager.run()
    db.expire_all()
    assert db.get(Book, spy.id).page_count is None
    scan_manager.run(deep=True)
    db.expire_all()
    refreshed = db.get(Book, spy.id)
    assert (refreshed.page_count, refreshed.cover_source) == (20, "embedded")


def test_comic_numbers_keep_ranges_and_specials(scanned, db):
    saga = scanned / "Comics" / "Lector Omnisciente"
    factories.make_cbz(saga / "01-10 - Lector  Omnisciente.cbz", pages=2)
    factories.make_cbz(saga / "292 - Lector Omnisciente.cbz", pages=2)
    factories.make_cbz(saga / "Lector Omnisciente 024_1 (2021) (Digital).cbz", pages=2)
    scan_manager.run()
    numbers = {
        book.filename: (book.series_index, book.series_index_end)
        for book in db.scalars(select(Book).where(Book.relative_path.startswith("Lector Omnisciente/")))
    }
    assert numbers == {
        "01-10 - Lector  Omnisciente.cbz": (1, 10),
        "292 - Lector Omnisciente.cbz": (292, None),
        "Lector Omnisciente 024_1 (2021) (Digital).cbz": (24.1, None),
    }


def test_moved_file_keeps_its_identity(scanned, db):
    original = _books(db)["El Hobbit - J. R. R. Tolkien.epub"]
    source = scanned / "Libros" / "_oneshots" / "El Hobbit - J. R. R. Tolkien.epub"
    target = scanned / "Libros" / "Tolkien" / "El Hobbit - J. R. R. Tolkien.epub"
    target.parent.mkdir()
    shutil.move(source, target)
    status = scan_manager.run()
    assert status.added == 0
    db.expire_all()
    moved = db.get(Book, original.id)
    assert moved.relative_path == "Tolkien/El Hobbit - J. R. R. Tolkien.epub"
    assert moved.collection.name == "Tolkien"
    assert moved.missing is False


def test_replaced_chapter_keeps_identity_and_progress(scanned, db):
    original = _books(db)["Spy Family - Tomo 01 (#001-005).cbz"]
    user = User(username="reader", display_name="Reader", password_hash="test")
    db.add(user)
    db.flush()
    db.add(UserBookState(user_id=user.id, book_id=original.id, status="read"))
    db.commit()

    path = scanned / "Comics" / "Spy Family" / original.filename
    path.unlink()
    replacement = path.with_name("Spy Family - Capítulo 001.cbz")
    factories.make_cbz(replacement, pages=12)

    status = scan_manager.run()

    assert (status.added, status.removed) == (0, 0)
    db.expire_all()
    replaced = db.get(Book, original.id)
    assert replaced.relative_path == "Spy Family/Spy Family - Capítulo 001.cbz"
    assert replaced.missing is False
    assert db.get(UserBookState, (user.id, original.id)).status == "read"

    new_chapter = replacement.with_name("Spy Family - Capítulo 003.cbz")
    factories.make_cbz(new_chapter, pages=14)
    status = scan_manager.run()
    assert (status.added, status.removed) == (1, 0)
    added = db.scalar(select(Book).where(Book.filename == new_chapter.name))
    assert added.id != original.id
    assert added.series_index == 3
    assert db.get(UserBookState, (user.id, original.id)).status == "read"


def test_replaced_chapter_uses_embedded_number_and_old_filename(scanned, db):
    original = _books(db)["Spy Family - Tomo 01 (#001-005).cbz"]
    original.series_index = None
    db.commit()

    path = scanned / "Comics" / "Spy Family" / original.filename
    path.unlink()
    replacement = path.with_name("Spy Family - Reedición.cbz")
    factories.make_cbz(
        replacement,
        pages=12,
        comicinfo="<ComicInfo><Series>Spy Family</Series><Number>1</Number></ComicInfo>",
    )

    status = scan_manager.run()

    assert (status.added, status.removed) == (0, 0)
    db.expire_all()
    replaced = db.get(Book, original.id)
    assert replaced.relative_path == "Spy Family/Spy Family - Reedición.cbz"
    assert replaced.series_index == 1


def test_scan_repairs_a_replacement_already_imported_as_new(scanned, db):
    original = _books(db)["Spy Family - Tomo 01 (#001-005).cbz"]
    old_added_at = original.added_at
    users = [
        User(username="old-progress", display_name="Old Progress", password_hash="test"),
        User(username="current-progress", display_name="Current Progress", password_hash="test"),
    ]
    db.add_all(users)
    db.flush()
    db.add_all([
        UserBookState(
            user_id=users[0].id, book_id=original.id, status="read",
            is_favorite=True, reading_page=8, reading_total=12, bookmarks=[1.0, 5.5],
        ),
        UserBookState(
            user_id=users[1].id, book_id=original.id, status="read",
            reading_page=11, reading_total=12,
        ),
    ])
    original.series_index = 9
    db.commit()

    path = scanned / "Comics" / "Spy Family" / original.filename
    path.unlink()
    replacement = path.with_name("Spy Family - Capítulo 001.cbz")
    factories.make_cbz(replacement, pages=12)
    assert scan_manager.run().added == 1
    db.expire_all()
    imported = db.scalar(select(Book).where(Book.filename == replacement.name))
    assert imported.id != original.id
    db.add(UserBookState(
        user_id=users[1].id, book_id=imported.id, status="reading",
        reading_page=3, reading_total=12,
    ))
    original.series_index = 1
    db.commit()

    status = scan_manager.run()

    assert (status.added, status.removed) == (0, 0)
    db.expire_all()
    imported = db.get(Book, imported.id)
    restored = db.get(UserBookState, (users[0].id, imported.id))
    assert imported.added_at == old_added_at
    assert restored.status == "read"
    assert restored.is_favorite is True
    assert (restored.reading_page, restored.reading_total) == (8, 12)
    assert restored.bookmarks == [1.0, 5.5]
    current = db.get(UserBookState, (users[1].id, imported.id))
    assert (current.status, current.reading_page) == ("reading", 3)

    replacement.unlink()
    renamed = replacement.with_name("Spy Family - Chapter 0001.cbz")
    factories.make_cbz(renamed, pages=10)
    status = scan_manager.run()
    assert (status.added, status.removed) == (0, 0)
    db.expire_all()
    renamed_book = db.get(Book, imported.id)
    assert renamed_book.relative_path == "Spy Family/Spy Family - Chapter 0001.cbz"
    assert db.get(UserBookState, (users[0].id, imported.id)).status == "read"


def test_removed_files_are_flagged_and_restored(scanned, db):
    path = scanned / "Comics" / "Spy Family" / "Spy Family - Tomo 02 (#006-011).cbz"
    backup = path.read_bytes()
    stat = path.stat()
    path.unlink()
    assert scan_manager.run().removed == 1
    db.expire_all()
    book = _books(db)["Spy Family - Tomo 02 (#006-011).cbz"]
    assert book.missing is True
    assert db.scalar(select(Collection).where(Collection.name == "Spy Family")).book_count == 1

    path.write_bytes(backup)
    os.utime(path, (stat.st_atime, stat.st_mtime))
    scan_manager.run()
    db.expire_all()
    assert db.get(Book, book.id).missing is False


def test_changed_sidecar_refreshes_the_cover(scanned, db):
    hobbit = _books(db)["El Hobbit - J. R. R. Tolkien.epub"]
    version = hobbit.cover_version
    sidecar = scanned / "Libros" / "_oneshots" / "El Hobbit - J. R. R. Tolkien.jpg"
    sidecar.write_bytes(factories.image_bytes((0, 200, 0)))
    os.utime(sidecar, (1, 1))
    # replacing a sidecar in place does not change its folder's mtime, so a
    # regular scan trusts the cache here; a deep scan re-reads every file.
    scan_manager.run(deep=True)
    db.expire_all()
    refreshed = db.get(Book, hobbit.id)
    assert refreshed.cover_version == version + 1
    assert int(refreshed.cover_color[3:5], 16) > 150


def test_vanished_library_folder_keeps_data_but_is_unavailable(scanned, db):
    shutil.rmtree(scanned / "Libros" / "Harry Potter  - J. K. Rowling")
    scan_manager.run()
    assert db.scalar(select(Author).where(Author.name == "J. K. Rowling")) is not None
    shutil.rmtree(scanned / "Comics")
    scan_manager.run()
    libraries = {library.folder: library for library in db.scalars(select(Library))}
    assert libraries["Comics"].available is False
    assert libraries["Libros"].collection_count == 0


def test_empty_or_flat_data_folder_is_reported(data_dir):
    assert any("está vacía" in error for error in scan_manager.run().errors)
    (data_dir / "suelto.epub").write_bytes(b"x")
    assert any("no contiene carpetas" in error for error in scan_manager.run().errors)


def test_symlinks_and_unreadable_folders_are_reported(scanned, tmp_path):
    outside = tmp_path / "fuera"
    outside.mkdir()
    (scanned / "Enlace").symlink_to(outside, target_is_directory=True)
    (scanned / "Libros" / "Enlazada").symlink_to(outside, target_is_directory=True)
    locked = scanned / "Libros" / "Privada"
    locked.mkdir()
    locked.chmod(0)
    try:
        errors = scan_manager.run().errors
    finally:
        locked.chmod(0o755)
    assert any("«Enlace» es un enlace simbólico" in error for error in errors)
    assert any("«Libros/Enlazada» es un enlace simbólico" in error for error in errors)
    if os.geteuid() != 0:
        assert any("Privada" in error for error in errors)
