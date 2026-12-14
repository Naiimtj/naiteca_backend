"""Authenticated user discovery and following."""

from math import ceil
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from sqlalchemy import and_, case, delete, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.deps import CurrentUser, DbSession
from app.models import Book, Library, User, UserAvatar, UserBookState, user_follows, utcnow
from app.schemas import FollowSharing, FollowSharingUpdate, Page, ReadingActivityBook, UserReadingStats, UserSummary
from app.services import catalog

router = APIRouter(prefix="/users", tags=["users"])
PRIVATE_HEADERS = {"Cache-Control": "private, no-store"}


def _profiles(user: User):
    outgoing = user_follows.alias("outgoing")
    incoming = user_follows.alias("incoming")
    return (
        select(
            User,
            case(
                (outgoing.c.accepted_at.is_not(None), "accepted"),
                (outgoing.c.follower_id.is_not(None), "pending"),
                else_="none",
            ).label("follow_status"),
            case(
                (incoming.c.accepted_at.is_not(None), "accepted"),
                (incoming.c.follower_id.is_not(None), "pending"),
                else_="none",
            ).label("follower_status"),
            outgoing.c.share_reading.label("share_reading"),
            outgoing.c.share_read.label("share_read"),
            incoming.c.share_reading.label("follower_share_reading"),
            incoming.c.share_read.label("follower_share_read"),
        )
        .outerjoin(outgoing, and_(outgoing.c.follower_id == user.id, outgoing.c.followed_id == User.id))
        .outerjoin(incoming, and_(incoming.c.follower_id == User.id, incoming.c.followed_id == user.id))
        .where(User.is_active.is_(True))
    )


def _summary(
    person: User,
    follow_status: str,
    follower_status: str,
    share_reading: bool | None,
    share_read: bool | None,
    follower_share_reading: bool | None,
    follower_share_read: bool | None,
) -> dict:
    return {
        "id": person.id,
        "username": person.username,
        "display_name": person.display_name,
        "avatar_color": person.avatar_color,
        "avatar_version": person.avatar_version,
        "is_following": follow_status == "accepted",
        "follow_status": follow_status,
        "follower_status": follower_status,
        "activity_sharing": (
            {"share_reading": share_reading, "share_read": share_read}
            if follow_status == "accepted" else None
        ),
        "follower_sharing": (
            {"share_reading": follower_share_reading, "share_read": follower_share_read}
            if follower_status != "none" else None
        ),
    }


def _activity_person(user_id: int, user: User, db: DbSession, reading_status: str) -> User:
    row = db.execute(_profiles(user).where(User.id == user_id)).one_or_none()
    if row is None or (user_id != user.id and (
        row.follow_status != "accepted"
        or not (row.share_read if reading_status == "read" else row.share_reading)
    )):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Actividad no disponible.", headers=PRIVATE_HEADERS)
    return row[0]


@router.get("", response_model=Page[UserSummary])
def list_users(
    user: CurrentUser,
    db: DbSession,
    response: Response,
    q: str | None = Query(default=None, max_length=120),
    following: bool = False,
    followers: bool = False,
    requests: bool = False,
    page: int = Query(default=1, ge=1),
    size: int = Query(default=24, ge=1, le=100),
) -> dict:
    if sum((following, followers, requests)) > 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Elige un único filtro de usuarios.")
    statement = _profiles(user).where(User.id != user.id)
    if q and (query := q.strip()):
        statement = statement.where(
            or_(User.username.icontains(query, autoescape=True), User.display_name.icontains(query, autoescape=True))
        )
    if following:
        statement = statement.where(statement.selected_columns.follow_status == "accepted")
    if followers:
        statement = statement.where(statement.selected_columns.follower_status == "accepted")
    if requests:
        statement = statement.where(statement.selected_columns.follower_status == "pending")
    total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
    rows = db.execute(
        statement.order_by(func.lower(User.display_name), User.id).offset((page - 1) * size).limit(size)
    )
    response.headers.update(PRIVATE_HEADERS)
    return {
        "items": [_summary(*row) for row in rows],
        "total": total,
        "page": page,
        "size": size,
        "pages": ceil(total / size) if total else 0,
    }


@router.get("/{user_id}", response_model=UserSummary)
def user_profile(user_id: int, user: CurrentUser, db: DbSession, response: Response) -> dict:
    row = db.execute(_profiles(user).where(User.id == user_id)).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Usuario no encontrado.", headers=PRIVATE_HEADERS)
    response.headers.update(PRIVATE_HEADERS)
    return _summary(*row)


@router.get("/{user_id}/avatar")
def user_avatar(user_id: int, request: Request, user: CurrentUser, db: DbSession) -> Response:
    person = db.get(User, user_id)
    # Same audience as the directory: active accounts, plus every account for administrators.
    if person is not None and person.avatar_version is not None and (person.is_active or user.is_admin):
        data = db.scalar(select(UserAvatar.data).where(UserAvatar.user_id == person.id))
        if data is not None:
            # Only the link of the current photo is immutable: a stale one must not keep the new photo cached.
            current = request.query_params.get("v") == person.avatar_version
            cache = "private, max-age=31536000, immutable" if current else "private, no-cache"
            return Response(data, media_type="image/webp", headers={"Cache-Control": cache})
    raise HTTPException(status.HTTP_404_NOT_FOUND, "Foto no disponible.")


@router.get("/{user_id}/stats", response_model=UserReadingStats)
def reading_stats(user_id: int, user: CurrentUser, db: DbSession, response: Response) -> dict:
    person = _activity_person(user_id, user, db, "read")
    minutes_per_page = case((Library.kind == "comics", 0.5), else_=2)
    row = db.execute(
        select(
            func.sum(case((Library.kind == "books", 1), else_=0)).label("books_read"),
            func.sum(case((Library.kind == "comics", 1), else_=0)).label("comics_read"),
            func.sum(case(
                (Book.page_count > 0, Book.page_count * minutes_per_page), else_=0,
            )).label("minutes"),
            func.sum(case((Book.page_count > 0, 0), else_=1)).label("unestimated_count"),
        )
        .select_from(Book)
        .join(Library, Library.id == Book.library_id)
        .join(UserBookState, and_(UserBookState.book_id == Book.id, UserBookState.user_id == person.id))
        .where(
            UserBookState.status == "read", Book.missing.is_(False), catalog.visible(user), catalog.visible(person),
        )
    ).one()
    books_read, comics_read = row.books_read or 0, row.comics_read or 0
    response.headers.update(PRIVATE_HEADERS)
    return {
        "books_read": books_read,
        "comics_read": comics_read,
        "estimated_reading_minutes": (
            ceil(row.minutes) if row.minutes else (None if books_read + comics_read else 0)
        ),
        "unestimated_count": row.unestimated_count or 0,
    }


@router.get("/{user_id}/activity", response_model=Page[ReadingActivityBook])
def reading_activity(
    user_id: int,
    user: CurrentUser,
    db: DbSession,
    response: Response,
    reading_status: Literal["reading", "read"] = Query(default="reading", alias="status"),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=24, ge=1, le=100),
) -> dict:
    person = _activity_person(user_id, user, db, reading_status)
    activity_at = (
        UserBookState.read_at
        if reading_status == "read" else UserBookState.updated_at
    )
    statement = (
        catalog.book_select(user)
        .join(UserBookState, and_(UserBookState.book_id == Book.id, UserBookState.user_id == person.id))
        .where(UserBookState.status == reading_status, catalog.visible(person))
        .order_by(activity_at.desc(), Book.id.desc())
    )
    result = catalog.paginate_books(db, user, statement, page, size)
    states = catalog.states_for(db, person, [book["id"] for book in result["items"]])
    for book in result["items"]:
        book_state = states[book["id"]]
        book["activity_at"] = book_state.read_at if reading_status == "read" else book_state.updated_at
    response.headers.update(PRIVATE_HEADERS)
    return result


@router.put("/{user_id}/follow", status_code=status.HTTP_204_NO_CONTENT)
def follow_user(user_id: int, user: CurrentUser, db: DbSession) -> Response:
    if user_id == user.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No puedes seguirte a ti mismo.")
    if db.scalar(select(User.id).where(User.id == user_id, User.is_active.is_(True))) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Usuario no encontrado.")
    relation = select(user_follows.c.followed_id).where(
        user_follows.c.follower_id == user.id, user_follows.c.followed_id == user_id
    )
    if db.scalar(relation) is None:
        try:
            db.execute(insert(user_follows).values(follower_id=user.id, followed_id=user_id))
            db.commit()
        except IntegrityError:
            db.rollback()
            if db.scalar(relation) is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Usuario no encontrado.") from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/{user_id}/follow/accept", status_code=status.HTTP_204_NO_CONTENT)
def accept_follower(user_id: int, user: CurrentUser, db: DbSession) -> Response:
    relation = and_(user_follows.c.follower_id == user_id, user_follows.c.followed_id == user.id)
    active = db.scalar(select(User.id).where(User.id == user_id, User.is_active.is_(True)))
    if active is None or db.scalar(select(user_follows.c.follower_id).where(relation)) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Solicitud no encontrada.")
    db.execute(update(user_follows).where(relation).values(
        accepted_at=func.coalesce(user_follows.c.accepted_at, utcnow())
    ))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/{user_id}/follower/sharing", response_model=FollowSharing)
def update_follower_sharing(
    user_id: int, payload: FollowSharingUpdate, user: CurrentUser, db: DbSession, response: Response,
) -> dict:
    relation = and_(user_follows.c.follower_id == user_id, user_follows.c.followed_id == user.id)
    row = db.execute(
        select(user_follows)
        .join(User, User.id == user_follows.c.follower_id)
        .where(relation, User.is_active.is_(True))
    ).mappings().one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Seguidor no encontrado.", headers=PRIVATE_HEADERS)
    changes = payload.model_dump(exclude_none=True)
    if changes:
        db.execute(update(user_follows).where(relation).values(**changes))
        db.commit()
    response.headers.update(PRIVATE_HEADERS)
    return {
        "share_reading": changes.get("share_reading", row["share_reading"]),
        "share_read": changes.get("share_read", row["share_read"]),
    }


@router.delete("/{user_id}/follower", status_code=status.HTTP_204_NO_CONTENT)
def remove_follower(user_id: int, user: CurrentUser, db: DbSession) -> Response:
    db.execute(delete(user_follows).where(
        user_follows.c.follower_id == user_id, user_follows.c.followed_id == user.id
    ))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{user_id}/follow", status_code=status.HTTP_204_NO_CONTENT)
def unfollow_user(user_id: int, user: CurrentUser, db: DbSession) -> Response:
    db.execute(delete(user_follows).where(
        user_follows.c.follower_id == user.id, user_follows.c.followed_id == user_id
    ))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)