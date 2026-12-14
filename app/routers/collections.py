"""Collections: sub-folders of a library other than ``_oneshots``."""

from itertools import chain
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import joinedload
from starlette.background import BackgroundTask

from app.deps import CurrentUser, DbSession
from app.models import (
    Book,
    Collection,
    CollectionPoster,
    Shelf,
    UserCollectionState,
    shelf_collections,
    utcnow,
)
from app.routers.common import get_state, image_response
from app.schemas import CollectionDetail, CollectionState, CollectionStateUpdate, CollectionSummary, Page
from app.services import catalog, covers, downloads, mangadex, nas

router = APIRouter(prefix="/collections", tags=["collections"])


@router.get("", response_model=Page[CollectionSummary])
def list_collections(
    user: CurrentUser,
    db: DbSession,
    library: str | None = None,
    q: str | None = Query(default=None, max_length=200),
    genre: str | None = Query(default=None, max_length=255),
    sort: Literal["name", "recent"] = "name",
    order: Literal["asc", "desc"] | None = None,
    page: int = Query(default=1, ge=1),
    size: int = Query(default=48, ge=1, le=120),
) -> dict:
    library_id = catalog.get_library(db, user, library).id if library else None
    statement = catalog.collection_select(user, library_id=library_id, query=q)
    if genre:
        statement = statement.where(catalog.collection_has_genre(db, genre))
    total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
    sort_column = catalog.latest_addition() if sort == "recent" else Collection.sort_name
    effective_order = order or ("desc" if sort == "recent" else "asc")
    statement = statement.order_by(
        sort_column.desc() if effective_order == "desc" else sort_column.asc(),
        Collection.id.desc() if effective_order == "desc" else Collection.id.asc(),
    )
    collections = list(
        db.scalars(statement.options(joinedload(Collection.library)).offset((page - 1) * size).limit(size))
    )
    return {
        "items": catalog.collection_summaries(db, user, collections),
        "total": total,
        "page": page,
        "size": size,
        "pages": -(-total // size),
    }


@router.get("/{collection_id}", response_model=CollectionDetail)
def collection_detail(collection_id: int, user: CurrentUser, db: DbSession) -> dict:
    collection = catalog.get_collection(db, user, collection_id)
    summary = catalog.collection_summaries(db, user, [collection])[0]
    books = list(
        db.scalars(
            catalog.book_select(
                user,
                collection_id=collection.id,
                version_language=summary["selected_language"],
            )
            .order_by(*catalog.series_order())
            .options(*catalog.BOOK_OPTIONS)
        ).unique()
    )
    state = db.get(UserCollectionState, (user.id, collection.id))
    owned, availability = catalog.volume_availability(books, collection.total_volumes)
    return {
        **summary,
        "poster_source": (
            "upload" if collection.custom_poster_color is not None
            else "folder" if collection.poster_file is not None
            else None
        ),
        "cover_mode": catalog.collection_cover_mode(collection, collection.library.kind),
        "reading_mode": state.reading_mode if state else None,
        "authors": collection.authors or [],
        "genres": collection.genres or [],
        "first_published": collection.first_published,
        "status": collection.status,
        "total_volumes": collection.total_volumes,
        "total_chapters": collection.total_chapters,
        "owned_volumes": owned,
        "availability": availability,
        "language": collection.language,
        "description": collection.description,
        "mangadex_url": f"{mangadex.TITLE_URL}{collection.mangadex_id}" if collection.mangadex_id else None,
        "download_size": sum(book.file_size for book in books),
        "shelves": list(
            db.scalars(
                select(shelf_collections.c.shelf_id)
                .join(Shelf, Shelf.id == shelf_collections.c.shelf_id)
                .where(
                    shelf_collections.c.collection_id == collection.id,
                    Shelf.user_id == user.id,
                )
                .order_by(Shelf.id)
            )
        ),
        "books": catalog.summaries(db, user, books),
    }


@router.get("/{collection_id}/download")
def download_collection(collection_id: int, user: CurrentUser, db: DbSession) -> StreamingResponse:
    if not user.can_download:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu cuenta no tiene permiso para descargar libros.")
    collection = catalog.get_collection(db, user, collection_id)
    books = list(
        db.scalars(
            catalog.book_select(
                user,
                collection_id=collection.id,
                version_language=catalog.selected_collection_language(db, user, collection.id),
            )
            .order_by(*catalog.series_order())
            .options(joinedload(Book.library), joinedload(Book.source))
        ).unique()
    )
    if not books:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Esta colección no tiene archivos disponibles.")
    archive = downloads.collection_zip(books)
    try:
        first = next(archive)
    except nas.NASUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "El archivo ya no está disponible.") from exc
    try:
        downloaded_at = utcnow()
        for book in books:
            get_state(db, user, book.id).downloaded_at = downloaded_at
        db.commit()
    except Exception:
        archive.close()
        raise
    filename = quote(f"{downloads.safe_filename(collection.name)}.zip", safe="")
    return StreamingResponse(
        chain((first,), archive),
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            "Cache-Control": "private, no-store",
            "X-Accel-Buffering": "no",
        },
        background=BackgroundTask(archive.close),
    )


@router.put("/{collection_id}/state", response_model=CollectionState)
def update_collection_state(
    collection_id: int, payload: CollectionStateUpdate, user: CurrentUser, db: DbSession,
) -> dict:
    collection = catalog.get_collection(db, user, collection_id)
    state = db.get(UserCollectionState, (user.id, collection.id))
    if "language" in payload.model_fields_set and payload.language is not None:
        _, available = catalog.collection_language_info(db, user, [collection.id])
        if payload.language not in available[collection.id]:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Ese idioma no está disponible en esta colección.",
            )
    if state is None:
        state = UserCollectionState(user_id=user.id, collection_id=collection.id)
        db.add(state)
    if "reading_mode" in payload.model_fields_set:
        state.reading_mode = payload.reading_mode
    if "language" in payload.model_fields_set:
        state.preferred_language = payload.language
    reading_mode = state.reading_mode
    if state.reading_mode is None and state.preferred_language is None:
        db.delete(state)
        reading_mode = None
    db.commit()
    return {"reading_mode": reading_mode}


@router.get("/{collection_id}/poster")
def collection_poster(
    collection_id: int, request: Request, user: CurrentUser, db: DbSession,
    size: Literal["thumb", "full"] = "thumb",
):
    collection = catalog.get_collection(db, user, collection_id)
    if collection.custom_poster_color is not None:
        path = covers.uploaded_cover(
            "custom-collections", collection.id, size,
            lambda: db.scalar(
                select(CollectionPoster.data).where(CollectionPoster.collection_id == collection.id)
            ),
        )
        return image_response(path, request, "image/webp")

    return image_response(covers.cover_path("collections", collection.id, size), request, "image/webp")
