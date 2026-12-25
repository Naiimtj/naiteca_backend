"""Library scanner.

Folder conventions (relative to DATA_DIR):

    <Library>/                      one library per top-level folder
    <Library>/poster.jpg            optional library poster
    <Library>/_oneshots/<file>      standalone books
    <Library>/_oneshots/<Book>/<file>      Spanish standalone edition
    <Library>/_oneshots/<Book>/en/<file>   English standalone edition
    <Library>/<Collection>/<file>   Spanish books (nested folders allowed)
    <Library>/<Collection>/en/<file> English books of the same collection
    <Library>/<Collection>/poster.jpg   optional collection poster
    <any>/<Book name>.jpg           optional cover next to "<Book name>.<ext>"

Scans are incremental: unchanged files (same size and mtime) are skipped,
moved files keep their identity (content hash) and vanished files are only
flagged ``missing`` so user data survives temporary outages.

Each local library and NAS source also caches the mtime of every folder it
has scanned. When a folder's mtime has not changed, none of its files are
re-stat'd or re-read: most filesystems bump a directory's mtime whenever an
entry inside it is added, renamed or removed, so an unchanged mtime means the
folder's contents are exactly what they were last scan. This turns a routine
scan of a library with tens of thousands of books into a scan of a much
smaller number of folders. Pass ``deep=True`` to ignore the cache and fully
re-read every file (e.g. after unlocking metadata or fixing files).
"""

import hashlib
import logging
import os
import re
import threading
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from app import formats
from app.config import get_settings
from app.formats.base import IMAGE_EXTENSIONS, BookMetadata, FormatError
from app.models import (
    Author,
    Book,
    Collection,
    CollectionPoster,
    Library,
    LibrarySource,
    Tag,
    UserBookState,
    book_authors,
    book_tags,
    utcnow,
)
from app.services import covers, nas, previews
from app.services.paths import LibraryFiles
from app.services.text import (
    clean,
    name_key,
    normalize,
    parse_collection_folder,
    parse_comic_filename,
    parse_series_range,
    person_sort_key,
    slugify,
    sort_key,
    split_title_author,
)

logger = logging.getLogger("naiteca.scanner")

ONESHOTS_FOLDER = "_oneshots"
POSTER_NAMES = ("poster", "cover", "folder", "portada")
IGNORED_DIRS = {"@eadir", "#recycle", "__macosx", "$recycle.bin", ".trash", "lost+found"}
MAX_SIDECAR_BYTES = 30 * 1024 * 1024
MAX_ERRORS = 50
SYMLINK_ERROR = (
    "«{path}» es un enlace simbólico y el contenedor no puede seguirlo: "
    "pon los libros dentro de la carpeta de datos o apunta NAITECA_DATA_DIR a la carpeta real."
)


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _hidden(name: str) -> bool:
    return name.startswith((".", "~$")) or name.lower() in IGNORED_DIRS


def _hash(value: str, source_id: int | None = None) -> str:
    if source_id is not None:
        value = f"nas:{source_id}/{value}"
    return hashlib.sha1(value.encode("utf-8", "surrogateescape")).hexdigest()


def _same_time(first: float | None, second: float | None) -> bool:
    if first is None or second is None:
        return first is second
    return abs(first - second) < 0.001


def _extension(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def version_language(directory: str) -> str:
    """Return the edition language encoded below a collection's top folder."""
    return "en" if any(part.casefold() == "en" for part in directory.split("/")[1:]) else "es"


def content_hash(path: Path, size: int) -> str:
    """Cheap identity hash (size + first/last 64 KiB) used to follow moved files."""
    digest = hashlib.sha1(str(size).encode())
    with open(path, "rb") as handle:
        digest.update(handle.read(65536))
        if size > 131072:
            handle.seek(-65536, os.SEEK_END)
            digest.update(handle.read(65536))
    return digest.hexdigest()


def guess_kind(folder: str) -> str:
    words = set(re.findall(r"\w+", normalize(folder)))
    if "bd" in words or any(word.startswith(("comic", "manga", "tebeo", "historieta")) for word in words):
        return "comics"
    return "books"


def _poster_in(names: list[str]) -> str | None:
    candidates = {
        name.rsplit(".", 1)[0].lower(): name
        for name in names
        if name.lower().endswith(IMAGE_EXTENSIONS)
    }
    return next((candidates[stem] for stem in POSTER_NAMES if stem in candidates), None)


def _cache_folder_poster(
    entity: Library | Collection, kind: str, files: LibraryFiles, relative: str, mtime: float,
) -> bool:
    data = files.read_bytes(relative, MAX_SIDECAR_BYTES)
    color = covers.store_cover(kind, entity.id, data) if data else None
    if color is None:
        return False
    if (entity.poster_file != relative or entity.poster_source_id != files.source_id
            or not _same_time(entity.poster_mtime, mtime)):
        entity.poster_version += 1
    entity.poster_file, entity.poster_source_id = relative, files.source_id
    entity.poster_mtime, entity.poster_color = mtime, color
    return True


def repair_collection_poster(
    db: Session, collection: Collection, *, candidates: Sequence[tuple[LibrarySource | None, str | None]] | None = None,
) -> str:
    """Repair only this collection's renditions; do not reconcile books or remove a missing source."""
    if collection.custom_poster_color is not None:
        data = db.scalar(select(CollectionPoster.data).where(CollectionPoster.collection_id == collection.id))
        if not data or covers.store_cover("custom-collections", collection.id, data) is None:
            raise ValueError("El póster subido no tiene una imagen válida en MySQL.")
        return "imagen subida (MySQL)"

    library = collection.library
    if candidates is None:
        sources = ([None] if not library.read_only else []) + list(library.sources)
        candidates = [(source, None) for source in sources]
    errors = []
    for source, poster in candidates:
        origin = f"NAS {source.id}" if source is not None else "local"
        try:
            with LibraryFiles(library, get_settings().data_dir, source) as files:
                if poster is None:
                    poster = _poster_in(files.names(collection.folder))
                if poster is None:
                    continue
                relative = f"{collection.folder}/{poster}"
                if not _cache_folder_poster(
                    collection, "collections", files, relative, files.stat(relative).st_mtime,
                ):
                    raise ValueError(f"El póster de {origin} no es una imagen válida o supera el límite.")
                return f"{origin}: {relative}"
        except FileNotFoundError:
            continue
        except nas.NASUnavailable as exc:
            if source is not None and collection.poster_source_id == source.id:
                raise
            errors.append(f"{origin}: {exc}")
    if errors:
        raise nas.NASUnavailable("; ".join(errors))
    raise FileNotFoundError(f"No se encontró un póster en la carpeta «{collection.folder}» de los orígenes configurados.")


def refresh_counts(db: Session, library: Library) -> None:
    db.flush()
    counts = dict(
        db.execute(
            select(Book.collection_id, func.count())
            .where(Book.library_id == library.id, Book.missing.is_(False))
            .group_by(Book.collection_id)
        ).all()
    )
    active = 0
    for collection in db.scalars(select(Collection).where(Collection.library_id == library.id)):
        collection.book_count = counts.get(collection.id, 0)
        collection.missing = collection.book_count == 0
        if not collection.folder.casefold().startswith(f"{ONESHOTS_FOLDER}/"):
            active += 0 if collection.missing else 1
    library.book_count = sum(counts.values())
    library.collection_count = active
    source_counts = {
        source_id: (books, collections)
        for source_id, books, collections in db.execute(
            select(Book.source_id, func.count(), func.count(func.distinct(Book.collection_id)))
            .where(Book.library_id == library.id, Book.missing.is_(False))
            .group_by(Book.source_id)
        )
    }
    for source in db.scalars(select(LibrarySource).where(LibrarySource.library_id == library.id)):
        source.book_count, source.collection_count = source_counts.get(source.id, (0, 0))


@dataclass
class ScanStatus:
    state: str = "idle"
    started_at: datetime | None = None
    finished_at: datetime | None = None
    library: str | None = None
    processed: int = 0
    total: int = 0
    added: int = 0
    updated: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)

    def error(self, message: str) -> None:
        self.errors.append(message)
        del self.errors[:-MAX_ERRORS]


class Linker:
    """Maintains the ordered author and tag links of a book, reusing existing rows."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self._authors: dict[str, Author] = {}
        self._tags: dict[str, Tag] = {}

    def clear(self) -> None:
        self._authors.clear()
        self._tags.clear()

    def link(self, book: Book, authors: list[str], tags: list[str]) -> None:
        self.db.execute(delete(book_authors).where(book_authors.c.book_id == book.id))
        self.db.execute(delete(book_tags).where(book_tags.c.book_id == book.id))
        linked: set[int] = set()
        for position, author_name in enumerate(authors):
            author = self._author(author_name)
            if author.id not in linked:
                linked.add(author.id)
                self.db.execute(
                    insert(book_authors).values(book_id=book.id, author_id=author.id, position=position)
                )
        linked.clear()
        for tag_name in tags:
            tag = self._tag(tag_name)
            if tag.id not in linked:
                linked.add(tag.id)
                self.db.execute(insert(book_tags).values(book_id=book.id, tag_id=tag.id))
        self.db.expire(book, ["authors", "tags"])

    def _author(self, name: str) -> Author:
        key = name_key(name)
        author = self._authors.get(key) or self.db.scalar(select(Author).where(Author.name_key == key))
        if author is None:
            value = _nfc(clean(name))[:255]
            author = Author(name=value, name_key=key, sort_name=person_sort_key(value))
            self.db.add(author)
            self.db.flush()
        self._authors[key] = author
        return author

    def _tag(self, name: str) -> Tag:
        key = name_key(name)[:120]
        tag = self._tags.get(key) or self.db.scalar(select(Tag).where(Tag.name_key == key))
        if tag is None:
            tag = Tag(name=_nfc(clean(name))[:120], name_key=key)
            self.db.add(tag)
            self.db.flush()
        self._tags[key] = tag
        return tag


class LibraryScanner:
    def __init__(self, db: Session, data_dir: Path, status: ScanStatus, stop: threading.Event):
        self.db = db
        self.data_dir = data_dir
        self.status = status
        self.stop = stop
        self.linker = Linker(db)
        self.cached_library_covers = covers.cached_cover_ids("libraries")
        self.cached_collection_covers = covers.cached_cover_ids("collections")
        self.cached_collection_uploads = covers.cached_cover_ids("custom-collections")

    # ----------------------------------------------------------------- libraries
    def run(self, library_id: int | None = None, deep: bool = False) -> None:
        libraries = [
            library
            for library in self.discover()
            if library_id is None or library.id == library_id
        ]
        for library in libraries:
            if self.stop.is_set():
                return
            self.status.library = library.name
            local_available = not library.read_only and library.available
            sources = list(self.db.scalars(
                select(LibrarySource).where(LibrarySource.library_id == library.id).order_by(LibrarySource.id)
            ))
            origins: list[LibrarySource | None] = ([None] if local_available else []) + sources
            posters: dict[str, list[tuple[LibrarySource | None, str]]] = {}
            for source in origins:
                if self.stop.is_set():
                    return
                try:
                    with LibraryFiles(library, self.data_dir, source) as files:
                        unreadable: dict[str, str] = {}
                        entries = (
                            files.remote.walk(_hidden, self.stop, unreadable=unreadable)
                            if files.remote else self._walk(files.root)
                        )
                        self.status.total += sum(
                            1 for _directory, _mtime, names in entries for name in names
                            if _extension(name) in formats.FORMATS
                        )
                        if source:
                            source.available = True
                            source.error = next(iter(unreadable.values()), "")[:512] or None
                            for message in unreadable.values():
                                logger.warning("Scan skipped directory on source %s: %s", source.id, message)
                                self.status.error(f"{library.name}: {message}")
                        self.scan_library(library, entries, deep, files, unreadable)
                        if self.stop.is_set():
                            return
                        for directory, _mtime, names in entries:
                            folder = self._collection_folder(directory)
                            if folder and folder[0] == directory and (poster := _poster_in(names)):
                                posters.setdefault(directory, []).append((source, poster))
                except nas.NASUnavailable as exc:
                    self.db.rollback()
                    self.linker.clear()
                    if source:
                        source.available = isinstance(exc, nas.NASPathUnavailable)
                        source.error = str(exc)[:512]
                        logger.warning("Scan interrupted on source %s: %s", source.id, exc)
                    refresh_counts(self.db, library)
                    self.db.commit()
                    self.status.error(f"{library.name}: {exc}")
            library.available = local_available or any(source.available for source in sources)
            if not self.stop.is_set():
                self._repair_missing_posters(library, posters, {source.id for source in sources if not source.available})
            self.db.commit()
        if library_id is None and not self.stop.is_set():
            self._delete_orphans()

    def discover(self) -> list[Library]:
        all_libraries = list(self.db.scalars(select(Library)))
        active = [library for library in all_libraries if library.deleted_at is None]
        retired_folders = {
            library.folder.casefold() for library in all_libraries
            if library.deleted_at is not None and not library.read_only
        }
        remote = [library for library in active if library.read_only]
        existing = {
            library.folder.casefold(): library
            for library in active if not library.read_only
        }
        slugs = {library.slug for library in all_libraries}
        found: set[str] = set()
        ignored_retired = False
        entries: list[os.DirEntry[str]] | None = None
        if not self.data_dir.is_dir():
            self.status.error(f"No existe la carpeta de libros {self.data_dir}: revisa NAITECA_DATA_DIR en .env.")
        else:
            try:
                entries = sorted(os.scandir(self.data_dir), key=lambda item: item.name.lower())
            except PermissionError:
                self.status.error(f"Sin permiso para leer {self.data_dir}: dale permiso de lectura (chmod -R a+rX).")
        for entry in entries or []:
            if _hidden(entry.name):
                continue
            if entry.is_symlink():
                self.status.error(SYMLINK_ERROR.format(path=entry.name))
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue
            folder_key = entry.name.casefold()
            if folder_key in retired_folders:
                ignored_retired = True
                continue
            found.add(folder_key)
            library = existing.get(folder_key)
            if library is None:
                name = _nfc(clean(entry.name))
                slug = base = slugify(name)
                counter = 2
                while slug in slugs:
                    slug, counter = f"{base}-{counter}", counter + 1
                slugs.add(slug)
                library = Library(
                    name=name[:120], slug=slug, folder=entry.name,
                    kind=guess_kind(name), sort_order=len(existing),
                )
                self.db.add(library)
                existing[folder_key] = library
            elif library.folder != entry.name:
                library.folder = entry.name
            library.available = True
        if entries is not None and not found and not ignored_retired and (existing or not remote):
            self.status.error(
                f"La carpeta de libros {self.data_dir} está vacía: revisa NAITECA_DATA_DIR en .env."
                if not entries
                else f"{self.data_dir} no contiene carpetas: crea una por biblioteca (por ejemplo Libros o Comics)."
            )
        for folder, library in existing.items():
            if folder not in found:
                library.available = False
        self.db.commit()
        return sorted([*existing.values(), *remote], key=lambda item: (item.sort_order, item.name))

    def _walk(self, root: Path) -> list[tuple[str, float, list[str]]]:
        def unreadable(error: OSError) -> None:
            logger.warning("Cannot read %s: %s", error.filename, error.strerror)
            self.status.error(f"No se puede leer {error.filename}: {error.strerror}")

        entries: list[tuple[str, float, list[str]]] = []
        for directory, dirnames, filenames in os.walk(root, onerror=unreadable, followlinks=False):
            relative = Path(directory).relative_to(root).as_posix()
            linked = {name for name in dirnames if os.path.islink(os.path.join(directory, name))}
            for name in sorted(linked):
                self.status.error(SYMLINK_ERROR.format(path=Path(root.name, relative, name).as_posix()))
            dirnames[:] = sorted(name for name in dirnames if not _hidden(name) and name not in linked)
            try:
                mtime = os.stat(directory).st_mtime
            except OSError:
                mtime = 0.0
            entries.append((
                "" if relative == "." else relative, mtime, sorted(n for n in filenames if not _hidden(n)),
            ))
        return entries

    def scan_library(
        self, library: Library, entries: list[tuple[str, float, list[str]]], deep: bool, files: LibraryFiles,
        unreadable: dict[str, str],
    ) -> None:
        self.status.library = library.name
        books = {
            book.path_hash: book for book in self.db.scalars(select(Book).where(
                Book.library_id == library.id,
                Book.source_id == files.source_id if files.source_id is not None else Book.source_id.is_(None),
            ))
        }
        collections = {
            collection.folder_hash: collection
            for collection in self.db.scalars(select(Collection).where(Collection.library_id == library.id))
        }
        present = {
            _hash(f"{directory}/{name}" if directory else name, files.source_id)
            for directory, _mtime, names in entries
            for name in names
            if _extension(name) in formats.FORMATS
        }
        seen: set[str] = set()
        if unreadable:
            seen.update(
                key for key, book in books.items()
                if any(parent.as_posix() in unreadable for parent in Path(book.relative_path).parents)
            )
            present.update(seen)
        checked_posters: set[str] = set()
        cache = files.source.dir_mtimes if files.source else library.dir_mtimes
        previous_mtimes: dict[str, float] = {} if deep else dict(cache or {})
        dir_mtimes: dict[str, float] = {}
        for directory, dir_mtime, names in entries:
            dir_mtimes[directory] = dir_mtime
            if not directory:
                self._update_poster(
                    library, "libraries", files, "", names,
                    force_cover=(
                        library.poster_file is not None
                        and library.id not in self.cached_library_covers
                    ),
                    cached_ids=self.cached_library_covers,
                )
            book_names = [name for name in names if _extension(name) in formats.FORMATS]
            if book_names and _same_time(previous_mtimes.get(directory), dir_mtime):
                hashes = [_hash(f"{directory}/{name}" if directory else name, files.source_id) for name in book_names]
                known = [books.get(path_hash) for path_hash in hashes]
                if all(book is not None and not book.missing for book in known):
                    seen.update(hashes)
                    self.status.processed += len(book_names)
                    continue
            for name in book_names:
                if self.stop.is_set():
                    return
                relative = f"{directory}/{name}" if directory else name
                try:
                    collection = self._collection(
                        library, files, directory, collections, checked_posters,
                        self.cached_collection_covers,
                    )
                    book = self._process(
                        library, files, directory, name, names, collection, books, present, deep,
                    )
                    if book is not None:
                        seen.add(book.path_hash)
                    self.db.commit()
                except nas.NASUnavailable:
                    raise
                except Exception as exc:  # a single broken file must not stop the scan
                    self.db.rollback()
                    self.linker.clear()
                    logger.exception("Failed to scan %s/%s", library.folder, relative)
                    self.status.error(f"{library.name}/{relative}: {exc}")
                    if _hash(relative, files.source_id) in books:
                        seen.add(_hash(relative, files.source_id))
                finally:
                    self.status.processed += 1

        for path_hash, book in books.items():
            if path_hash not in seen and not book.missing:
                book.missing = True
                self.status.removed += 1
                previews.purge(book.id)
        self._restore_existing_replacements(library, books, present)
        refresh_counts(self.db, library)
        if files.source:
            files.source.dir_mtimes = dir_mtimes
            files.source.last_scanned_at = utcnow()
        else:
            library.dir_mtimes = dir_mtimes
        library.last_scanned_at = utcnow()
        self.db.commit()

    # ------------------------------------------------------------- collections
    @staticmethod
    def _collection_folder(directory: str) -> tuple[str, str] | None:
        if not directory:
            return None
        parts = directory.split("/")
        if parts[0].casefold() == ONESHOTS_FOLDER:
            return ("/".join(parts[:2]), parts[1]) if len(parts) > 1 else None
        return parts[0], parts[0]

    def _repair_missing_posters(
        self, library: Library, posters: dict[str, list[tuple[LibrarySource | None, str]]],
        offline_sources: set[int],
    ) -> None:
        for collection in self.db.scalars(select(Collection).where(
            Collection.library_id == library.id, Collection.missing.is_(False),
        )):
            if self.stop.is_set():
                return
            uploaded = collection.custom_poster_color is not None
            cached = self.cached_collection_uploads if uploaded else self.cached_collection_covers
            candidates = posters.get(collection.folder, [])
            if (uploaded or collection.poster_file is not None) and collection.id in cached:
                continue
            if not uploaded:
                if not library.available or (not candidates and not collection.poster_file):
                    continue
                owner = collection.poster_source_id
                if owner is not None and owner in offline_sources:
                    candidates = [(source, name) for source, name in candidates if source is None or source.id < owner]
                    if not candidates:
                        continue
            try:
                repair_collection_poster(self.db, collection, candidates=candidates)
            except (OSError, ValueError) as exc:
                self.status.error(f"{library.name}/{collection.folder}: {exc}")
            else:
                cached.add(collection.id)

    def _collection(
        self, library: Library, files: LibraryFiles, directory: str,
        collections: dict[str, Collection], checked: set[str], cached_ids: set[int],
    ) -> Collection | None:
        folder_details = self._collection_folder(directory)
        if folder_details is None:
            return None
        folder, folder_name = folder_details
        folder_hash = _hash(folder)
        collection = collections.get(folder_hash)
        if collection is None:
            archived = list(self.db.scalars(
                select(Collection).join(Library).where(
                    Collection.folder_hash == folder_hash,
                    Library.deleted_at.is_not(None),
                ).limit(2)
            ))
            if len(archived) == 1:
                collection = archived[0]
                collection.library = library
                collection.missing = False
                collections[folder_hash] = collection
            else:
                name, author = parse_collection_folder(_nfc(folder_name), library.kind)
                collection = Collection(
                    library_id=library.id, folder=folder, folder_hash=folder_hash,
                    name=name[:255], sort_name=sort_key(name)[:255], author_hint=author,
                    search_text=normalize(f"{name} {author or ''}")[:1024],
                )
                self.db.add(collection)
                self.db.flush()
                collections[folder_hash] = collection
        if folder_hash not in checked and collection.id in cached_ids:
            checked.add(folder_hash)
            try:
                names = files.names(folder)
            except nas.NASUnavailable:
                raise
            except OSError:
                names = []
            self._update_poster(
                collection, "collections", files, folder, names,
                cached_ids=cached_ids,
            )
        return collection

    def _local_poster_exists(self, entity: Library | Collection) -> bool:
        if not entity.poster_file:
            return False
        library = entity if isinstance(entity, Library) else entity.library
        if library.read_only:
            return False
        root = (self.data_dir / library.folder).resolve()
        candidate = (root / entity.poster_file).resolve()
        return candidate.is_relative_to(root) and candidate.is_file()

    def _update_poster(
        self, entity: Library | Collection, kind: str, files: LibraryFiles,
        folder: str, names: list[str], *, force_cover: bool = False,
        cached_ids: set[int] | None = None,
    ) -> None:
        poster = _poster_in(names)
        owner = entity.poster_source_id
        if entity.poster_file and owner != files.source_id:
            if not poster:
                return
            if files.source_id is not None and (
                (owner is None and self._local_poster_exists(entity))
                or (owner is not None and owner < files.source_id)
            ):
                return
        relative = f"{folder}/{poster}" if folder and poster else poster
        mtime = files.stat(relative).st_mtime if relative else None
        unchanged = (
            owner == files.source_id
            and relative == entity.poster_file
            and _same_time(mtime, entity.poster_mtime)
        )
        if unchanged and not force_cover:
            return
        if entity.id is None:
            self.db.flush()
        if relative and mtime is not None and _cache_folder_poster(entity, kind, files, relative, mtime):
            if cached_ids is not None:
                cached_ids.add(entity.id)
            return
        if unchanged or (entity.poster_file and owner != files.source_id):
            return
        covers.delete_cover(kind, entity.id)
        if cached_ids is not None:
            cached_ids.discard(entity.id)
        entity.poster_file = entity.poster_mtime = entity.poster_color = entity.poster_source_id = None
        entity.poster_version += 1

    # ------------------------------------------------------------------- books
    def _process(
        self, library: Library, files: LibraryFiles, directory: str, name: str, siblings: list[str],
        collection: Collection | None, books: dict[str, Book], present: set[str], deep: bool = False,
    ) -> Book | None:
        relative = f"{directory}/{name}" if directory else name
        stat = files.stat(relative)
        path_hash = _hash(relative, files.source_id)
        sidecar = self._sidecar(directory, name, siblings)
        sidecar_mtime = files.stat(sidecar).st_mtime if sidecar else None
        collection_id = collection.id if collection else None
        edition_language = version_language(directory)
        book = books.get(path_hash)

        if (
            not deep and book is not None and not book.missing and book.file_size == stat.st_size
            and _same_time(book.file_mtime, stat.st_mtime)
        ):
            book.collection_id = collection_id
            book.version_language = edition_language
            if not _same_time(book.sidecar_mtime, sidecar_mtime):
                with files.file(relative, stat) as full:
                    self._apply_cover(book, full, sidecar, None, files)
            return book

        with files.file(relative, stat) as full:
            is_new = book is None
            digest = content_hash(full, stat.st_size)
            try:
                meta = formats.read_metadata(full, _extension(name))
            except (FormatError, OSError) as exc:
                logger.warning("Metadata unavailable for %s: %s", relative, exc)
                meta = BookMetadata()
            series_index, series_index_end = self._series_range(
                library, collection, name, meta,
            )
            if book is None:
                content_candidates = [
                    candidate for key, candidate in books.items()
                    if key not in present and candidate.content_hash == digest
                    and candidate.file_size == stat.st_size
                ]
                active_candidates = [candidate for candidate in content_candidates if not candidate.missing]
                book = next(iter(active_candidates or content_candidates), None)
                if book is None:
                    archived = list(self.db.scalars(
                        select(Book).join(Library).where(
                            Library.deleted_at.is_not(None),
                            Book.missing.is_(True),
                            Book.content_hash == digest,
                            Book.file_size == stat.st_size,
                        ).limit(2)
                    ))
                    if len(archived) == 1:
                        book = archived[0]
                if book is None and collection_id is not None and series_index is not None:
                    candidates = []
                    for key, candidate in books.items():
                        if (
                            key in present
                            or candidate.collection_id != collection_id
                            or candidate.version_language != edition_language
                            or candidate.format != _extension(name)
                        ):
                            continue
                        candidate_range = (candidate.series_index, candidate.series_index_end)
                        if candidate.series_index is None:
                            candidate_range = self._filename_series_range(
                                library, collection is not None, candidate.filename,
                            )
                        if candidate_range == (series_index, series_index_end):
                            candidates.append(candidate)
                    active_candidates = [candidate for candidate in candidates if not candidate.missing]
                    preferred = active_candidates or candidates
                    if len(preferred) == 1:
                        book = preferred[0]
                if book is not None:
                    books.pop(book.path_hash, None)
                    is_new = False
                    if book.content_hash != digest:
                        previews.purge(book.id)
                else:
                    book = Book(library_id=library.id, source_id=files.source_id, title=name, sort_title="", search_text="")
                    self.db.add(book)
                books[path_hash] = book
            else:
                previews.purge(book.id)

            book.library = library
            book.source_id = files.source_id
            book.relative_path = relative
            book.path_hash = path_hash
            book.filename = _nfc(name)[:512]
            book.format = _extension(name)
            book.file_size = stat.st_size
            book.file_mtime = stat.st_mtime
            book.content_hash = digest
            book.collection_id = collection_id
            book.version_language = edition_language
            book.missing = False
            book.scanned_at = utcnow()
            self.db.flush()
            if not book.metadata_locked:
                authors, tags = self._apply_metadata(book, meta, library, collection, name)
                self._link(book, authors, tags)
            self._apply_cover(book, full, sidecar, meta, files)
            if is_new:
                self.status.added += 1
            else:
                self.status.updated += 1
            return book

    @staticmethod
    def _sidecar(directory: str, name: str, siblings: list[str]) -> str | None:
        stem = name.rsplit(".", 1)[0].lower()
        for sibling in siblings:
            if sibling.lower().endswith(IMAGE_EXTENSIONS) and sibling.rsplit(".", 1)[0].lower() == stem:
                return f"{directory}/{sibling}" if directory else sibling
        return None

    @staticmethod
    def _filename_series_range(
        library: Library, in_collection: bool, name: str,
    ) -> tuple[float | None, float | None]:
        stem = _nfc(name.rsplit(".", 1)[0])
        if library.kind == "comics":
            return parse_series_range(stem, allow_trailing=True)
        return parse_series_range(stem) if in_collection else (None, None)

    def _series_range(
        self, library: Library, collection: Collection | None, name: str, meta: BookMetadata,
    ) -> tuple[float | None, float | None]:
        index, index_end = self._filename_series_range(
            library, collection is not None, name,
        )
        if meta.series_index is not None and meta.series_index != index:
            return meta.series_index, None
        return index, index_end

    def _restore_existing_replacements(
        self, library: Library, books: dict[str, Book], present: set[str],
    ) -> None:
        groups: dict[tuple[int, str, str, float, float | None], list[Book]] = {}
        for book in books.values():
            if book.collection_id is None:
                continue
            series_range = (book.series_index, book.series_index_end)
            if book.series_index is None:
                series_range = self._filename_series_range(
                    library, True, book.filename,
                )
            series_index, series_index_end = series_range
            if series_index is None:
                continue
            key = (
                book.collection_id, book.version_language, book.format,
                series_index, series_index_end,
            )
            groups.setdefault(key, []).append(book)

        for group in groups.values():
            active = [
                book for book in group
                if not book.missing and book.path_hash in present
            ]
            missing = [
                book for book in group
                if book.missing and book.path_hash not in present
            ]
            if len(active) != 1 or len(missing) != 1:
                continue
            current, previous = active[0], missing[0]
            if previous.added_at < current.added_at:
                current.added_at = previous.added_at
            existing_users = set(self.db.scalars(
                select(UserBookState.user_id).where(UserBookState.book_id == current.id)
            ))
            states = self.db.scalars(
                select(UserBookState).where(UserBookState.book_id == previous.id)
            )
            for state in states:
                if state.user_id in existing_users:
                    continue
                self.db.add(UserBookState(
                    user_id=state.user_id,
                    book_id=current.id,
                    status=state.status,
                    is_favorite=state.is_favorite,
                    hidden_from_reading=state.hidden_from_reading,
                    reading_page=state.reading_page,
                    reading_total=state.reading_total,
                    bookmarks=list(state.bookmarks) if state.bookmarks is not None else None,
                    reading_mode=state.reading_mode,
                    reader_font_family=state.reader_font_family,
                    downloaded_at=state.downloaded_at,
                    read_at=state.read_at,
                    started_at=state.started_at,
                    updated_at=state.updated_at,
                ))

    def _apply_metadata(
        self, book: Book, meta: BookMetadata, library: Library,
        collection: Collection | None, name: str,
    ) -> tuple[list[str], list[str]]:
        stem = _nfc(name.rsplit(".", 1)[0])
        subtitle = publisher = year = None
        index, index_end = self._series_range(library, collection, name, meta)
        if library.kind == "comics":
            parsed = parse_comic_filename(stem)
            fallback_title, fallback_authors = parsed["title"], parsed["authors"]
            subtitle, publisher, year = parsed["subtitle"], parsed["publisher"], parsed["year"]
        else:
            fallback_title, author = split_title_author(stem)
            fallback_authors = [author] if author else []

        authors = meta.authors or fallback_authors
        if not authors and collection:
            authors = (collection.authors if library.kind == "comics" else None) or (
                [collection.author_hint] if collection.author_hint else []
            )
        title = clean(meta.title) or fallback_title or stem
        subtitle = clean(meta.subtitle) or subtitle
        publisher = meta.publisher or publisher
        book.title = title[:512]
        book.sort_title = sort_key(title)[:512]
        book.subtitle = subtitle[:255] if subtitle else None
        book.description = meta.description
        book.publisher = publisher[:255] if publisher else None
        book.language = meta.language
        book.published = meta.published or year
        book.isbn = meta.isbn
        book.series_name = meta.series_name
        book.series_index = index
        book.series_index_end = index_end
        book.page_count = meta.page_count
        book.contributors = meta.contributors or None
        book.author_sort = person_sort_key(authors[0]) if authors else ""
        book.search_text = normalize(
            " ".join(
                filter(None, [title, book.subtitle, *authors, collection.name if collection else None,
                              meta.series_name, book.publisher, *meta.tags, stem])
            )
        )[:60000]
        return authors, meta.tags

    def _link(self, book: Book, authors: list[str], tags: list[str]) -> None:
        self.linker.link(book, authors, tags)

    def _apply_cover(self, book: Book, full: Path, sidecar: str | None, meta: BookMetadata | None, files: LibraryFiles) -> None:
        color = source = None
        if sidecar and files.stat(sidecar).st_size <= MAX_SIDECAR_BYTES:
            color = covers.store_cover("books", book.id, files.read_bytes(sidecar, MAX_SIDECAR_BYTES))
            source = "sidecar" if color else None
        if color is None:
            if meta is None:
                try:
                    meta = formats.read_metadata(full, book.format)
                except (FormatError, OSError):
                    meta = BookMetadata()
            if meta.cover:
                color = covers.store_cover("books", book.id, meta.cover)
                source = "embedded" if color else None
        if color is None:
            covers.delete_cover("books", book.id)
        book.cover_color, book.cover_source = color, source
        book.sidecar_mtime = files.stat(sidecar).st_mtime if sidecar else None
        book.cover_version += 1

    # ------------------------------------------------------------------ totals
    def _delete_orphans(self) -> None:
        self.db.execute(delete(Author).where(~Author.id.in_(select(book_authors.c.author_id))))
        self.db.execute(delete(Tag).where(~Tag.id.in_(select(book_tags.c.tag_id))))
        self.db.commit()
        self.linker.clear()


class ScanManager:
    """Runs one scan at a time in a background thread and exposes its progress."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._paused = False
        self.status = ScanStatus()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, library_id: int | None = None, deep: bool = False) -> bool:
        with self._lock:
            if self.running or self._paused:
                return False
            self._stop.clear()
            self._thread = threading.Thread(
                target=self.run, args=(library_id, deep), name="naiteca-scan", daemon=True,
            )
            self._thread.start()
            return True

    def run(self, library_id: int | None = None, deep: bool = False) -> ScanStatus:
        from app import db as database

        self._stop.clear()
        self.status = ScanStatus(state="running", started_at=utcnow())
        logger.info("Scan started: library_id=%s deep=%s", library_id, deep)
        session = database.SessionLocal()
        try:
            LibraryScanner(session, get_settings().data_dir, self.status, self._stop).run(library_id, deep)
        except Exception as exc:
            session.rollback()
            logger.exception("Scan failed")
            self.status.error(f"Error general: {exc}")
        finally:
            session.close()
            self.status.state = "idle"
            self.status.library = None
            self.status.finished_at = utcnow()
            logger.info(
                "Scan finished: library_id=%s processed=%s total=%s added=%s updated=%s removed=%s errors_recorded=%s",
                library_id, self.status.processed, self.status.total, self.status.added, self.status.updated,
                self.status.removed, len(self.status.errors),
            )
        return self.status

    def stop(self) -> None:
        self._stop.set()

    @contextmanager
    def paused(self) -> Iterator[bool]:
        """Keep new scans from starting; yields False (and pauses nothing) while one is running."""
        with self._lock:
            idle = not self.running and not self._paused
            if idle:
                self._paused = True
        try:
            yield idle
        finally:
            if idle:
                with self._lock:
                    self._paused = False


scan_manager = ScanManager()
