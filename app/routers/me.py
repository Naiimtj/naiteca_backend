"""Profile of the signed-in user."""

import secrets

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import delete, func, select

from app.deps import CurrentUser, DbSession, SessionUser
from app.models import Book, KoboDevice, KoboDeviceBook, Shelf, User, UserAvatar, UserBookState
from app.routers.common import read_image, set_session_cookie
from app.schemas import (
    KoboDeviceCreate,
    KoboDeviceCreated,
    KoboDeviceOut,
    MeStats,
    PasswordChange,
    ProfileUpdate,
    UserOut,
)
from app.security import hash_password, verify_password
from app.services import covers, kobo

router = APIRouter(prefix="/me", tags=["profile"])
MAX_AVATAR_BYTES = 20 * 1024 * 1024
MAX_KOBO_DEVICES = 10


def ensure_unique_email(db, email: str | None, user_id: int | None) -> None:
    if not email:
        return
    clash = db.scalar(select(User.id).where(func.lower(User.email) == email.lower(), User.id != (user_id or 0)))
    if clash:
        raise HTTPException(status.HTTP_409_CONFLICT, "Ese correo electrónico ya está en uso.")


@router.patch("", response_model=UserOut)
def update_profile(payload: ProfileUpdate, user: SessionUser, db: DbSession) -> User:
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("display_name") is None:
        changes.pop("display_name", None)
    for key in (
        "avatar_color", "theme", "reader_theme", "reader_font_size", "reader_margins",
        "reader_line_height", "reader_font_family", "reader_letter_spacing",
        "reader_brightness", "reader_bold", "reader_word_spacing",
        "reader_paragraph_spacing", "reader_columns", "reader_justify",
        "reader_customization", "reader_tap_to_turn", "home_hidden_sections",
    ):
        if changes.get(key) is None:
            changes.pop(key, None)
    if "email" in changes:
        changes["email"] = changes["email"].lower() if changes["email"] else None
        ensure_unique_email(db, changes["email"], user.id)
    for key, value in changes.items():
        setattr(user, key, value)
    db.commit()
    return user


def _store_avatar(db, user: User, data: bytes) -> User:
    image = covers.normalize_avatar(data)
    if image is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "El archivo no es una imagen JPG, PNG o WebP válida o es demasiado grande.",
        )
    avatar = db.get(UserAvatar, user.id)
    if avatar is None:
        db.add(UserAvatar(user_id=user.id, data=image))
    else:
        avatar.data = image
    # Never reused, unlike a counter that a restore could rewind: a cached photo cannot come back.
    user.avatar_version = secrets.token_hex(8)
    db.commit()
    return user


# Decoding and resizing are CPU-bound: the upload runs them off the event loop.
@router.put("/avatar", response_model=UserOut)
async def upload_avatar(request: Request, user: SessionUser, db: DbSession) -> User:
    return await run_in_threadpool(_store_avatar, db, user, await read_image(request, MAX_AVATAR_BYTES))


@router.delete("/avatar", response_model=UserOut)
def remove_avatar(user: SessionUser, db: DbSession) -> User:
    db.execute(delete(UserAvatar).where(UserAvatar.user_id == user.id))
    user.avatar_version = None
    db.commit()
    return user


@router.post("/password", response_model=UserOut)
def change_password(
    payload: PasswordChange, request: Request, response: Response, user: SessionUser, db: DbSession
) -> User:
    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La contraseña actual no es correcta.")
    if payload.current_password == payload.new_password:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La nueva contraseña debe ser distinta de la actual.")
    user.password_hash = hash_password(payload.new_password)
    user.must_change_password = False
    user.token_version += 1
    db.commit()
    set_session_cookie(response, request, user)
    return user


@router.post("/kobo/shelf")
def personal_kobo_shelf(user: CurrentUser, db: DbSession) -> dict[str, int]:
    if not user.can_download:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu cuenta no tiene permiso para descargar libros en Kobo.")
    shelf_id = kobo.ensure_shelf(db, user)
    db.commit()
    return {"id": shelf_id}


@router.get("/kobo/devices", response_model=list[KoboDeviceOut])
def list_kobo_devices(user: CurrentUser, db: DbSession) -> list[dict]:
    devices = list(db.scalars(
        select(KoboDevice).where(KoboDevice.user_id == user.id).order_by(KoboDevice.created_at.desc())
    ))
    synced_counts = dict(db.execute(
        select(KoboDeviceBook.device_id, func.count())
        .where(KoboDeviceBook.device_id.in_([device.id for device in devices]))
        .group_by(KoboDeviceBook.device_id)
    ).all())
    shelf_book_count = len(kobo.eligible_books(db, user))
    return [
        {
            "id": device.id,
            "name": device.name,
            "created_at": device.created_at,
            "last_sync_at": device.last_sync_at,
            "shelf_book_count": shelf_book_count,
            "synced_book_count": synced_counts.get(device.id, 0),
        }
        for device in devices
    ]


@router.post(
    "/kobo/devices",
    response_model=KoboDeviceCreated,
    status_code=status.HTTP_201_CREATED,
)
def create_kobo_device(
    payload: KoboDeviceCreate, request: Request, user: CurrentUser, db: DbSession,
) -> dict:
    if not user.can_download:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Tu cuenta no tiene permiso para descargar libros en Kobo.",
        )
    count = db.scalar(select(func.count()).select_from(KoboDevice).where(KoboDevice.user_id == user.id)) or 0
    if count >= MAX_KOBO_DEVICES:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Solo puedes emparejar hasta {MAX_KOBO_DEVICES} dispositivos Kobo.",
        )
    token = secrets.token_urlsafe(32)
    shelf_id = kobo.ensure_shelf(db, user)
    device = KoboDevice(user_id=user.id, name=payload.name, token_hash=kobo.token_hash(token))
    db.add(device)
    db.commit()
    return {
        "id": device.id,
        "name": device.name,
        "created_at": device.created_at,
        "last_sync_at": device.last_sync_at,
        "shelf_book_count": len(kobo.eligible_books(db, user)),
        "synced_book_count": 0,
        "token": token,
        "sync_url": kobo.sync_base_url(request, token),
        "shelf_id": shelf_id,
    }


@router.delete("/kobo/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_kobo_device(device_id: int, user: CurrentUser, db: DbSession) -> Response:
    device = db.scalar(
        select(KoboDevice).where(KoboDevice.id == device_id, KoboDevice.user_id == user.id)
    )
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dispositivo Kobo no encontrado.")
    db.delete(device)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/stats", response_model=MeStats)
def my_stats(user: SessionUser, db: DbSession) -> dict:
    def count(*conditions) -> int:
        statement = (
            select(func.count())
            .select_from(UserBookState)
            .join(Book, Book.id == UserBookState.book_id)
            .where(UserBookState.user_id == user.id, Book.missing.is_(False), *conditions)
        )
        return db.scalar(statement) or 0

    return {
        "read": count(UserBookState.status == "read"),
        "reading": count(UserBookState.status == "reading"),
        "favorites": count(UserBookState.is_favorite.is_(True)),
        "downloads": count(UserBookState.downloaded_at.is_not(None)),
        "shelves": db.scalar(select(func.count()).select_from(Shelf).where(Shelf.user_id == user.id)) or 0,
    }
