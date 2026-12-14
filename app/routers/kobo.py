"""Kobo device protocol backed by the current Naiteca user's catalog."""

import io
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from PIL import ImageOps
from sqlalchemy import func, select

from app import formats
from app.deps import DbSession
from app.models import Book, BookCover, KoboDeviceBook, KoboReadingState, UserBookState, utcnow
from app.routers.common import get_state
from app.services import covers, kobo, kobo_comics, kobo_resources, nas
from app.services.paths import book_file

router = APIRouter(prefix="/kobo/{token}", tags=["kobo"])
logger = logging.getLogger("naiteca.kobo")


def _context(request: Request, token: str, db: DbSession):
    device, user = kobo.authorize_device(db, token)
    return device, user, kobo.sync_base_url(request, token)


def _book_for_entitlement(db: DbSession, user, value: str):
    book_id = kobo.entitlement_book_id(value)
    if book_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Libro Kobo no encontrado.")
    return kobo.eligible_book(db, user, book_id)


def _entitlement_ids(value: str) -> list[str]:
    return list(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))


def _case_value(mapping: object, name: str, default: Any = None) -> Any:
    if not isinstance(mapping, dict):
        return default
    for key, value in mapping.items():
        if str(key).casefold() == name.casefold():
            return value
    return default


@router.get("/v1/initialization")
def initialization(request: Request, response: Response, token: str, db: DbSession) -> dict:
    device, user, base_url = _context(request, token, db)
    origin = base_url.rsplit("/kobo/", 1)[0]
    resources = kobo_resources.naiteca_resources(base_url, origin)
    device.last_sync_at = utcnow()
    db.commit()
    response.headers["x-kobo-apitoken"] = "e30="
    response.headers["Cache-Control"] = "private, no-store"
    return {"Resources": resources}


@router.post("/v1/auth/device")
def authenticate_device(request: Request, token: str, db: DbSession) -> dict:
    _device, user, _base_url = _context(request, token, db)
    return {
        "AccessToken": "naiteca-access-token",
        "RefreshToken": "naiteca-refresh-token",
        "TokenType": "Bearer",
        "TrackingId": f"naiteca-user-{user.id}",
        "UserKey": str(user.id),
    }


@router.get("/v1/library/sync")
def library_sync(request: Request, response: Response, token: str, db: DbSession) -> list[dict[str, Any]]:
    device, user, base_url = _context(request, token, db)
    events, has_more = kobo.library_sync(db, device, user, base_url)
    incoming = request.headers.get("X-Kobo-SyncToken")
    response.headers["X-Kobo-SyncToken"] = kobo.sync_token(
        device, has_more, incoming, len(events)
    )
    if has_more:
        response.headers["X-Kobo-Sync"] = "continue"
    response.headers["Cache-Control"] = "private, no-store"
    event_counts = {
        name: sum(name in event for event in events)
        for name in ("NewEntitlement", "ChangedEntitlement", "ChangedReadingState")
    }
    shelf_count = len(kobo.eligible_books(db, user))
    device_count = db.scalar(
        select(func.count()).select_from(KoboDeviceBook).where(
            KoboDeviceBook.device_id == device.id
        )
    ) or 0
    logger.info(
        "Kobo library sync shelf_books=%d device_books=%d events=%d has_more=%s event_counts=%s",
        shelf_count,
        device_count,
        len(events),
        has_more,
        event_counts,
    )
    return events


@router.get("/v1/library/{entitlement}/metadata")
def book_metadata(request: Request, token: str, entitlement: str, db: DbSession) -> list[dict]:
    _device, user, base_url = _context(request, token, db)
    book = _book_for_entitlement(db, user, entitlement)
    event = kobo.entitlement_event(book, base_url)
    return [event["NewEntitlement"]["BookMetadata"]]


@router.get("/v1/library/{entitlement}/state")
def retrieve_reading_state(
    request: Request, token: str, entitlement: str, db: DbSession,
) -> list[dict[str, Any]]:
    _device, user, _base_url = _context(request, token, db)
    states = []
    for value in _entitlement_ids(entitlement):
        try:
            book = _book_for_entitlement(db, user, value)
        except HTTPException as exc:
            if exc.status_code == status.HTTP_404_NOT_FOUND:
                continue
            raise
        state = db.get(UserBookState, (user.id, book.id))
        native = db.get(KoboReadingState, (user.id, book.id))
        if not kobo.has_reading_history(state, native):
            continue
        event = kobo.reading_state_event(book, state, native)
        states.append(event["ChangedReadingState"]["ReadingState"])
    return states


def _apply_reading_updates(
    db: DbSession,
    device,
    user,
    updates: list[dict[str, Any]],
    path_values: dict[int, str] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"RequestResult": "Success", "UpdateResults": []}
    for update in updates:
        nested = _case_value(update, "ReadingState") or _case_value(update, "State")
        incoming = str(
            _case_value(update, "EntitlementId")
            or _case_value(nested, "EntitlementId")
            or (
                next(iter(path_values.values()))
                if path_values is not None and len(path_values) == 1
                else ""
            )
        )
        book_id = kobo.entitlement_book_id(incoming)
        if path_values is not None:
            value = path_values.get(book_id)
        else:
            value = kobo.entitlement_id(book_id) if book_id is not None else None
        if value is None:
            continue
        try:
            book = _book_for_entitlement(db, user, value)
        except HTTPException as exc:
            if exc.status_code == status.HTTP_404_NOT_FOUND:
                continue
            raise
        if not kobo.apply_reading_state(db, device, user, book, update):
            continue
        stored = db.get(UserBookState, (user.id, book.id))
        modified = kobo.isoformat(stored.updated_at)
        result["UpdateResults"].append(
            {
                "EntitlementId": value,
                "LastModified": modified,
                "PriorityTimestamp": modified,
                "CurrentBookmarkResult": {"Result": "Success"},
                "StatisticsResult": {"Result": "Success"},
                "StatusInfoResult": {"Result": "Success"},
            }
        )
    logger.info(
        "Kobo reading updates received=%d accepted=%d",
        len(updates),
        len(result["UpdateResults"]),
    )
    return result


@router.put("/v1/library/{entitlement}/state")
@router.post("/v1/library/{entitlement}/state")
@router.patch("/v1/library/{entitlement}/state")
def update_reading_state(
    request: Request,
    token: str,
    entitlement: str,
    payload: dict[str, Any] | list[dict[str, Any]],
    db: DbSession,
) -> dict[str, Any]:
    device, user, _base_url = _context(request, token, db)
    path_values = {
        book_id: value
        for value in _entitlement_ids(entitlement)
        if (book_id := kobo.entitlement_book_id(value)) is not None
    }
    raw_states = payload if isinstance(payload, list) else _case_value(payload, "ReadingStates")
    updates = raw_states if isinstance(raw_states, list) else [payload]
    return _apply_reading_updates(
        db,
        device,
        user,
        [item for item in updates if isinstance(item, dict)],
        path_values,
    )


def _download_file(
    book: Book,
    user,
    device,
    db: DbSession,
    *,
    kobo_delivery: bool = False,
) -> FileResponse:
    try:
        if kobo_delivery and book.format in ("cbz", "cbr"):
            path = kobo_comics.epub_path(book)
            media_type = "application/epub+zip"
            filename = kobo_comics.download_name(book)
        else:
            path = book_file(book)
            info = formats.FORMATS[book.format]
            media_type = info.mime
            filename = book.filename
    except nas.NASUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "El archivo ya no está disponible.") from exc
    except formats.FormatError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "No se pudo preparar el cómic para el Kobo.",
        ) from exc
    state = get_state(db, user, book.id)
    state.downloaded_at = utcnow()
    device.last_sync_at = utcnow()
    db.commit()
    return FileResponse(
        path,
        media_type=media_type,
        filename=filename,
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/v1/books/{book_id}/file/epub")
@router.head("/v1/books/{book_id}/file/epub")
def download(request: Request, token: str, book_id: str, db: DbSession) -> FileResponse:
    device, user, _base_url = _context(request, token, db)
    return _download_file(
        _book_for_entitlement(db, user, book_id),
        user,
        device,
        db,
        kobo_delivery=True,
    )


@router.get("/v1/books/{image_id}/thumbnail/{dimensions:path}")
def thumbnail(
    request: Request, token: str, image_id: str, dimensions: str, db: DbSession,
) -> Response:
    _device, user, _base_url = _context(request, token, db)
    book = _book_for_entitlement(db, user, image_id)
    return _thumbnail(book, dimensions, db)


def _thumbnail(book: Book, dimensions: str, db: DbSession) -> Response:
    if book.custom_cover_color is not None:
        path = covers.uploaded_cover(
            "custom",
            book.id,
            "full",
            lambda: db.get(BookCover, book.id).data if db.get(BookCover, book.id) else None,
        )
    else:
        path = covers.cover_path("books", book.id, "full")
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Este libro no tiene portada.")

    try:
        parts = [int(value) for value in dimensions.split("/")[:2] if value]
    except ValueError:
        parts = []
    requested = max(parts, default=360)
    width = min(1200, max(120, requested))
    image = covers.decode_image(path.read_bytes(), width)
    if image is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No se pudo cargar la portada.")
    image = ImageOps.contain(image, (width, width * 2))
    output = io.BytesIO()
    image.save(output, "JPEG", quality=85, optimize=True)
    return Response(
        output.getvalue(),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, no-store"},
    )
