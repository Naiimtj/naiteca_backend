"""Resolve local files inside DATA_DIR and read-only NAS files into the cache."""

import errno
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.config import get_settings
from app.models import Book, Collection, Library, LibrarySource
from app.services import nas

# Hidden, so the scanner never turns it into a library.
TRASH_FOLDER = ".papelera"


def data_root() -> Path:
    return get_settings().data_dir.resolve()


def _safe(candidate: Path) -> Path:
    resolved = candidate.resolve()
    if not resolved.is_relative_to(data_root()) or not resolved.is_file():
        raise FileNotFoundError(str(candidate))
    return resolved


def library_dir(library: Library) -> Path:
    if library.read_only:
        raise OSError(errno.EROFS, "Las bibliotecas del NAS son de solo lectura.")
    return get_settings().data_dir / library.folder


def book_file(book: Book) -> Path:
    if book.read_only:
        with source_client(book.source) as source:
            return source.cached_file(book.library_id, book.relative_path, book.file_size, book.file_mtime)
    return _safe(library_dir(book.library) / book.relative_path)


def book_entry(book: Book) -> Path:
    """The book's own directory entry: a symlinked book is moved, never its target."""
    if book.read_only:
        raise OSError(errno.EROFS, "Las bibliotecas del NAS son de solo lectura.")
    book_file(book)
    return library_dir(book.library) / book.relative_path


def trash_destination(library: Library, relative: str) -> Path:
    """Free path mirroring `<library>/<relative>` inside the trash; earlier deletions are never overwritten."""
    trash = get_settings().data_dir / TRASH_FOLDER
    target = original = trash / library.folder / relative
    if not target.resolve().is_relative_to(trash.resolve()):
        raise FileNotFoundError(relative)
    counter = 2
    while os.path.lexists(target):
        target = original.with_name(f"{original.stem} ({counter}){original.suffix}")
        counter += 1
    return target


def collection_poster_file(collection: Collection) -> Path:
    if not collection.poster_file:
        raise FileNotFoundError("no poster")
    if collection.poster_source_id is not None:
        with source_client(collection.poster_source) as source:
            details = source.stat(collection.poster_file)
            return source.cached_file(
                collection.library_id, collection.poster_file, details.st_size, collection.poster_mtime or 0,
            )
    return _safe(library_dir(collection.library) / collection.poster_file)


def source_client(source: LibrarySource | None) -> nas.SMBClient:
    if source is None:
        raise ValueError("La biblioteca no tiene un origen NAS.")
    return nas.SMBClient(
        source.url, source.username, nas.decrypt_password(source.password_encrypted),
    )


class LibraryFiles:
    def __init__(self, library: Library, data_dir: Path, source: LibrarySource | None = None):
        self.root = data_dir / library.folder
        self.source = source
        self.source_id = source.id if source else None
        self.remote = source_client(source) if source else None

    def __enter__(self) -> "LibraryFiles":
        return self

    def __exit__(self, *args) -> None:
        if self.remote:
            self.remote.__exit__(*args)

    def names(self, directory: str) -> list[str]:
        if self.remote:
            return [entry.name for entry in self.remote.entries(directory)]
        candidate = (self.root / directory).resolve()
        if not candidate.is_relative_to(data_root()):
            raise FileNotFoundError(directory)
        return sorted(os.listdir(candidate))

    def stat(self, relative: str):
        return self.remote.stat(relative) if self.remote else _safe(self.root / relative).stat()

    def read_bytes(self, relative: str, limit: int) -> bytes:
        if self.remote:
            return self.remote.read_bytes(relative, limit)
        path = _safe(self.root / relative)
        return path.read_bytes() if path.stat().st_size <= limit else b""

    @contextmanager
    def file(self, relative: str, details=None) -> Iterator[Path]:
        if self.remote:
            with self.remote.temporary_file(relative, details) as path:
                yield path
        else:
            yield _safe(self.root / relative)
