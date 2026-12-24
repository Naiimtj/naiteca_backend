"""Books: listing, detail, covers, downloads, reading, per-user state and deletion."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import Select, select, update
from sqlalchemy.orm import contains_eager

from app import formats
from app.deps import AdminUser, CurrentUser, DbSession
from app.models import Book, BookCover, Library, Shelf, UserBookState, UserCollectionState, shelf_books, utcnow
from app.routers.common import get_state, image_response
from app.schemas import (
    BookDeletion,
    BookDetail,
    BookState,
    BookSummary,
    DeletionProgress,
    DeletionResult,
    Page,
    ReadStatus,
    StateUpdate,
)
from app.services import catalog, covers, nas, previews, trash
from app.services.paths import book_file
from app.services.scanner import scan_manager

router = APIRouter(prefix="/books", tags=["books"])


def filtered_books(
    user: CurrentUser,
    db: DbSession,
    library: str | None = None,
    collection: int | None = None,
    oneshots: bool = False,
    q: str | None = Query(default=None, max_length=200),
    author: int | None = None,
    tag: int | None = None,
    genre: str | None = Query(default=None, max_length=255),
    format: str | None = Query(default=None, max_length=16),
    language: str | None = Query(default=None, max_length=16),
    edition: Literal["es", "en"] | None = None,
    status_filter: ReadStatus | None = Query(default=None, alias="status"),
    favorite: bool | None = None,
    shelf: int | None = None,
    exclude_comic_volumes: bool = False,
) -> Select:
    if shelf is not None:
        allowed = db.scalar(select(Shelf.id).where(Shelf.id == shelf, catalog.shelf_visible(user)))
        if allowed is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Estantería no encontrada.")
    library_id = catalog.get_library(db, user, library).id if library else None
    if collection is not None and edition is None:
        edition = catalog.selected_collection_language(db, user, collection)
    statement = catalog.book_select(
        user,
        library_id=library_id,
        collection_id=collection,
        oneshots=oneshots,
        query=q,
        author_id=author,
        tag_id=tag,
        fmt=format,
        language=language,
        version_language=edition,
        oneshot_languages=(
            catalog.oneshot_collection_languages(db, user, library_id) if oneshots else None
        ),
        read_status=status_filter,
        favorite=favorite,
        shelf_id=shelf,
        exclude_comic_volumes=exclude_comic_volumes,
    )
    if genre:
        statement = statement.where(catalog.book_has_genre(db, genre))
    return statement


FilteredBooks = Annotated[Select, Depends(filtered_books)]


@router.get("", response_model=Page[BookSummary])
def list_books(
    user: CurrentUser,
    db: DbSession,
    statement: FilteredBooks,
    sort: Literal["title", "author", "added", "published", "series"] = "title",
    order: Literal["asc", "desc"] = "asc",
    page: int = Query(default=1, ge=1),
    size: int = Query(default=48, ge=1, le=120),
) -> dict:
    return catalog.paginate_books(db, user, catalog.sort_books(statement, sort, order), page, size)


@router.get("/ids", response_model=list[int])
def list_book_ids(admin: AdminUser, db: DbSession, statement: FilteredBooks) -> list[int]:
    return list(db.scalars(statement.with_only_columns(Book.id).order_by(Book.id)))


def _ensure_idle_scanner() -> None:
    if scan_manager.running:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Hay un escaneo en curso: espera a que termine para eliminar libros."
        )


@router.post("/delete", response_model=DeletionResult)
def delete_books(payload: BookDeletion, admin: AdminUser, db: DbSession) -> dict:
    _ensure_idle_scanner()
    with trash.deletion_slot() as acquired:
        if not acquired:
            raise HTTPException(status.HTTP_409_CONFLICT, "Hay una eliminación en curso: espera a que termine.")
        ids = list(dict.fromkeys(payload.book_ids))
        found = {
            book.id: book
            for book in db.scalars(
                select(Book)
                .join(Library, Library.id == Book.library_id)
                .where(Book.id.in_(ids), Book.missing.is_(False), catalog.visible(admin))
            )
        }
        books = [found[book_id] for book_id in ids if book_id in found]
        trash.begin_deletion(len(books))
        try:
            deleted, failed = trash.trash_books(db, books, on_progress=trash.advance_deletion)
            unknown = [
                {"id": book_id, "title": None, "detail": "Libro no encontrado."} for book_id in ids if book_id not in found
            ]
            return {"deleted": deleted, "failed": failed + unknown}
        finally:
            trash.end_deletion()


@router.get("/delete/status", response_model=DeletionProgress)
def delete_status(admin: AdminUser) -> dict[str, int | bool]:
    return trash.deletion_progress()


@router.get("/{book_id}", response_model=BookDetail)
def book_detail(book_id: int, user: CurrentUser, db: DbSession) -> dict:
    book = catalog.get_book(db, user, book_id)
    state = catalog.states_for(db, user, [book.id]).get(book.id)
    shelves = db.scalars(
        select(shelf_books.c.shelf_id)
        .join(Shelf, Shelf.id == shelf_books.c.shelf_id)
        .where(shelf_books.c.book_id == book.id, Shelf.user_id == user.id)
    ).all()
    neighbors: dict = {"previous": None, "next": None}
    if book.collection_id is not None:
        siblings = db.execute(
            select(Book.id, Book.title, Book.series_index, Book.series_index_end)
            .where(catalog.series_filter(book))
            .order_by(*catalog.series_order())
        ).all()
        ids = [row.id for row in siblings]
        position = ids.index(book.id)
        link = lambda row: {  # noqa: E731
            "id": row.id, "title": row.title,
            "series_index": row.series_index, "series_index_end": row.series_index_end,
        }
        neighbors["previous"] = link(siblings[position - 1]) if position > 0 else None
        neighbors["next"] = link(siblings[position + 1]) if position + 1 < len(siblings) else None
    info = formats.FORMATS.get(book.format)
    collection_mode = (
        db.scalar(
            select(UserCollectionState.reading_mode).where(
                UserCollectionState.user_id == user.id,
                UserCollectionState.collection_id == book.collection_id,
            )
        )
        if book.collection_id is not None
        else None
    )
    return {
        **catalog.book_summary(book, state, catalog.poster_stand_ins(db, [book])),
        "editions": catalog.book_editions(db, book),
        "description": book.description,
        "publisher": book.publisher,
        "language": book.language,
        "published": book.published,
        "isbn": book.isbn,
        "series_name": book.series_name,
        "page_count": book.page_count,
        "contributors": book.contributors or {},
        "tags": [{"id": tag.id, "name": tag.name} for tag in book.tags],
        "filename": book.filename,
        "file_size": book.file_size,
        "format_label": info.label if info else book.format.upper(),
        "preview_kind": formats.preview_kind(book.format),
        "can_download": user.can_download,
        "shelves": list(shelves),
        "neighbors": neighbors,
        "metadata_locked": book.metadata_locked,
        "cover_source": "upload" if book.custom_cover_color is not None else book.cover_source,
        "cover_mode": book.cover_mode,
        "collection_cover_mode": (
            catalog.collection_cover_mode(book.collection, book.library.kind) if book.collection else None
        ),
        "collection_reading_mode": collection_mode,
        "updated_at": book.updated_at,
    }


def _visible_book(db: DbSession, user: CurrentUser, book_id: int, *, for_reader: bool = False) -> Book:
    statement = (
        select(Book)
        .join(Library, Library.id == Book.library_id)
        .where(Book.id == book_id, Book.missing.is_(False), catalog.visible(user))
    )
    if for_reader:
        statement = statement.options(*catalog.READER_OPTIONS, contains_eager(Book.library).load_only(Library.folder))
    book = db.scalar(statement)
    if book is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Libro no encontrado.")
    return book


def _preview_book(db: DbSession, user: CurrentUser, book_id: int) -> Book:
    book = _visible_book(db, user, book_id, for_reader=True)
    library = book.library
    source = book.source
    db.expunge(book)
    db.expunge(library)
    if source is not None:
        db.expunge(source)
    db.rollback()
    return book


@router.get("/{book_id}/cover")
def book_cover(
    book_id: int, request: Request, user: CurrentUser, db: DbSession,
    size: Literal["thumb", "full"] = "thumb",
):
    book = _visible_book(db, user, book_id)
    if book.custom_cover_color is not None:
        path = covers.uploaded_cover(
            "custom", book.id, size,
            lambda: db.scalar(select(BookCover.data).where(BookCover.book_id == book.id)),
        )
        return image_response(path, request, "image/webp")
    if book.cover_source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Este libro no tiene portada.")
    return image_response(covers.cover_path("books", book.id, size), request, "image/webp")


@router.get("/{book_id}/download")
def download_book(book_id: int, user: CurrentUser, db: DbSession) -> FileResponse:
    if not user.can_download:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu cuenta no tiene permiso para descargar libros.")
    book = _visible_book(db, user, book_id)
    try:
        path = book_file(book)
    except nas.NASUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "El archivo ya no está disponible.") from exc
    get_state(db, user, book.id).downloaded_at = utcnow()
    db.commit()
    info = formats.FORMATS.get(book.format)
    return FileResponse(
        path,
        media_type=info.mime if info else "application/octet-stream",
        filename=book.filename,
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, no-store"},
    )


@router.put("/{book_id}/state", response_model=BookState)
def update_state(book_id: int, payload: StateUpdate, user: CurrentUser, db: DbSession) -> dict:
    _visible_book(db, user, book_id)
    state = get_state(db, user, book_id)
    previous_updated_at = state.updated_at
    if payload.status is not None:
        if payload.status == "read" and state.status != "read":
            state.read_at = utcnow()
        elif payload.status != "read":
            state.read_at = None
        if payload.status == "unread":
            state.started_at = None
        elif state.started_at is None:
            state.started_at = utcnow()
        state.status = payload.status
        if payload.status == "reading":
            state.hidden_from_reading = False
    if payload.is_favorite is not None:
        state.is_favorite = payload.is_favorite
    if payload.hidden_from_reading is not None:
        state.hidden_from_reading = payload.hidden_from_reading
    if payload.reading_page is not None or payload.reading_total is not None:
        if (payload.reading_page is None or payload.reading_total is None
                or payload.reading_page > payload.reading_total + 1):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "La página de lectura no es válida.")
        state.reading_page = payload.reading_page
        state.reading_total = payload.reading_total
    if payload.bookmarks is not None:
        state.bookmarks = payload.bookmarks
    if "reading_mode" in payload.model_fields_set:
        state.reading_mode = payload.reading_mode
    if "reader_font_family" in payload.model_fields_set:
        state.reader_font_family = payload.reader_font_family
    visual_only = payload.model_fields_set <= {
        "hidden_from_reading", "reader_font_family"
    }
    if visual_only:
        db.flush()
        db.execute(
            update(UserBookState)
            .where(UserBookState.user_id == user.id, UserBookState.book_id == book_id)
            .values(updated_at=previous_updated_at)
            .execution_options(synchronize_session="fetch")
        )
    else:
        state.updated_at = utcnow()
    db.commit()
    return catalog.state_dict(state)


@router.get("/{book_id}/read")
def read_manifest(book_id: int, user: CurrentUser, db: DbSession) -> dict:
    if not user.can_download:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu cuenta no tiene permiso para leer libros.")
    book = _preview_book(db, user, book_id)
    try:
        manifest = previews.get_manifest(book)
    except previews.PreviewUnavailable as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Lectura no disponible.") from exc
    if manifest["kind"] == "images":
        previews.prefetch_next_chapter(book)
    return {**manifest, "book_id": book.id, "version": previews.fingerprint(book)}


@router.get("/{book_id}/read/pages/{number}")
def read_page(book_id: int, number: int, request: Request, user: CurrentUser, db: DbSession):
    if not user.can_download:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu cuenta no tiene permiso para leer libros.")
    book = _preview_book(db, user, book_id)
    try:
        path = previews.page_image(book, number)
    except previews.PreviewUnavailable as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Página no disponible.") from exc
    return image_response(path, request, "image/jpeg")


@router.get("/{book_id}/read/assets/{index}")
def read_asset(book_id: int, index: int, request: Request, user: CurrentUser, db: DbSession):
    if not user.can_download:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu cuenta no tiene permiso para leer libros.")
    book = _preview_book(db, user, book_id)
    try:
        path = previews.asset_image(book, index)
    except previews.PreviewUnavailable as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Imagen no disponible.") from exc
    return image_response(path, request, "image/webp")


@router.get("/{book_id}/read/fonts/{index}")
def read_font(book_id: int, index: int, request: Request, user: CurrentUser, db: DbSession):
    if not user.can_download:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu cuenta no tiene permiso para leer libros.")
    book = _preview_book(db, user, book_id)
    try:
        path, media_type = previews.font_file(book, index)
    except previews.PreviewUnavailable as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Fuente no disponible.") from exc
    immutable = "v" in request.query_params
    cache = "private, max-age=31536000, immutable" if immutable else "private, max-age=3600"
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": cache})


@router.delete("/{book_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_book(book_id: int, admin: AdminUser, db: DbSession) -> Response:
    _ensure_idle_scanner()
    with trash.deletion_slot() as acquired:
        if not acquired:
            raise HTTPException(status.HTTP_409_CONFLICT, "Hay una eliminación en curso: espera a que termine.")
        book = _visible_book(db, admin, book_id)
        trash.begin_deletion(1)
        try:
            _deleted, failed = trash.trash_books(db, [book], on_progress=trash.advance_deletion)
            if failed:
                raise HTTPException(status.HTTP_409_CONFLICT, failed[0]["detail"])
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        finally:
            trash.end_deletion()