"""Administration: users, libraries, scans, statistics, backups, metadata and covers."""

import hashlib
import logging
import uuid

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from app import formats
from app.deps import AdminUser, DbSession
from app.models import Author, Book, BookCover, Collection, CollectionPoster, Library, LibrarySource, User, UserCollectionState, user_libraries, utcnow
from app.routers.common import read_image
from app.routers.libraries import library_out, oneshot_counts
from app.routers.me import ensure_unique_email
from app.schemas import (
    AdminUserOut,
    BackupFile,
    BackupRestore,
    BackupRestoreOut,
    BookMetadataUpdate,
    CollectionMetadataUpdate,
    CoverModeUpdate,
    LibraryAdminOut,
    LibrarySourceCheckOut,
    LibrarySourceConnection,
    LibrarySourceOut,
    LibrarySourceSave,
    LibraryUpdate,
    MetadataCandidate,
    PasswordReset,
    ScanRequest,
    ScanStatusOut,
    StatsOut,
    UserCreate,
    UserUpdate,
)
from app.security import hash_password
from app.services import backups, covers, mangadex, nas, previews
from app.services.scanner import Linker, refresh_counts, scan_manager
from app.services.text import normalize, person_sort_key, slugify, sort_key

logger = logging.getLogger("naiteca.admin")
router = APIRouter(prefix="/admin", tags=["admin"])


# ----------------------------------------------------------------------- users
def _user(db, user_id: int) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Usuario no encontrado.")
    return user


def _other_admins(db, user_id: int) -> int:
    return db.scalar(
        select(func.count()).select_from(User).where(
            User.is_admin.is_(True), User.is_active.is_(True), User.id != user_id
        )
    ) or 0


def _set_library_access(db, user: User, restrict: bool, library_ids: list[int] | None) -> None:
    if library_ids is not None:
        wanted = set(library_ids)
        libraries = list(db.scalars(select(Library).where(
            Library.id.in_(wanted), Library.deleted_at.is_(None),
        ))) if wanted else []
        if len(libraries) != len(wanted):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Alguna de las bibliotecas elegidas no existe.")
        user.allowed_libraries = libraries
    user.restrict_libraries = restrict
    if restrict and not user.allowed_libraries:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Elige al menos una biblioteca.")


@router.get("/users", response_model=list[AdminUserOut])
def list_users(admin: AdminUser, db: DbSession) -> list[User]:
    return list(db.scalars(select(User).order_by(User.display_name)))


@router.post("/users", response_model=AdminUserOut, status_code=status.HTTP_201_CREATED)
def create_user(payload: UserCreate, admin: AdminUser, db: DbSession) -> User:
    if db.scalar(select(User.id).where(User.username == payload.username)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Ese nombre de usuario ya existe.")
    email = payload.email.lower() if payload.email else None
    ensure_unique_email(db, email, None)
    user = User(
        username=payload.username,
        display_name=payload.display_name,
        email=email,
        password_hash=hash_password(payload.password),
        is_admin=payload.is_admin,
        can_download=payload.can_download,
        must_change_password=payload.must_change_password,
    )
    _set_library_access(db, user, payload.restrict_libraries, payload.library_ids)
    db.add(user)
    db.commit()
    return user


@router.patch("/users/{user_id}", response_model=AdminUserOut)
def update_user(user_id: int, payload: UserUpdate, admin: AdminUser, db: DbSession) -> User:
    user = _user(db, user_id)
    changes = {key: value for key, value in payload.model_dump(exclude_unset=True).items()
               if value is not None or key == "email"}
    demoted = changes.get("is_admin") is False or changes.get("is_active") is False
    if demoted and user.is_admin and _other_admins(db, user.id) == 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Debe quedar al menos un administrador activo.")
    if "username" in changes and changes["username"] != user.username:
        if db.scalar(select(User.id).where(User.username == changes["username"])):
            raise HTTPException(status.HTTP_409_CONFLICT, "Ese nombre de usuario ya existe.")
    if "email" in changes:
        changes["email"] = changes["email"].lower() if changes["email"] else None
        ensure_unique_email(db, changes["email"], user.id)
    if changes.get("is_active") is False:
        user.token_version += 1
    if "restrict_libraries" in changes or "library_ids" in changes:
        _set_library_access(
            db, user, changes.pop("restrict_libraries", user.restrict_libraries), changes.pop("library_ids", None)
        )
    for key, value in changes.items():
        setattr(user, key, value)
    db.commit()
    return user


@router.post("/users/{user_id}/password", response_model=AdminUserOut)
def reset_password(user_id: int, payload: PasswordReset, admin: AdminUser, db: DbSession) -> User:
    user = _user(db, user_id)
    user.password_hash = hash_password(payload.new_password)
    user.must_change_password = payload.must_change_password
    user.token_version += 1
    db.commit()
    return user


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(user_id: int, admin: AdminUser, db: DbSession) -> Response:
    user = _user(db, user_id)
    if user.id == admin.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No puedes eliminar tu propia cuenta.")
    if user.is_admin and _other_admins(db, user.id) == 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Debe quedar al menos un administrador activo.")
    db.delete(user)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------------- libraries
def _source(db, source_id: int) -> LibrarySource:
    source = db.get(LibrarySource, source_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Carpeta del NAS no encontrada.")
    return source


def _source_out(source: LibrarySource) -> dict:
    library = source.library
    return {
        "id": source.id, "library_id": library.id, "name": library.name, "kind": library.kind,
        "url": source.url, "username": source.username,
        "has_password": bool(source.password_encrypted), "available": source.available,
        "error": source.error, "book_count": source.book_count,
        "collection_count": source.collection_count, "last_scanned_at": source.last_scanned_at,
    }


def _source_password(payload: LibrarySourceConnection, source: LibrarySource | None) -> str:
    if payload.password is not None:
        return payload.password.get_secret_value()
    return nas.decrypt_password(source.password_encrypted) if source else ""


def _check_source(payload: LibrarySourceConnection, saved: LibrarySource | None = None) -> dict:
    try:
        with nas.SMBClient(payload.url, payload.username, _source_password(payload, saved)) as source:
            entries = source.entries()
            return {
                "url": source.location.url,
                "folders": [entry.name for entry in entries if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False)][:100],
                "book_files": sum(
                    1 for entry in entries if entry.is_file(follow_symlinks=False)
                    and entry.name.rsplit(".", 1)[-1].lower() in formats.FORMATS
                ),
            }
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except nas.NASUnavailable as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


def _move_source(db, source: LibrarySource, target: Library) -> list[tuple[str, int]]:
    previous = source.library
    books = list(db.scalars(select(Book).where(Book.source_id == source.id)))
    grouped: dict[int, Collection] = {book.collection_id: book.collection for book in books if book.collection_id is not None}
    replacements: dict[int, Collection] = {}
    for collection_id, collection in grouped.items():
        destination = db.scalar(select(Collection).where(
            Collection.library_id == target.id, Collection.folder_hash == collection.folder_hash,
        ))
        shared = db.scalar(select(Book.id).where(
            Book.collection_id == collection.id,
            (Book.source_id != source.id) | Book.source_id.is_(None),
        ).limit(1))
        if destination is None and shared is None:
            collection.library = target
            destination = collection
        elif destination is None:
            excluded = {
                "id", "library_id", "poster_file", "poster_source_id", "poster_mtime", "poster_color",
                "poster_version", "custom_poster_color", "book_count", "missing", "created_at", "updated_at",
            }
            destination = Collection(library=target, **{
                column.name: getattr(collection, column.name)
                for column in Collection.__table__.columns if column.name not in excluded
            })
            db.add(destination)
            db.flush()
        if destination.id != collection.id:
            for state in db.scalars(select(UserCollectionState).where(UserCollectionState.collection_id == collection.id)):
                if db.get(UserCollectionState, (state.user_id, destination.id)) is None:
                    db.add(UserCollectionState(
                        user_id=state.user_id,
                        collection_id=destination.id,
                        reading_mode=state.reading_mode,
                        preferred_language=state.preferred_language,
                    ))
        replacements[collection_id] = destination
    for book in books:
        book.library = target
        if book.collection_id is not None:
            book.collection = replacements[book.collection_id]
    source.library = target
    db.flush()
    posters: list[Library | Collection] = list(db.scalars(select(Collection).where(
        Collection.library_id == previous.id, Collection.poster_source_id == source.id,
    )))
    purges = [("collections", collection.id) for collection in posters]
    if previous.poster_source_id == source.id:
        posters.append(previous)
        purges.append(("libraries", previous.id))
    for entity in posters:
        entity.poster_file = entity.poster_mtime = entity.poster_color = entity.poster_source_id = None
        entity.poster_version += 1
    refresh_counts(db, previous)
    refresh_counts(db, target)
    if previous.read_only and db.scalar(select(LibrarySource.id).where(LibrarySource.library_id == previous.id).limit(1)) is None:
        for collection_id in db.scalars(select(Collection.id).where(Collection.library_id == previous.id)):
            purges.extend([("collections", collection_id), ("custom-collections", collection_id)])
        purges.append(("libraries", previous.id))
        db.delete(previous)
    return purges


def _save_source(db, payload: LibrarySourceSave, source: LibrarySource | None = None) -> LibrarySource:
    library = db.get(Library, payload.library_id) if payload.library_id else source.library if source else None
    if payload.library_id is not None and library is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Biblioteca no encontrada.")
    if library is None and payload.name is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Indica un nombre para la biblioteca nueva.")
    checked = _check_source(payload, source)
    source_key = hashlib.sha256(checked["url"].encode()).hexdigest()
    duplicate = db.scalar(select(LibrarySource).where(LibrarySource.url_hash == source_key))
    if duplicate is not None:
        if (
            source is None and payload.library_id is None
            and duplicate.library.deleted_at is not None
        ):
            source, library = duplicate, duplicate.library
        elif source is None or duplicate.id != source.id:
            raise HTTPException(status.HTTP_409_CONFLICT, "Esta carpeta del NAS ya está añadida.")
    try:
        password = _source_password(payload, source)
        encrypted = nas.encrypt_password(password) if password else None
    except (ValueError, nas.NASUnavailable) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    if library is None:
        slug = base = slugify(payload.name)[:120] or "nas"
        counter = 2
        while db.scalar(select(Library.id).where(Library.slug == slug)):
            slug, counter = f"{base}-{counter}", counter + 1
        library = Library(name=payload.name, slug=slug, folder=f".nas-{uuid.uuid4().hex}")
        db.add(library)
        library.kind = payload.kind
        db.flush()
    elif payload.library_id is None and library.read_only and payload.name is not None:
        library.name, library.kind = payload.name, payload.kind
    if source is None:
        source = LibrarySource(library=library)
        db.add(source)
    source.url = checked["url"]
    source.url_hash = source_key
    source.username = payload.username
    source.password_encrypted = encrypted
    source.error = None
    source.available = True
    library.available = True
    library.deleted_at = None
    purges = _move_source(db, source, library) if source.id is not None and source.library_id != library.id else []
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Esta carpeta del NAS ya está añadida.") from exc
    for kind, entity_id in purges:
        covers.delete_cover(kind, entity_id)
    return source


@router.get("/library-sources", response_model=list[LibrarySourceOut])
def list_library_sources(admin: AdminUser, db: DbSession, response: Response) -> list[dict]:
    response.headers["Cache-Control"] = "private, no-store"
    return [
        _source_out(source) for source in db.scalars(
            select(LibrarySource).join(Library, LibrarySource.library_id == Library.id)
            .where(Library.deleted_at.is_(None))
            .order_by(Library.sort_order, Library.name, LibrarySource.id)
        )
    ]


@router.post("/library-sources/check", response_model=LibrarySourceCheckOut)
def check_library_source(
    payload: LibrarySourceConnection, admin: AdminUser, db: DbSession,
    source_id: int | None = Query(default=None, ge=1),
) -> dict:
    return _check_source(payload, _source(db, source_id) if source_id is not None else None)


@router.post("/library-sources", response_model=LibrarySourceOut, status_code=status.HTTP_201_CREATED)
def create_library_source(payload: LibrarySourceSave, admin: AdminUser, db: DbSession) -> dict:
    with scan_manager.paused() as idle:
        if not idle:
            raise HTTPException(status.HTTP_409_CONFLICT, "Espera a que termine el escaneo o la operación en curso.")
        source = _save_source(db, payload)
        result = _source_out(source)
    scan_manager.start(source.library_id)
    return result


@router.patch("/library-sources/{source_id}", response_model=LibrarySourceOut)
def update_library_source(source_id: int, payload: LibrarySourceSave, admin: AdminUser, db: DbSession) -> dict:
    with scan_manager.paused() as idle:
        if not idle:
            raise HTTPException(status.HTTP_409_CONFLICT, "Espera a que termine el escaneo o la operación en curso.")
        source = _source(db, source_id)
        previous_kind, previous_url = source.library.kind, source.url
        source = _save_source(db, payload, source)
        deep = source.library.kind != previous_kind or source.url != previous_url
        result = _source_out(source)
    scan_manager.start(source.library_id, deep=deep)
    return result


@router.delete("/library-sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_library_source(source_id: int, admin: AdminUser, db: DbSession) -> Response:
    with scan_manager.paused() as idle:
        if not idle:
            raise HTTPException(status.HTTP_409_CONFLICT, "Espera a que termine el escaneo o la operación en curso.")
        source = _source(db, source_id)
        library = source.library
        books = list(db.scalars(select(Book.id).where(Book.source_id == source.id)))
        posters = list(db.scalars(select(Collection).where(Collection.poster_source_id == source.id)))
        cached_posters = [("collections", collection.id) for collection in posters]
        if library.poster_source_id == source.id:
            posters.append(library)
            cached_posters.append(("libraries", library.id))
        for entity in posters:
            entity.poster_file = entity.poster_mtime = entity.poster_color = entity.poster_source_id = None
            entity.poster_version += 1
        db.delete(source)
        db.flush()
        refresh_counts(db, library)
        remaining = db.scalar(select(LibrarySource.id).where(LibrarySource.library_id == library.id).limit(1))
        if library.read_only and remaining is None:
            db.delete(library)
        db.commit()
        for book_id in books:
            previews.purge(book_id)
            covers.delete_cover("books", book_id)
            covers.delete_cover("custom", book_id)
        for kind, entity_id in cached_posters:
            covers.delete_cover(kind, entity_id)
    if not library.read_only or remaining is not None:
        scan_manager.start(library.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/libraries", response_model=list[LibraryAdminOut])
def list_libraries(admin: AdminUser, db: DbSession) -> list[dict]:
    libraries = list(db.scalars(select(Library).where(
        Library.deleted_at.is_(None),
    ).order_by(Library.sort_order, Library.name)))
    counts = oneshot_counts(db, admin, [library.id for library in libraries])
    return [library_out(library, counts.get(library.id, 0)) for library in libraries]


@router.delete("/libraries/{library_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_library(library_id: int, admin: AdminUser, db: DbSession) -> Response:
    with scan_manager.paused() as idle:
        if not idle:
            raise HTTPException(status.HTTP_409_CONFLICT, "Espera a que termine el escaneo o la operación en curso.")
        library = db.scalar(select(Library).where(
            Library.id == library_id, Library.deleted_at.is_(None),
        ))
        if library is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Biblioteca no encontrada.")
        db.execute(delete(user_libraries).where(user_libraries.c.library_id == library.id))
        db.execute(update(Book).where(Book.library_id == library.id).values(missing=True))
        db.execute(update(Collection).where(Collection.library_id == library.id).values(missing=True))
        library.available = False
        library.deleted_at = utcnow()
        library.book_count = library.collection_count = 0
        db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/libraries/{library_id}", response_model=LibraryAdminOut)
def update_library(library_id: int, payload: LibraryUpdate, admin: AdminUser, db: DbSession) -> dict:
    library = db.scalar(select(Library).where(
        Library.id == library_id, Library.deleted_at.is_(None),
    ))
    if library is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Biblioteca no encontrada.")
    changes = payload.model_dump(exclude_unset=True)
    for key, value in changes.items():
        if value is not None or key == "description":
            setattr(library, key, value)
    db.commit()
    return library_out(library, oneshot_counts(db, admin, [library.id]).get(library.id, 0))


@router.get("/scan", response_model=ScanStatusOut)
def scan_status(admin: AdminUser) -> dict:
    return vars(scan_manager.status)


@router.post("/scan", response_model=ScanStatusOut, status_code=status.HTTP_202_ACCEPTED)
def start_scan(payload: ScanRequest, admin: AdminUser) -> dict:
    if not scan_manager.start(payload.library_id, payload.deep):
        raise HTTPException(status.HTTP_409_CONFLICT, "Ya hay un escaneo en curso.")
    return vars(scan_manager.status)


# ------------------------------------------------------------------ statistics
@router.get("/stats", response_model=StatsOut)
def stats(admin: AdminUser, db: DbSession) -> dict:
    active = (Book.missing.is_(False), Library.deleted_at.is_(None))
    per_library = {
        library_id: (count, size or 0)
        for library_id, count, size in db.execute(
            select(Book.library_id, func.count(), func.sum(Book.file_size))
            .join(Library, Library.id == Book.library_id)
            .where(*active).group_by(Book.library_id)
        )
    }
    libraries = [
        {
            "id": library.id,
            "name": library.name,
            "kind": library.kind,
            "books": per_library.get(library.id, (0, 0))[0],
            "collections": library.collection_count,
            "size_bytes": int(per_library.get(library.id, (0, 0))[1]),
        }
        for library in db.scalars(select(Library).where(
            Library.deleted_at.is_(None),
        ).order_by(Library.sort_order, Library.name))
    ]
    format_rows = db.execute(
        select(Book.format, func.count(), func.sum(Book.file_size))
        .join(Library, Library.id == Book.library_id)
        .where(*active).group_by(Book.format).order_by(func.count().desc())
    ).all()
    return {
        "libraries": libraries,
        "formats": [
            {
                "format": fmt,
                "label": formats.FORMATS[fmt].label if fmt in formats.FORMATS else fmt.upper(),
                "count": count,
                "size_bytes": int(size or 0),
            }
            for fmt, count, size in format_rows
        ],
        "totals": {
            "books": sum(item["books"] for item in libraries),
            "collections": db.scalar(
                select(func.count()).select_from(Collection)
                .join(Library, Library.id == Collection.library_id)
                .where(Collection.missing.is_(False), Library.deleted_at.is_(None))
            ) or 0,
            "authors": db.scalar(select(func.count()).select_from(Author)) or 0,
            "size_bytes": sum(item["size_bytes"] for item in libraries),
            "users": db.scalar(select(func.count()).select_from(User)) or 0,
            "missing": db.scalar(
                select(func.count()).select_from(Book)
                .join(Library, Library.id == Book.library_id)
                .where(Book.missing.is_(True), Library.deleted_at.is_(None))
            ) or 0,
        },
    }


# --------------------------------------------------------------------- backups
@router.get("/backups", response_model=list[BackupFile])
def list_backups(admin: AdminUser) -> list[dict]:
    return backups.list_backups()


@router.post("/backups", response_model=BackupFile, status_code=status.HTTP_201_CREATED)
def create_backup(admin: AdminUser) -> dict:
    try:
        return backups.create_backup()
    except backups.BackupError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.get("/backups/{tier}/{name}")
def download_backup(tier: str, name: str, admin: AdminUser) -> FileResponse:
    try:
        path = backups.backup_file(tier, name)
    except FileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Copia no encontrada.") from exc
    return FileResponse(path, media_type="application/gzip", filename=path.name)


@router.post("/backups/{tier}/{name}/restore", response_model=BackupRestoreOut)
def restore_backup(tier: str, name: str, payload: BackupRestore, admin: AdminUser, db: DbSession) -> dict:
    """Replace the complete MySQL database. Every session is closed afterwards, this one included.

    A safety dump (`naiteca_prerestore_*`) is taken first and restored if anything fails.
    Local book and comic files are deliberately not part of this operation.
    """
    try:
        path = backups.backup_file(tier, name)
    except FileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Copia no encontrada.") from exc
    if payload.confirm != name:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Para confirmar, escribe en «confirm» el nombre exacto de la copia."
        )
    username = admin.username
    db.close()  # an open transaction of this request would block the DROP TABLE of the restore
    try:
        result = backups.restore_backup(tier, path)
    except backups.BackupError as exc:
        logger.warning("Restore of %s requested by %s was not applied: %s", name, username, exc)
        raise HTTPException(exc.status, str(exc)) from exc
    logger.warning("Backup restored from %s by %s", name, username)
    return result


# -------------------------------------------------------------------- metadata
@router.patch("/books/{book_id}", status_code=status.HTTP_204_NO_CONTENT)
def edit_book(book_id: int, payload: BookMetadataUpdate, admin: AdminUser, db: DbSession) -> Response:
    book = db.get(Book, book_id)
    if book is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Libro no encontrado.")
    changes = payload.model_dump(exclude_unset=True)
    start = changes.get("series_index", book.series_index)
    end = changes.get("series_index_end", book.series_index_end)
    if end is not None and (start is None or end <= start):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "El final del rango debe ser mayor que el número inicial."
        )
    authors = changes.pop("authors", None)
    tags = changes.pop("tags", None)
    if changes.get("title") is None:
        changes.pop("title", None)
    for key, value in changes.items():
        setattr(book, key, value)
    book.sort_title = sort_key(book.title)[:512]
    current_authors = [author.name for author in book.authors] if authors is None else authors
    current_tags = [tag.name for tag in book.tags] if tags is None else tags
    book.author_sort = person_sort_key(current_authors[0]) if current_authors else ""
    book.search_text = normalize(
        " ".join(filter(None, [book.title, book.subtitle, *current_authors,
                               book.collection.name if book.collection else None,
                               book.series_name, book.publisher, *current_tags, book.filename]))
    )[:60000]
    book.metadata_locked = True
    try:
        Linker(db).link(book, current_authors, current_tags)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No se pudieron guardar los metadatos.") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/books/{book_id}/lock", status_code=status.HTTP_204_NO_CONTENT)
def unlock_book(book_id: int, admin: AdminUser, db: DbSession) -> Response:
    book = db.get(Book, book_id)
    if book is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Libro no encontrado.")
    book.metadata_locked = False
    book.file_mtime = 0
    cache_owner = book.source or book.library
    if cache_owner.dir_mtimes:
        # force the next scan to re-read this book's folder instead of trusting the mtime cache
        directory = book.relative_path.rsplit("/", 1)[0] if "/" in book.relative_path else ""
        cache_owner.dir_mtimes = {
            key: value for key, value in cache_owner.dir_mtimes.items() if key != directory
        }
    db.commit()
    scan_manager.start(book.library_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _unique_names(names: list[str] | None) -> list[str] | None:
    unique: dict[str, str] = {}
    for name in names or []:
        unique.setdefault(name.casefold(), name)
    return list(unique.values()) or None


@router.patch("/collections/{collection_id}", status_code=status.HTTP_204_NO_CONTENT)
def edit_collection(
    collection_id: int, payload: CollectionMetadataUpdate, admin: AdminUser, db: DbSession,
) -> Response:
    collection = _collection(db, collection_id)
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("name") is None:
        changes.pop("name", None)
    else:
        collection.sort_name = sort_key(changes["name"])[:255]
    for key in ("authors", "genres"):
        if key in changes:
            changes[key] = _unique_names(changes[key])
    if changes.get("language"):
        changes["language"] = changes["language"].lower()
    for key, value in changes.items():
        setattr(collection, key, value)
    if "authors" in changes and collection.authors and collection.library.kind == "comics":
        linker = Linker(db)
        books = db.scalars(select(Book).where(
            Book.collection_id == collection.id,
            Book.metadata_locked.is_(False),
        ))
        for book in books:
            if book.authors:
                continue
            authors = list(collection.authors)
            tags = [tag.name for tag in book.tags]
            book.author_sort = person_sort_key(authors[0])
            book.search_text = normalize(" ".join(filter(None, [
                book.title, book.subtitle, *authors, collection.name,
                book.series_name, book.publisher, *tags, book.filename,
            ])))[:60000]
            linker.link(book, authors, tags)
    collection.search_text = normalize(
        " ".join(filter(None, [
            collection.name, collection.author_hint, *(collection.authors or []),
            *(collection.genres or []),
        ]))
    )[:1024]
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/collections/{collection_id}/metadata-search", response_model=list[MetadataCandidate])
def search_collection_metadata(
    collection_id: int, admin: AdminUser, db: DbSession, q: str | None = Query(default=None, max_length=200),
) -> list[dict]:
    collection = _collection(db, collection_id)
    query = (q or "").strip() or collection.name
    try:
        return mangadex.search(query)
    except mangadex.MetadataError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


# ---------------------------------------------------------------------- covers
MAX_COVER_BYTES = 20 * 1024 * 1024


def _book(db, book_id: int) -> Book:
    book = db.get(Book, book_id)
    if book is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Libro no encontrado.")
    return book


def _collection(db, collection_id: int) -> Collection:
    collection = db.get(Collection, collection_id)
    if collection is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Colección no encontrada.")
    return collection


def _normalized(data: bytes) -> bytes:
    image = covers.normalize_upload(data)
    if image is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "El archivo no es una imagen JPG, PNG o WebP válida."
        )
    return image


def _store_cover(db, book_id: int, data: bytes) -> None:
    book = _book(db, book_id)
    image = _normalized(data)
    color = covers.store_cover("custom", book.id, image)
    cover = db.get(BookCover, book.id)
    if cover is None:
        db.add(BookCover(book_id=book.id, data=image))
    else:
        cover.data = image
    book.custom_cover_color = color
    book.cover_version += 1
    db.commit()


def _store_poster(db, collection_id: int, data: bytes) -> None:
    collection = _collection(db, collection_id)
    image = _normalized(data)
    color = covers.store_cover("custom-collections", collection.id, image)
    poster = db.get(CollectionPoster, collection.id)
    if poster is None:
        db.add(CollectionPoster(collection_id=collection.id, data=image))
    else:
        poster.data = image
    collection.custom_poster_color = color
    collection.poster_version += 1
    db.commit()


# Decoding and resizing are CPU-bound: uploads run them off the event loop.
@router.put("/books/{book_id}/cover", status_code=status.HTTP_204_NO_CONTENT)
async def upload_cover(book_id: int, request: Request, admin: AdminUser, db: DbSession) -> Response:
    await run_in_threadpool(_store_cover, db, book_id, await read_image(request, MAX_COVER_BYTES))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/books/{book_id}/cover", status_code=status.HTTP_204_NO_CONTENT)
def remove_cover(book_id: int, admin: AdminUser, db: DbSession) -> Response:
    book = _book(db, book_id)
    if book.custom_cover_color is not None:
        db.execute(delete(BookCover).where(BookCover.book_id == book.id))
        book.custom_cover_color = None
        book.cover_version += 1
        db.commit()
        covers.delete_cover("custom", book.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/books/{book_id}/cover-mode", status_code=status.HTTP_204_NO_CONTENT)
def set_book_cover_mode(book_id: int, payload: CoverModeUpdate, admin: AdminUser, db: DbSession) -> Response:
    _book(db, book_id).cover_mode = payload.mode
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/collections/{collection_id}/cover-mode", status_code=status.HTTP_204_NO_CONTENT)
def set_collection_cover_mode(
    collection_id: int, payload: CoverModeUpdate, admin: AdminUser, db: DbSession,
) -> Response:
    collection = _collection(db, collection_id)
    collection.cover_mode = payload.mode
    # The choice covers every volume; the cover dialog of a book sets exceptions afterwards.
    db.execute(
        update(Book)
        .where(Book.collection_id == collection.id, Book.cover_mode.is_not(None))
        .values(cover_mode=None)
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/collections/{collection_id}/poster", status_code=status.HTTP_204_NO_CONTENT)
async def upload_poster(collection_id: int, request: Request, admin: AdminUser, db: DbSession) -> Response:
    await run_in_threadpool(_store_poster, db, collection_id, await read_image(request, MAX_COVER_BYTES))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/collections/{collection_id}/poster", status_code=status.HTTP_204_NO_CONTENT)
def remove_poster(collection_id: int, admin: AdminUser, db: DbSession) -> Response:
    collection = _collection(db, collection_id)
    if collection.custom_poster_color is not None:
        db.execute(delete(CollectionPoster).where(CollectionPoster.collection_id == collection.id))
        collection.custom_poster_color = None
        collection.poster_version += 1
        db.commit()
        covers.delete_cover("custom-collections", collection.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
