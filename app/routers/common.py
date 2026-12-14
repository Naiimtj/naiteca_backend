"""Shared helpers for routers: image responses, user state and session cookies."""

from pathlib import Path

from fastapi import HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import User, UserBookState
from app.security import create_session_token

IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}


async def read_image(request: Request, max_bytes: int) -> bytes:
    """Raw body of a JPG, PNG or WebP upload, refused as soon as it exceeds `max_bytes`."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() not in IMAGE_TYPES:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Sube una imagen JPG, PNG o WebP.")
    too_large = HTTPException(
        status.HTTP_413_CONTENT_TOO_LARGE, f"La imagen no puede superar los {max_bytes // 1024**2} MB."
    )
    if int(request.headers.get("content-length") or 0) > max_bytes:
        raise too_large
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > max_bytes:
            raise too_large
    return bytes(data)


def image_response(path: Path, request: Request, media_type: str) -> FileResponse:
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Imagen no disponible.")
    immutable = "v" in request.query_params
    cache = "private, max-age=31536000, immutable" if immutable else "private, max-age=3600"
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": cache})


def get_state(db: Session, user: User, book_id: int) -> UserBookState:
    """Return the user's state row, creating it without racing concurrent requests."""
    key = (user.id, book_id)
    state = db.get(UserBookState, key)
    if state is not None:
        return state
    values = {"user_id": user.id, "book_id": book_id, "status": "unread", "is_favorite": False}
    if db.get_bind().dialect.name == "mysql":
        stmt = mysql_insert(UserBookState).values(values)
        stmt = stmt.on_duplicate_key_update(user_id=stmt.inserted.user_id)
    else:
        stmt = sqlite_insert(UserBookState).values(values).on_conflict_do_nothing()
    db.execute(stmt)
    # A locking read sees rows committed by a concurrent request after this transaction began.
    return db.get_one(UserBookState, key, with_for_update=True)


def set_session_cookie(response: Response, request: Request, user: User) -> None:
    settings = get_settings()
    cross_site_request = (
        request.headers.get("origin") in settings.allowed_cors_origins
        or request.headers.get("x-naiteca-client") == "capacitor"
    )
    secure = settings.cookie_secure
    if secure is None:
        secure = request.url.scheme == "https"
    cross_site = cross_site_request and secure
    response.set_cookie(
        settings.cookie_name,
        create_session_token(user.id, user.token_version),
        max_age=settings.access_token_expire_minutes * 60,
        httponly=True,
        secure=secure,
        samesite="none" if cross_site else "lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(get_settings().cookie_name, path="/")
