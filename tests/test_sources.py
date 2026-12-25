import hashlib
import io
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from smbprotocol.exceptions import SMBOSError
from smbprotocol.header import NtStatus
from sqlalchemy import MetaData, Table, select, text
from sqlalchemy.orm import Session

from app import cli, db as database
from app.config import get_settings
from app.models import Book, Collection, Library, LibrarySource, UserBookState, UserCollectionState, utcnow
from app.services import covers, nas, previews
from app.services.paths import book_file
from app.services.scanner import scan_manager
from tests import factories


@pytest.mark.parametrize("value", [
    "smb://NAS/Libros/Novelas%20largas/",
    "smb://nas:445/Libros/Novelas largas",
    r"\\nas\Libros\Novelas largas",
])
def test_smb_urls_are_canonical_and_keep_the_shared_folder(value):
    location = nas.parse_url(value)
    assert location.url == "smb://nas/Libros/Novelas%20largas"
    assert location.remote_path("Saga/Tomo.epub") == r"\\nas\Libros\Novelas largas\Saga\Tomo.epub"


@pytest.mark.parametrize("value", [
    "https://nas/Libros", "file:///etc", "smb://nas", "smb://nas:22/Libros",
    "smb://user:secret@nas/Libros", "smb://nas/Libros?clave=secret",
    "smb://nas/Libros#folder", "smb://nas/Libros/../Privado",
    "smb://nas/Libros/%2e%2e/Privado", "smb://nas/Libros/%5cPrivado",
    "smb://nas/Libros/%00", "smb://nas/Libros/%FF", "smb://nas/Libros/%ZZ",
    "smb://nas/Libros//Saga", "smb://nas/Libros/C:archivo", "smb://nas/Libros\n/Privado",
])
def test_unsafe_or_unsupported_source_urls_are_rejected(value):
    with pytest.raises(ValueError):
        nas.parse_url(value)


@pytest.mark.parametrize("relative", ["../file", "/file", r"Saga\..\file", "Saga/./file", "C:file"])
def test_remote_files_cannot_escape_the_source(relative):
    with pytest.raises(ValueError):
        nas.parse_url("smb://nas/Libros").remote_path(relative)


def test_nas_passwords_are_encrypted_and_require_a_stable_server_key(monkeypatch):
    encrypted = nas.encrypt_password("not-a-real-nas-password")
    assert "not-a-real-nas-password" not in encrypted
    assert nas.decrypt_password(encrypted) == "not-a-real-nas-password"
    assert nas.decrypt_password(None) == ""
    with pytest.raises(nas.NASUnavailable):
        nas.decrypt_password("broken")
    monkeypatch.setattr(get_settings(), "jwt_secret_key", "")
    with pytest.raises(ValueError, match="JWT_SECRET_KEY"):
        nas.encrypt_password("not-a-real-nas-password")


@pytest.fixture
def fake_nas(tmp_path, monkeypatch):
    root = tmp_path / "remote"
    root.mkdir()

    def local(remote):
        prefix = "\\\\nas\\Libros"
        assert remote == prefix or remote.startswith(prefix + "\\")
        return root / remote.removeprefix(prefix).lstrip("\\").replace("\\", "/")

    def open_remote(remote, mode, **kwargs):
        assert mode == "rb"
        assert kwargs["share_access"] == "r"
        assert kwargs["require_signing"] is True
        assert "connection_cache" in kwargs
        return local(remote).open(mode)

    monkeypatch.setattr(nas.smbclient, "scandir", lambda remote, **kwargs: os.scandir(local(remote)))
    monkeypatch.setattr(nas.smbclient, "stat", lambda remote, **kwargs: local(remote).lstat())
    monkeypatch.setattr(nas.smbclient, "open_file", open_remote)
    return root


def test_smb_walk_and_temporary_reads_are_read_only_and_skip_links(fake_nas):
    (fake_nas / "Saga").mkdir()
    (fake_nas / "Saga" / "01.txt").write_bytes(b"book text")
    (fake_nas / "link").symlink_to(fake_nas / "Saga", target_is_directory=True)
    (fake_nas / ".hidden").mkdir()
    with nas.SMBClient("smb://nas/Libros", "reader", "secret") as source:
        entries = source.walk(lambda name: name.startswith("."), threading.Event())
        assert [(folder, names) for folder, _mtime, names in entries] == [("", []), ("Saga", ["01.txt"])]
        with source.temporary_file("Saga/01.txt") as downloaded:
            assert downloaded.read_bytes() == b"book text"
        assert not downloaded.exists()
    assert (fake_nas / "Saga" / "01.txt").read_bytes() == b"book text"


def test_partial_remote_transfers_never_become_cached_books(fake_nas, monkeypatch):
    (fake_nas / "book.txt").write_bytes(b"complete book")
    monkeypatch.setattr(nas.smbclient, "open_file", lambda *args, **kwargs: io.BytesIO(b"partial"))
    with nas.SMBClient("smb://nas/Libros", "reader", "secret") as source:
        with pytest.raises(nas.NASUnavailable, match="incompleta"):
            with source.temporary_file("book.txt"):
                pytest.fail("An incomplete transfer must not be published")
    assert list(nas.cache_root().iterdir()) == []


def test_remote_book_cache_works_offline_without_reusing_stale_files(fake_nas, monkeypatch):
    remote = fake_nas / "book.txt"
    remote.write_bytes(b"book text")
    details = remote.stat()
    with nas.SMBClient("smb://nas/Libros", "reader", "secret") as source:
        downloaded = source.cached_file(1, "book.txt", details.st_size, details.st_mtime)
        remote.unlink()
        assert source.cached_file(1, "book.txt", details.st_size, details.st_mtime) == downloaded
        assert downloaded.read_bytes() == b"book text"
        with pytest.raises(nas.NASUnavailable):
            source.cached_file(1, "book.txt", details.st_size + 1, details.st_mtime)


def test_remote_connection_failures_are_redacted(fake_nas, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("internal details and secret")

    monkeypatch.setattr(nas.smbclient, "scandir", fail)
    with nas.SMBClient("smb://nas/Libros", "reader", "secret") as source:
        with pytest.raises(nas.NASUnavailable) as error:
            source.entries()
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(("code", "reason", "path_specific"), [
    (NtStatus.STATUS_ACCESS_DENIED, "Acceso denegado", True),
    (NtStatus.STATUS_SHARING_VIOLATION, "bloqueado", True),
    (NtStatus.STATUS_OBJECT_PATH_NOT_FOUND, "No existe", True),
    (NtStatus.STATUS_LOGON_FAILURE, "credenciales", False),
])
def test_smb_error_identifies_the_path_and_distinguishes_login_failure(fake_nas, monkeypatch, code, reason, path_specific):
    (fake_nas / "Nano Machine").mkdir()
    scandir = nas.smbclient.scandir

    def deny_directory(remote, **options):
        if remote.endswith(r"\Nano Machine"):
            raise SMBOSError(code, "sensitive-internal-path")
        return scandir(remote, **options)

    monkeypatch.setattr(nas.smbclient, "scandir", deny_directory)
    with nas.SMBClient("smb://nas/Libros", "reader", "secret") as source:
        assert [entry.name for entry in source.entries()] == ["Nano Machine"]
        with pytest.raises(nas.NASUnavailable) as error:
            source.entries("Nano Machine")
    assert isinstance(error.value, nas.NASPathUnavailable) is path_specific
    assert reason in str(error.value)
    assert f"0x{code:08X}" in str(error.value)
    assert "Nano Machine" in str(error.value)
    assert "sensitive-internal-path" not in str(error.value)


def remote_library(db) -> Library:
    library = Library(name="NAS", slug="nas", folder=".nas-test")
    db.add(library)
    db.add(LibrarySource(
        library=library, url="smb://nas/Libros", url_hash=hashlib.sha256(b"smb://nas/Libros").hexdigest(),
        username="reader", password_encrypted=nas.encrypt_password("secret"),
    ))
    db.commit()
    return library


def test_targeted_poster_repair_finds_nas_source_without_reading_books(fake_nas, db, reader, monkeypatch):
    library = remote_library(db)
    library.folder = "Comics"
    folder = fake_nas / "Nano Machine"
    folder.mkdir()
    (folder / "poster.webp").write_bytes(factories.image_bytes(fmt="WEBP"))
    collection = Collection(
        library=library, name=folder.name, sort_name="nano machine", folder=folder.name,
        folder_hash=hashlib.sha1(folder.name.encode()).hexdigest(),
        poster_file="Nano Machine/poster.jpg", poster_version=1,
    )
    db.add(collection)
    db.commit()
    url = f"/collections/{collection.id}/poster"
    assert reader.get(f"/collections/{collection.id}").status_code == 200
    for size in covers.COVER_SIZES:
        assert reader.get(url, params={"size": size, "v": 1}).status_code == 404

    reads = []
    open_remote = nas.smbclient.open_file

    def open_poster(remote, **kwargs):
        assert remote == r"\\nas\Libros\Nano Machine\poster.webp"
        reads.append(remote)
        return open_remote(remote, **kwargs)

    monkeypatch.setattr(nas.smbclient, "open_file", open_poster)
    with monkeypatch.context() as check:
        check.setattr(nas.SMBClient, "entries", lambda *args: pytest.fail("--check must not contact the NAS"))
        check.setattr("sys.argv", ["naiteca", "repair-posters", "--check", str(collection.id)])
        with pytest.raises(SystemExit) as missing:
            cli.main()
        assert missing.value.code == 1
    assert not reads
    monkeypatch.setattr("sys.argv", ["naiteca", "repair-posters", str(collection.id)])
    cli.main()
    db.expire_all()
    assert collection.poster_source_id == library.sources[0].id
    assert collection.poster_file == "Nano Machine/poster.webp"
    for size in covers.COVER_SIZES:
        response = reader.get(url, params={"size": size, "v": 1})
        assert response.status_code == 200 and response.headers["content-type"] == "image/webp"
    cli.main()
    assert len(reads) == 1


def test_targeted_poster_repair_preserves_unavailable_source(scanned, db, monkeypatch):
    collection = db.scalar(select(Collection).where(Collection.name == "Harry Potter"))
    original = (collection.poster_file, collection.poster_mtime, collection.poster_color, collection.poster_version)
    (scanned / collection.library.folder / collection.poster_file).unlink()
    thumb = covers.cover_path("collections", collection.id, "thumb")
    thumb.unlink()
    full = covers.cover_path("collections", collection.id, "full")
    preserved = full.read_bytes()
    monkeypatch.setattr("sys.argv", ["naiteca", "repair-posters", str(collection.id)])

    with pytest.raises(SystemExit) as unavailable:
        cli.main()

    assert unavailable.value.code == 1
    db.refresh(collection)
    assert (collection.poster_file, collection.poster_mtime, collection.poster_color, collection.poster_version) == original
    assert not thumb.exists() and full.read_bytes() == preserved


def test_books_scan_picks_up_poster_from_source_without_books(data_dir, fake_nas, db, reader, monkeypatch):
    factories.make_epub(data_dir / "Libros" / "Saga" / "en" / "01.epub", "Libro", ["Autora"])
    assert scan_manager.run().errors == []
    collection = db.scalar(select(Collection).where(Collection.name == "Saga"))
    source = LibrarySource(library=collection.library, url="smb://nas/Libros", url_hash="poster-source", username="reader")
    db.add(source)
    db.commit()
    folder = fake_nas / "Saga"
    folder.mkdir()
    (folder / "poster.jpg").write_bytes(factories.image_bytes())
    reads = []
    open_remote = nas.smbclient.open_file

    def read_poster(remote, **kwargs):
        reads.append(remote)
        return open_remote(remote, **kwargs)

    monkeypatch.setattr(nas.smbclient, "open_file", read_poster)
    for _ in range(2):
        result = scan_manager.run(collection.library_id)
        assert (result.errors, result.added, result.updated, result.removed) == ([], 0, 0, 0)
        db.refresh(collection)
        assert (collection.poster_file, collection.poster_source_id) == ("Saga/poster.jpg", source.id)
        for size in covers.COVER_SIZES:
            response = reader.get(f"/collections/{collection.id}/poster", params={"size": size})
            assert response.status_code == 200 and response.headers["content-type"] == "image/webp"
    assert reads == [r"\\nas\Libros\Saga\poster.jpg"]


def test_remote_scan_reuses_catalog_and_reader_without_copying_the_library(scanned, fake_nas, db, reader, admin, monkeypatch):
    remote_file = fake_nas / "Saga" / "01.epub"
    factories.make_epub(remote_file, "Libro remoto", ["Autora"])
    (remote_file.parent / "poster.jpg").write_bytes(factories.image_bytes((200, 30, 30)))
    (remote_file.parent / "01.jpg").write_bytes(factories.image_bytes((20, 100, 50)))
    library = remote_library(db)
    result = scan_manager.run(library.id)
    assert result.errors == []
    assert result.added == 1
    db.expire_all()
    book = db.scalar(select(Book).where(Book.library_id == library.id))
    assert book.title == "Libro remoto"
    assert book.cover_source == "sidecar"
    assert db.scalar(select(Collection).where(Collection.library_id == library.id)).poster_file == "Saga/poster.jpg"
    assert "Saga" in library.sources[0].dir_mtimes
    assert list(nas.cache_root().iterdir()) == []

    collection = db.scalar(select(Collection).where(Collection.library_id == library.id))
    collection.poster_source_id = None
    db.commit()
    for size in covers.COVER_SIZES:
        covers.cover_path("collections", collection.id, size).unlink()

    assert scan_manager.run(library.id).errors == []
    db.expire_all()
    collection = db.get(Collection, collection.id)
    assert collection.poster_source_id == library.sources[0].id
    assert all(covers.cover_path("collections", collection.id, size).is_file() for size in covers.COVER_SIZES)

    with monkeypatch.context() as incremental:
        source_stat = nas.SMBClient.stat

        def unchanged_stat(client, relative):
            if relative.endswith(".epub"):
                pytest.fail("Unchanged books need no remote stat")
            return source_stat(client, relative)

        incremental.setattr(nas.SMBClient, "stat", unchanged_stat)
        incremental.setattr(nas.smbclient, "open_file", lambda *args, **kwargs: pytest.fail("Unchanged books need no transfer"))
        result = scan_manager.run(library.id)
        assert (result.added, result.updated, result.removed, result.errors) == (0, 0, 0, [])

    detail = reader.get(f"/books/{book.id}").json()
    assert detail["library"]["read_only"] is True
    assert "source_password" not in str(detail)
    assert reader.get(f"/books/{book.id}/read").json()["kind"] == "text"
    assert reader.get(f"/books/{book.id}/download").content == remote_file.read_bytes()
    assert admin.delete(f"/books/{book.id}").status_code == 409
    assert remote_file.exists()
    assert db.get(Book, book.id) is not None


@contextmanager
def reader_workers(monkeypatch):
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(previews, "_prefetch_pool", pool)
        yield


def test_reader_prepares_next_nas_chapter_before_it_is_requested(fake_nas, db, reader, monkeypatch):
    for number in range(1, 6):
        factories.make_cbz(fake_nas / "Saga" / f"Saga - Tomo {number:02d}.cbz", pages=10)
    library = remote_library(db)
    assert scan_manager.run(library.id).errors == []
    first, other, missing, second, later = db.scalars(
        select(Book).where(Book.library_id == library.id).order_by(Book.relative_path)
    )
    other.version_language = "en"
    missing.missing = True
    db.commit()
    started = threading.Event()
    release = threading.Event()
    transfers = []
    open_file = nas.smbclient.open_file

    def track_transfer(remote, **kwargs):
        transfers.append(remote.split("\\")[-1])
        if transfers[-1] == second.filename:
            started.set()
            assert release.wait(timeout=3)
        return open_file(remote, **kwargs)

    monkeypatch.setattr(nas.smbclient, "open_file", track_transfer)
    with reader_workers(monkeypatch):
        try:
            manifest = reader.get(f"/books/{first.id}/read").json()
            assert manifest["page_dimensions"] == [[400, 620]] * 10
            assert started.wait(timeout=2)
            assert reader.get(f"/books/{first.id}/read").status_code == 200
            assert reader.get(f"/books/{first.id}/read/pages/1").status_code == 200
        finally:
            release.set()

    assert transfers == [first.filename, second.filename]
    assert not previews._directory(later).exists()
    assert len(list(previews._directory(first).glob("page-*.jpg"))) == 4
    assert len(list(previews._directory(second).glob("page-*.jpg"))) == 6
    (fake_nas / second.relative_path).unlink()
    with reader_workers(monkeypatch):
        assert reader.get(f"/books/{second.id}/read/pages/6").status_code == 200
    assert len(list(previews._directory(second).glob("page-*.jpg"))) == 9
    assert transfers == [first.filename, second.filename]


def test_nas_prefetch_retries_an_evicted_archive_only_if_pages_are_missing(fake_nas, db, reader, monkeypatch):
    for number in (1, 2):
        factories.make_cbz(fake_nas / "Saga" / f"{number:02d}.cbz", pages=7)
    library = remote_library(db)
    assert scan_manager.run(library.id).errors == []
    first, second = db.scalars(select(Book).where(Book.library_id == library.id).order_by(Book.relative_path))

    def open_first():
        with reader_workers(monkeypatch):
            assert reader.get(f"/books/{first.id}/read").status_code == 200

    open_first()
    archive = book_file(second)
    archive.unlink()
    remote = fake_nas / second.relative_path
    offline = remote.rename(remote.with_suffix(".offline"))
    open_first()
    assert not archive.exists()
    offline.rename(remote)
    open_first()
    assert archive.is_file()
    assert reader.get(f"/books/{second.id}/read/pages/7").status_code == 200
    archive.unlink()
    open_first()
    assert not archive.exists()


def test_nas_lookahead_follows_a_fast_scroll_without_blocking_requested_pages(fake_nas, db, reader, monkeypatch):
    factories.make_cbz(fake_nas / "Saga" / "01.cbz", pages=12)
    library = remote_library(db)
    assert scan_manager.run(library.id).errors == []
    book = db.scalar(select(Book).where(Book.library_id == library.id))
    url = f"/books/{book.id}/read/pages"
    started = threading.Event()
    release = threading.Event()
    render = previews.formats.render_pages

    def slow_second_page(path, fmt, indices, width):
        if indices == [1]:
            started.set()
            assert release.wait(timeout=3)
        return render(path, fmt, indices, width)

    monkeypatch.setattr(previews.formats, "render_pages", slow_second_page)
    with reader_workers(monkeypatch):
        try:
            assert reader.get(f"{url}/1").status_code == 200
            assert started.wait(timeout=2)
            assert reader.get(f"{url}/6").status_code == 200
        finally:
            release.set()

    cached = {file.name for file in previews._directory(book).glob("page-*.jpg")}
    assert cached == {f"page-{number:02d}.jpg" for number in (1, 2, 6, 7, 8, 9)}


def test_unlocking_remote_book_invalidates_only_its_source_cache(fake_nas, db, admin, monkeypatch):
    factories.make_epub(fake_nas / "Saga" / "01.epub", "Libro remoto", ["Autora"])
    library = remote_library(db)
    assert scan_manager.run(library.id).errors == []
    db.expire_all()
    book = db.scalar(select(Book).where(Book.library_id == library.id))
    source = library.sources[0]
    assert "Saga" in source.dir_mtimes
    assert library.dir_mtimes is None
    starts = []
    monkeypatch.setattr(scan_manager, "start", lambda *args, **kwargs: starts.append(args) or True)

    assert admin.delete(f"/admin/books/{book.id}/lock").status_code == 204

    db.expire_all()
    source = db.get(LibrarySource, source.id)
    assert "Saga" not in source.dir_mtimes
    assert db.get(Library, library.id).dir_mtimes is None
    assert starts == [(library.id,)]


def test_blocked_smb_subfolder_preserves_its_catalog_and_scans_healthy_siblings(fake_nas, db, admin, monkeypatch):
    original = fake_nas / "Nano Machine" / "en" / "114.cbz"
    factories.make_cbz(original, pages=2)
    library = remote_library(db)
    assert scan_manager.run(library.id).added == 1
    original_id = db.scalar(select(Book.id).where(Book.library_id == library.id))
    sibling = fake_nas / "Otra serie"
    sibling.mkdir()
    (sibling / "Copia.cbz").write_bytes(original.read_bytes())
    scandir = nas.smbclient.scandir
    open_file = nas.smbclient.open_file
    denied, transfers = [], []

    def deny_subfolder(remote, **options):
        if remote.endswith(r"\Nano Machine"):
            denied.append(remote)
            raise SMBOSError(NtStatus.STATUS_ACCESS_DENIED, "sensitive-internal-path")
        return scandir(remote, **options)

    def track_transfer(remote, **options):
        transfers.append(remote)
        return open_file(remote, **options)

    with monkeypatch.context() as blocked:
        blocked.setattr(nas.smbclient, "scandir", deny_subfolder)
        blocked.setattr(nas.smbclient, "open_file", track_transfer)
        result = scan_manager.run(library.id)
        assert (result.state, result.added, result.removed) == ("idle", 1, 0)
        assert len(result.errors) == 1 and "Nano Machine" in result.errors[0]
        db.expire_all()
        assert library.sources[0].available and "Acceso denegado" in library.sources[0].error
        assert not db.get(Book, original_id).missing
        assert db.get(Book, original_id).relative_path == "Nano Machine/en/114.cbz"
        assert library.book_count == 2
        for _ in range(3):
            status = admin.get("/admin/scan").json()
            assert status["state"] == "idle" and status["errors"] == result.errors
        assert len(denied) == 1 and transfers == [r"\\nas\Libros\Otra serie\Copia.cbz"]
        assert scan_manager.run(library.id).updated == 0
        assert len(denied) == 2 and len(transfers) == 1

    assert scan_manager.run(library.id).errors == []
    db.expire_all()
    assert library.sources[0].error is None and library.book_count == 2


def test_nas_outage_preserves_books_and_recovers_on_the_next_scan(fake_nas, db, monkeypatch):
    factories.make_epub(fake_nas / "book.epub", "Libro remoto", ["Autora"])
    library = remote_library(db)
    assert scan_manager.run(library.id).errors == []
    with monkeypatch.context() as disconnected:
        def offline(*args, **kwargs):
            raise OSError("offline")

        disconnected.setattr(nas.smbclient, "scandir", offline)
        result = scan_manager.run(library.id)
        assert result.removed == 0
        assert result.errors
        db.expire_all()
        assert library.available is False
        assert library.sources[0].error
        assert db.scalar(select(Book).where(Book.library_id == library.id)).missing is False
        assert library.book_count == 1
    assert scan_manager.run(library.id).errors == []
    db.expire_all()
    assert library.available is True
    assert library.sources[0].error is None


def test_nas_transfer_failure_does_not_mark_other_books_missing(fake_nas, db, monkeypatch):
    factories.make_epub(fake_nas / "old.epub", "Libro anterior", ["Autora"])
    library = remote_library(db)
    scan_manager.run(library.id)
    (fake_nas / "old.epub").unlink()
    factories.make_epub(fake_nas / "new.epub", "Libro nuevo", ["Autora"])
    monkeypatch.setattr(nas.smbclient, "open_file", lambda *args, **kwargs: io.BytesIO(b"partial"))
    result = scan_manager.run(library.id)
    assert result.errors
    assert result.removed == 0
    db.expire_all()
    assert db.scalar(select(Book).where(Book.title == "Libro anterior")).missing is False


def test_only_admins_can_manage_or_test_nas_connections(reader, client):
    payload = {"name": "NAS", "url": "smb://nas/Libros", "username": "reader", "password": "secret"}
    for api, status in ((reader, 403), (client, 401)):
        assert api.get("/admin/library-sources").status_code == status
        assert api.post("/admin/library-sources/check", json=payload).status_code == status
        assert api.post("/admin/library-sources", json=payload).status_code == status
        assert api.patch("/admin/library-sources/1", json=payload).status_code == status
        assert api.delete("/admin/library-sources/1").status_code == status


def test_admin_can_check_save_reconnect_and_remove_a_nas_source(fake_nas, admin, reader, db, monkeypatch):
    scans = []
    monkeypatch.setattr(scan_manager, "start", lambda *args, **kwargs: scans.append((args, kwargs)) or True)
    factories.make_epub(fake_nas / "Saga" / "01.epub", "Remoto", ["Autora"])
    payload = {"name": "Libros del NAS", "url": "smb://nas/Libros/", "username": "reader", "password": "secret"}
    checked = admin.post("/admin/library-sources/check", json=payload)
    assert checked.status_code == 200, checked.text
    assert checked.json() == {"url": "smb://nas/Libros", "folders": ["Saga"], "book_files": 0}
    created = admin.post("/admin/library-sources", json=payload)
    assert created.status_code == 201, created.text
    source = created.json()
    assert source["has_password"] is True
    assert "secret" not in created.text
    assert "password" not in source
    assert scans[0][0] == (source["library_id"],)
    persisted = db.get(LibrarySource, source["id"])
    assert persisted.password_encrypted != "secret"
    assert nas.decrypt_password(persisted.password_encrypted) == "secret"
    assert admin.post("/admin/library-sources", json=payload).status_code == 409
    assert scan_manager.run(source["library_id"]).errors == []
    assert "smb://" not in reader.get("/libraries").text

    updated = admin.patch(f"/admin/library-sources/{source['id']}", json={**payload, "name": "Mi NAS", "password": None})
    assert updated.status_code == 200, updated.text
    assert updated.json()["has_password"] is True
    listed = admin.get("/admin/library-sources")
    assert listed.headers["cache-control"] == "private, no-store"
    assert listed.json()[0]["name"] == "Mi NAS"
    assert "secret" not in listed.text
    assert admin.delete(f"/admin/library-sources/{source['id']}").status_code == 204
    assert (fake_nas / "Saga" / "01.epub").exists()
    assert not list(db.scalars(select(Book).where(Book.source_id == source["id"])))
    assert admin.get("/admin/library-sources").json() == []


def test_readding_deleted_nas_library_reuses_its_catalog_and_reader_state(
    fake_nas, admin, reader, db, monkeypatch,
):
    monkeypatch.setattr(scan_manager, "start", lambda *args, **kwargs: True)
    factories.make_epub(fake_nas / "Saga" / "01.epub", "Remoto", ["Autora"])
    payload = {"name": "NAS", "url": "smb://nas/Libros", "username": "reader"}
    created = admin.post("/admin/library-sources", json=payload)
    assert created.status_code == 201, created.text
    source = created.json()
    assert scan_manager.run(source["library_id"]).added == 1
    book = db.scalar(select(Book).where(Book.library_id == source["library_id"]))
    assert reader.put(f"/books/{book.id}/state", json={
        "status": "read", "is_favorite": True, "bookmarks": [0.5],
    }).status_code == 200

    assert admin.delete(f"/admin/libraries/{source['library_id']}").status_code == 204
    recreated = admin.post("/admin/library-sources", json=payload)

    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["library_id"] == source["library_id"]
    assert scan_manager.run(source["library_id"]).added == 0
    db.expire_all()
    restored = reader.get(f"/books/{book.id}").json()
    assert restored["state"]["status"] == "read"
    assert restored["state"]["is_favorite"] is True
    assert restored["state"]["bookmarks"] == [0.5]


def test_nas_source_validation_does_not_save_invalid_or_unreachable_folders(admin, fake_nas, db, monkeypatch):
    payload = {"name": "NAS", "url": "https://nas/Libros", "username": "reader", "password": "secret"}
    assert admin.post("/admin/library-sources", json=payload).status_code == 422
    payload["url"] = "smb://nas/Libros"

    def offline(*args, **kwargs):
        raise OSError("secret should not appear")

    monkeypatch.setattr(nas.smbclient, "scandir", offline)
    response = admin.post("/admin/library-sources", json=payload)
    assert response.status_code == 400
    assert "secret" not in response.text
    assert not list(db.scalars(select(Library)))


def test_source_changes_are_blocked_during_another_operation(admin, fake_nas, db):
    library = remote_library(db)
    payload = {"name": "NAS", "url": "smb://nas/Libros", "username": "reader"}
    with scan_manager.paused() as idle:
        assert idle
        assert admin.post("/admin/library-sources", json=payload).status_code == 409
        assert admin.patch(f"/admin/library-sources/{library.sources[0].id}", json=payload).status_code == 409
        assert admin.delete(f"/admin/library-sources/{library.sources[0].id}").status_code == 409
        assert scan_manager.start() is False


def test_invalid_source_edit_keeps_the_saved_connection(admin, db):
    library = remote_library(db)
    response = admin.patch(f"/admin/library-sources/{library.sources[0].id}", json={
        "name": "Other", "url": "file:///private", "username": "reader",
    })
    assert response.status_code == 422
    db.expire_all()
    assert library.sources[0].url == "smb://nas/Libros"
    assert library.name == "NAS"


def test_each_nas_connection_has_bounded_waits_and_cannot_redirect_credentials():
    calls = []
    connection = SimpleNamespace(
        receive=lambda request, **kwargs: calls.append(kwargs),
        disconnect=lambda **kwargs: calls.append(kwargs),
    )
    connections = nas._Connections("nas")
    connections["nas:445"] = connection
    connection.receive("request")
    assert calls[-1] == {"wait": True, "timeout": 30, "resolve_symlinks": False}
    connection.receive("request", timeout=120, resolve_symlinks=True)
    assert calls[-1]["timeout"] == 30
    assert calls[-1]["resolve_symlinks"] is False
    with pytest.raises(nas.NASUnavailable, match="otro servidor"):
        connections["other-nas:445"] = connection
    assert "other-nas:445" not in connections


def test_nas_can_join_an_existing_local_library(scanned, fake_nas, db, admin, reader, monkeypatch):
    monkeypatch.setattr(scan_manager, "start", lambda *args, **kwargs: True)
    library = db.scalar(select(Library).where(Library.folder == "Comics"))
    other_books = {book.id: book.library_id for book in db.scalars(select(Book).where(Book.library_id != library.id))}
    original_count = library.book_count
    relative = "Spy Family/Spy Family - Tomo 01 (#001-005).cbz"
    local_book = db.scalar(select(Book).where(Book.library_id == library.id, Book.relative_path == relative))
    local_id, collection_id = local_book.id, local_book.collection_id
    assert reader.put(f"/books/{local_id}/state", json={"status": "read"}).status_code == 200
    factories.make_cbz(fake_nas / relative, pages=2)
    response = admin.post("/admin/library-sources", json={
        "library_id": library.id, "name": "No renombrar Comics", "kind": "books",
        "url": "smb://nas/Libros", "username": "reader", "password": "secret",
    })
    assert response.status_code == 201, response.text
    source = response.json()
    assert source.get("library_id") == library.id
    assert scan_manager.run(library.id).errors == []
    db.expire_all()
    assert (library.name, library.kind, library.folder) == ("Comics", "comics", "Comics")
    assert library.book_count == original_count + 1
    assert all(db.get(Book, book_id).library_id == owner for book_id, owner in other_books.items())
    books = list(db.scalars(select(Book).where(Book.library_id == library.id, Book.relative_path == relative)))
    assert len(books) == 2
    assert all(book.collection_id == collection_id and not book.missing for book in books)
    remote_book = next(book for book in books if book.id != local_id)
    assert reader.get(f"/books/{local_id}").json()["state"]["status"] == "read"
    assert reader.get(f"/books/{local_id}/download").content == (scanned / "Comics" / relative).read_bytes()
    assert reader.get(f"/books/{remote_book.id}/download").content == (fake_nas / relative).read_bytes()
    assert admin.delete(f"/books/{remote_book.id}").status_code == 409
    assert admin.delete(f"/admin/library-sources/{source['id']}").status_code == 204
    db.expire_all()
    assert db.get(Library, library.id).book_count == original_count
    assert db.get(Book, local_id) is not None
    assert reader.get(f"/books/{local_id}").json()["state"]["status"] == "read"
    assert (fake_nas / relative).exists()


def test_multiple_sources_scan_independently_during_an_outage(scanned, fake_nas, db, admin, monkeypatch):
    monkeypatch.setattr(scan_manager, "start", lambda *args, **kwargs: True)
    library = db.scalar(select(Library).where(Library.folder == "Comics"))
    sources = []
    for folder in ("First", "Second"):
        factories.make_cbz(fake_nas / folder / "Spy Family" / "extra.cbz", pages=2)
        (fake_nas / folder / "Spy Family" / "poster.jpg").write_bytes(factories.image_bytes())
        response = admin.post("/admin/library-sources", json={
            "library_id": library.id, "url": f"smb://nas/Libros/{folder}", "username": "reader",
        })
        assert response.status_code == 201, response.text
        sources.append(response.json())
    assert scan_manager.run(library.id).errors == []
    assert len(list(db.scalars(select(Library)))) == 2
    first = db.scalar(select(Book).where(Book.source_id == sources[0]["id"]))
    second = db.scalar(select(Book).where(Book.source_id == sources[1]["id"]))
    assert first.id != second.id
    assert first.collection_id == second.collection_id
    collection = first.collection
    assert collection.poster_source_id == sources[0]["id"]
    thumb = covers.cover_path("collections", collection.id, "thumb")
    thumb.unlink()
    (fake_nas / "Second" / "Spy Family" / "extra.cbz").unlink()
    scandir = nas.smbclient.scandir

    def partial_outage(remote, **kwargs):
        if remote.startswith(r"\\nas\Libros\First"):
            raise OSError("offline")
        return scandir(remote, **kwargs)

    monkeypatch.setattr(nas.smbclient, "scandir", partial_outage)
    result = scan_manager.run(library.id)
    assert result.errors
    db.expire_all()
    assert library.available is True
    assert first.missing is False
    assert second.missing is True
    assert collection.poster_source_id == sources[0]["id"]
    assert not thumb.exists()
    assert all(not book.missing for book in db.scalars(select(Book).where(
        Book.library_id == library.id, Book.source_id.is_(None),
    )))

    monkeypatch.setattr(nas.smbclient, "scandir", scandir)
    assert scan_manager.run(library.id).errors == []
    db.refresh(collection)
    assert collection.poster_source_id == sources[0]["id"] and thumb.is_file()


def test_existing_nas_source_can_join_comics_without_losing_reading_data(scanned, fake_nas, db, admin, reader, monkeypatch):
    monkeypatch.setattr(scan_manager, "start", lambda *args, **kwargs: True)
    previous = remote_library(db)
    previous_id = previous.id
    target = db.scalar(select(Library).where(Library.folder == "Comics"))
    source_id = previous.sources[0].id
    factories.make_cbz(fake_nas / "Spy Family" / "Extra.cbz", pages=2)
    factories.make_cbz(fake_nas / "New collection" / "01.cbz", pages=3)
    assert scan_manager.run(previous.id).errors == []
    remote_books = list(db.scalars(select(Book).where(Book.library_id == previous.id)))
    user_id = reader.get("/auth/me").json()["id"]
    for book in remote_books:
        assert reader.put(f"/books/{book.id}/state", json={
            "status": "read", "bookmarks": [1], "reading_page": 1, "reading_total": 2,
        }).status_code == 200
        db.add(UserCollectionState(user_id=user_id, collection_id=book.collection_id, reading_mode="oriental"))
    db.commit()
    new_collection_id = next(book.collection_id for book in remote_books if book.relative_path.startswith("New collection/"))
    existing_collection = db.scalar(select(Collection).where(Collection.library_id == target.id, Collection.folder == "Spy Family"))
    response = admin.patch(f"/admin/library-sources/{source_id}", json={
        "library_id": target.id, "url": "smb://nas/Libros", "username": "reader",
    })
    assert response.status_code == 200, response.text
    assert response.json()["library_id"] == target.id
    db.expire_all()
    assert db.get(Library, previous_id) is None
    assert db.get(Collection, new_collection_id).library_id == target.id
    assert db.get(UserCollectionState, (user_id, existing_collection.id)).reading_mode == "oriental"
    assert nas.decrypt_password(db.get(LibrarySource, source_id).password_encrypted) == "secret"
    for book in remote_books:
        assert db.get(Book, book.id).library_id == target.id
        state = reader.get(f"/books/{book.id}").json()["state"]
        assert state["status"] == "read"
        assert state["bookmarks"] == [1]
        assert reader.get(f"/books/{book.id}/read").status_code == 200
    assert scan_manager.run(target.id).errors == []


def test_library_sources_migration_preserves_books_states_and_credentials(tmp_path, monkeypatch):
    engine = database.create_db_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    monkeypatch.setattr(database, "engine", engine)
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    command.upgrade(config, "0017_nas_libraries")
    encrypted = nas.encrypt_password("migration-secret")
    moment = utcnow()
    metadata = MetaData()
    with engine.begin() as connection:
        libraries = Table("libraries", metadata, autoload_with=connection)
        users = Table("users", metadata, autoload_with=connection)
        books = Table("books", metadata, autoload_with=connection)
        collections = Table("collections", metadata, autoload_with=connection)
        states = Table("user_book_states", metadata, autoload_with=connection)
        connection.execute(libraries.insert().values(
            id=1, name="Local", slug="local", folder="Comics", created_at=moment, updated_at=moment,
        ))
        connection.execute(libraries.insert().values(
            id=2, name="NAS", slug="nas", folder=".nas-old", source_url="smb://nas/Libros",
            source_username="reader", source_password=encrypted, created_at=moment, updated_at=moment,
            poster_file="poster.jpg", book_count=1, collection_count=1,
        ))
        connection.execute(users.insert().values(
            id=1, username="reader", display_name="Reader", password_hash="test-only",
            created_at=moment, updated_at=moment,
        ))
        connection.execute(collections.insert().values(
            id=20, library_id=2, name="Saga", sort_name="saga", folder="Saga",
            folder_hash=hashlib.sha1(b"Saga").hexdigest(), created_at=moment, updated_at=moment,
            poster_file="Saga/poster.jpg",
        ))
        for book_id, library_id in ((10, 1), (11, 2)):
            connection.execute(books.insert().values(
                id=book_id, library_id=library_id, collection_id=20 if library_id == 2 else None,
                relative_path="Saga/book.epub", path_hash=hashlib.sha1(b"Saga/book.epub").hexdigest(),
                filename="book.epub", format="epub", file_size=100, file_mtime=1,
                title="Book", sort_title="book", search_text="book",
                added_at=moment, updated_at=moment, scanned_at=moment,
            ))
            connection.execute(states.insert().values(
                user_id=1, book_id=book_id, status="read", read_at=moment, updated_at=moment,
                reading_page=3, reading_total=5, bookmarks=[1, 3],
            ))
    command.upgrade(config, "head")
    with Session(engine) as session:
        assert len(list(session.scalars(select(Book)))) == 2
        assert len(list(session.scalars(select(UserBookState)))) == 2
        source = session.get(LibrarySource, 2)
        assert source.library_id == 2
        assert source.password_encrypted == encrypted
        assert session.get(Book, 10).source_id is None
        assert session.get(Book, 11).source_id == source.id
        assert session.get(Book, 11).path_hash == hashlib.sha1(b"nas:2/Saga/book.epub").hexdigest()
        assert session.get(Collection, 20).poster_source_id == source.id
        assert session.get(Library, 2).poster_source_id == source.id
        assert session.get(UserBookState, (1, 11)).bookmarks == [1, 3]
        assert session.get(UserBookState, (1, 11)).hidden_from_reading is False
        assert session.get(UserBookState, (1, 11)).reader_font_family is None
        assert session.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert session.execute(text("PRAGMA foreign_key_check")).all() == []
    command.downgrade(config, "0017_nas_libraries")
    command.upgrade(config, "head")
    with Session(engine) as session:
        assert session.get(Book, 11).source_id == 2
        assert session.get(UserBookState, (1, 10)).reading_page == 3
        assert session.get(LibrarySource, 2).password_encrypted == encrypted
    engine.dispose()