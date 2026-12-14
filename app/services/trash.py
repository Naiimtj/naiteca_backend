"""Move deleted books into DATA_DIR/.papelera, where an admin can still recover them by hand."""

import errno
import logging
import posixpath
import shutil
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from sqlalchemy.orm import Session

from app import formats
from app.formats.base import IMAGE_EXTENSIONS
from app.models import Book, Library
from app.services import covers, previews
from app.services.paths import book_entry, trash_destination
from app.services.scanner import refresh_counts

logger = logging.getLogger("naiteca.trash")
_deletion_lock = threading.Lock()
_progress_lock = threading.Lock()
_active_deletion = False
_processed_files = 0
_total_files = 0


@contextmanager
def deletion_slot():
    """Reserve the filesystem move operation for one request at a time."""
    acquired = _deletion_lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            _deletion_lock.release()


def begin_deletion(total: int) -> None:
    global _active_deletion, _processed_files, _total_files
    with _progress_lock:
        _active_deletion = True
        _processed_files = 0
        _total_files = total


def advance_deletion() -> None:
    global _processed_files
    with _progress_lock:
        _processed_files += 1


def end_deletion() -> None:
    global _active_deletion
    with _progress_lock:
        _active_deletion = False


def deletion_progress() -> dict[str, int | bool]:
    with _progress_lock:
        return {"active": _active_deletion, "processed": _processed_files, "total": _total_files}


def _reason(exc: OSError) -> str:
    if exc.errno == errno.EROFS:
        return "La carpeta de datos está montada en solo lectura."
    if exc.errno in (errno.EACCES, errno.EPERM):
        return "Naiteca no tiene permiso de escritura en la carpeta de datos."
    return "No se pudo mover el archivo a la papelera."


def _own_covers(entry: Path) -> list[Path]:
    """Cover images named after the book, unless another format of it still uses them."""
    stem = entry.stem.lower()
    namesakes = [item for item in entry.parent.iterdir() if item != entry and item.stem.lower() == stem]
    if any(item.suffix[1:].lower() in formats.FORMATS for item in namesakes):
        return []
    return [item for item in namesakes if item.suffix.lower() in IMAGE_EXTENSIONS]


def _move(entry: Path, library: Library, relative: str) -> None:
    target = trash_destination(library, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(entry, target)


def _trash_files(book: Book) -> None:
    if book.read_only:
        raise OSError(errno.EROFS, "Las bibliotecas del NAS son de solo lectura.")
    try:
        entry = book_entry(book)
    except FileNotFoundError:
        return  # already gone from disk: only the catalog entry is left
    images = _own_covers(entry)
    _move(entry, book.library, book.relative_path)
    folder = posixpath.dirname(book.relative_path)
    for image in images:
        try:
            _move(image, book.library, posixpath.join(folder, image.name))
        except OSError:
            logger.warning("Could not move the cover %s to the trash", image, exc_info=True)


def trash_books(
    db: Session, books: list[Book], on_progress: Callable[[], None] | None = None
) -> tuple[list[int], list[dict]]:
    """Trash each book's files and drop it from the catalog; a book whose file cannot move is kept."""
    deleted: list[int] = []
    failed: list[dict] = []
    libraries: dict[int, Library] = {}
    for book in books:
        try:
            _trash_files(book)
        except OSError as exc:
            logger.warning("Could not move %s to the trash: %s", book.relative_path, exc)
            detail = "Los archivos del NAS son de solo lectura." if book.read_only else _reason(exc)
            failed.append({"id": book.id, "title": book.title, "detail": detail})
        else:
            libraries[book.library_id] = book.library
            deleted.append(book.id)
            db.delete(book)
        finally:
            if on_progress:
                on_progress()
    for library in libraries.values():
        refresh_counts(db, library)
    db.commit()
    for book_id in deleted:
        previews.purge(book_id)
        covers.delete_cover("books", book_id)
        covers.delete_cover("custom", book_id)
    return deleted, failed
