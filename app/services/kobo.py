"""User-scoped helpers for the Kobo sync protocol."""

import base64
import binascii
import hashlib
import json
import logging
import math
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

from fastapi import HTTPException, Request, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, aliased

from app.models import (
    Book,
    KoboDevice,
    KoboDeviceBook,
    KoboReadingState,
    Library,
    Shelf,
    User,
    UserBookState,
    UserCollectionState,
    shelf_books,
    shelf_shares,
    utcnow,
)
from app.routers.common import get_state
from app.services import catalog, kobo_comics, previews

KOBO_FORMATS = ("epub", "kepub", "cbz", "cbr")
KOBO_SHELF_NAME = "Mis Libros Kobo"
KOBO_DELIVERY_PREFIX = "kobo5:"
KOBO_CATEGORY_ID = "00000000-0000-0000-0000-000000000001"
KOBO_COMICS_CATEGORY_ID = "00000000-0000-0000-0000-000000000002"
KOBO_SYNC_PAGE_SIZE = 100
_UNSET = object()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sync_base_url(request: Request, token: str) -> str:
    forwarded_proto = request.headers.get("x-forwarded-proto")
    scheme = forwarded_proto.split(",", 1)[0].strip() if forwarded_proto else request.url.scheme
    root_path = request.scope.get("root_path", "").rstrip("/")
    return f"{scheme}://{request.url.netloc}{root_path}/kobo/{token}"


def authorize_device(db: Session, token: str) -> tuple[KoboDevice, User]:
    device = db.scalar(select(KoboDevice).where(KoboDevice.token_hash == token_hash(token)))
    if device is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Dispositivo Kobo no emparejado.")
    user = db.get(User, device.user_id)
    if user is None or not user.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "La cuenta ya no está activa.")
    if user.must_change_password:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "La cuenta debe completar el cambio inicial de contraseña.",
        )
    if not user.can_download:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "La cuenta no tiene permiso para descargar libros.",
        )
    return device, user


def isoformat(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def entitlement_id(book_id: int) -> str:
    return f"00000000-0000-4000-8000-{book_id:012x}"


def entitlement_book_id(value: str) -> int | None:
    try:
        if value.isdigit():
            return int(value)
        if len(value) == 36 and value[:24] == "00000000-0000-4000-8000-":
            return int(value[24:].replace("-", ""), 16)
    except ValueError:
        pass
    return None


def book_revision(book: Book) -> str:
    values = (
        book.id,
        book.file_size,
        repr(book.file_mtime),
        book.cover_version,
        isoformat(book.updated_at),
        book.title,
    )
    return hashlib.sha256("|".join(str(value) for value in values).encode("utf-8")).hexdigest()


def delivery_revision(book: Book) -> str:
    digest = hashlib.sha256(book_revision(book).encode("ascii")).hexdigest()
    return f"{KOBO_DELIVERY_PREFIX}{digest[:58]}"


def _available_book_query(user: User, query: str | None = None):
    return (
        catalog.book_select(user, query=query)
        .where(Library.available.is_(True))
        .options(*catalog.BOOK_OPTIONS)
    )


def _base_book_query(user: User, query: str | None = None):
    edition = aliased(Book)
    preferred = func.coalesce(UserCollectionState.preferred_language, "es")
    has_preferred = select(edition.id).where(
        edition.collection_id == Book.collection_id, edition.missing.is_(False),
        edition.version_language == preferred,
    ).correlate(Book, UserCollectionState).exists()
    return (
        _available_book_query(user, query)
        .outerjoin(UserCollectionState, and_(
            UserCollectionState.collection_id == Book.collection_id, UserCollectionState.user_id == user.id,
        ))
        .where(
            Book.format.in_(KOBO_FORMATS),
            or_(Book.collection_id.is_(None), Book.version_language == preferred, ~has_preferred),
        )
    )


def _private_shelf_id(user: User):
    return select(Shelf.id).where(
        Shelf.user_id == user.id, Shelf.name == KOBO_SHELF_NAME, Shelf.is_public.is_(False),
        ~select(shelf_shares.c.user_id).where(shelf_shares.c.shelf_id == Shelf.id).exists(),
    )


def _provision_shelf(db: Session, user: User) -> int | None:
    lookup = _private_shelf_id(user)
    shelf_id = db.scalar(lookup)
    if shelf_id is not None:
        return shelf_id
    values = {"user_id": user.id, "name": KOBO_SHELF_NAME, "is_public": False}
    if db.get_bind().dialect.name == "mysql":
        stmt = mysql_insert(Shelf).values(values).on_duplicate_key_update(id=Shelf.id)
    else:
        stmt = sqlite_insert(Shelf).values(values).on_conflict_do_nothing(index_elements=["user_id", "name"])
    db.execute(stmt)
    return db.scalar(lookup.with_for_update())


def ensure_shelf(db: Session, user: User) -> int:
    shelf_id = _provision_shelf(db, user)
    if shelf_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, f'Pon «{KOBO_SHELF_NAME}» en privado o cambia su nombre.')
    return shelf_id


def _shelf_members(user: User):
    return select(shelf_books.c.book_id).where(shelf_books.c.shelf_id == _private_shelf_id(user).scalar_subquery())


def eligible_books(db: Session, user: User) -> list[Book]:
    statement = _base_book_query(user).where(Book.id.in_(_shelf_members(user))).order_by(Book.id)
    return list(db.scalars(statement).unique())


def eligible_book(db: Session, user: User, book_id: int) -> Book:
    statement = _base_book_query(user).where(
        Book.id == book_id,
        Book.id.in_(_shelf_members(user)),
    )
    book = db.scalar(statement)
    if book is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Libro no encontrado en tu catálogo Kobo.")
    return book


def _product(book: Book, base_url: str) -> dict[str, Any]:
    identifier = entitlement_id(book.id)
    category_id = KOBO_COMICS_CATEGORY_ID if book.library.kind == "comics" else KOBO_CATEGORY_ID
    authors = [author.name for author in book.authors]
    download_url = f"{base_url}/v1/books/{identifier}/file/epub"
    download_format = (
        "EPUB3"
        if book.format in ("epub", "cbz", "cbr")
        else "KEPUB"
        if book.format == "kepub"
        else book.format.upper()
    )
    product: dict[str, Any] = {
        "Id": identifier,
        "ProductId": identifier,
        "Type": "Book",
        "ProductType": "Book",
        "Categories": [category_id],
        "ContributorRoles": [{"Name": name} for name in authors],
        "Contributors": authors,
        "CoverImageId": identifier if book.cover_source or book.custom_cover_color else "",
        "CrossRevisionId": identifier,
        "CurrentDisplayPrice": {"CurrencyCode": "USD", "TotalAmount": 0},
        "CurrentLoveDisplayPrice": {"TotalAmount": 0},
        "Description": book.description or "",
        "DownloadUrls": [
            {
                "DrmType": "None",
                "Format": download_format,
                "Platform": "Generic",
                "Size": book.file_size,
                "Url": download_url,
            }
        ],
        "EntitlementId": identifier,
        "ExternalIds": [],
        "Genre": category_id,
        "IsEligibleForKoboLove": False,
        "IsInternetArchive": False,
        "IsPreOrder": False,
        "IsSocialEnabled": True,
        "IsAvailable": True,
        "IsOwned": True,
        "IsFree": True,
        "Language": book.language or book.version_language,
        "PhoneticPronunciations": {},
        "RevisionId": identifier,
        "Title": book.title,
        "WorkId": identifier,
    }
    if book.subtitle:
        product["SubTitle"] = book.subtitle
    if book.publisher:
        product["Publisher"] = {"Name": book.publisher}
    if book.published:
        product["PublicationDate"] = book.published
    if book.collection is not None:
        number = float(book.series_index or 0)
        product["Series"] = {
            "Name": book.collection.name,
            "Number": number,
            "NumberFloat": number,
        }
    return product


def entitlement_event(book: Book, base_url: str, changed: bool = False) -> dict[str, Any]:
    entitlement = {
        "Accessibility": "Full",
        "ActivePeriod": {"From": "2000-01-01T00:00:00Z"},
        "Created": isoformat(book.added_at),
        "CrossRevisionId": entitlement_id(book.id),
        "Id": entitlement_id(book.id),
        "IsHiddenFromArchive": False,
        "IsLocked": False,
        "IsRemoved": False,
        "LastModified": isoformat(book.updated_at),
        "OriginCategory": "Imported",
        "RevisionId": entitlement_id(book.id),
        "Status": "Active",
    }
    wrapper = {
        "BookEntitlement": entitlement,
        "BookMetadata": _product(book, base_url),
    }
    return {"ChangedEntitlement" if changed else "NewEntitlement": wrapper}


def removed_entitlement_event(book_id: int) -> dict[str, Any]:
    identifier = entitlement_id(book_id)
    return {
        "ChangedEntitlement": {
            "BookEntitlement": {"Id": identifier, "IsRemoved": True},
            "BookMetadata": {
                "Categories": [KOBO_CATEGORY_ID],
                "CoverImageId": identifier,
                "CrossRevisionId": identifier,
                "CurrentDisplayPrice": {"CurrencyCode": "USD", "TotalAmount": 0},
                "EntitlementId": identifier,
                "Genre": KOBO_CATEGORY_ID,
                "Language": "en",
                "RevisionId": identifier,
                "WorkId": identifier,
            },
        }
    }


def has_reading_history(
    state: UserBookState | None,
    native: KoboReadingState | None,
) -> bool:
    return native is not None or (
        state is not None
        and (
            state.status != "unread"
            or state.reading_page is not None
            or state.reading_total is not None
            or state.started_at is not None
            or bool(state.bookmarks)
        )
    )


def current_progress(state: UserBookState | None, native: KoboReadingState | None) -> float:
    if state is None:
        return native.progress_percent if native else 0
    native_marker = (
        native.data.get("NaitecaProgress")
        if native and isinstance(native.data, dict)
        else None
    )
    if (
        isinstance(native_marker, dict)
        and native_marker.get("Status") == state.status
        and native_marker.get("Page") == state.reading_page
        and native_marker.get("Total") == state.reading_total
    ):
        return native.progress_percent
    if state.status == "read":
        return 100
    if state.status == "unread":
        return 0
    if state.reading_page and state.reading_total:
        return min(100.0, state.reading_page / state.reading_total * 100)
    return native.progress_percent if native else 0


def state_revision(state: UserBookState, native: KoboReadingState | None = None) -> str:
    values = (
        state.status,
        state.reading_page,
        state.reading_total,
        isoformat(state.updated_at),
        native.progress_percent if native else None,
    )
    return hashlib.sha256("|".join(str(value) for value in values).encode("utf-8")).hexdigest()


def reading_state_revision(
    book: Book,
    state: UserBookState | None,
    native: KoboReadingState | None,
) -> str:
    if has_reading_history(state, native):
        return state_revision(state, native)
    values = ("ReadyToRead", book.id, isoformat(book.added_at))
    return hashlib.sha256("|".join(str(value) for value in values).encode("utf-8")).hexdigest()


def initial_reading_state(book: Book) -> dict[str, Any]:
    modified = isoformat(book.added_at)
    return {
        "EntitlementId": entitlement_id(book.id),
        "Created": modified,
        "LastModified": modified,
        "PriorityTimestamp": modified,
        "CurrentBookmark": {
            "LastModified": modified,
            "ProgressPercent": 0,
            "ContentSourceProgressPercent": 0,
        },
        "Statistics": {"LastModified": modified},
        "StatusInfo": {
            "LastModified": modified,
            "Status": "ReadyToRead",
            "TimesStartedReading": 0,
        },
    }


def reading_state_event(
    book: Book,
    state: UserBookState | None,
    native: KoboReadingState | None,
) -> dict[str, Any]:
    if not has_reading_history(state, native):
        return {"ChangedReadingState": {"ReadingState": initial_reading_state(book)}}
    percent = round(current_progress(state, native), 2)
    modified = isoformat(state.updated_at)
    raw = native.data if native and isinstance(native.data, dict) else {}
    bookmark = dict(raw.get("CurrentBookmark") or {}) if isinstance(raw.get("CurrentBookmark"), dict) else {}
    bookmark["ProgressPercent"] = percent
    bookmark["ContentSourceProgressPercent"] = percent
    bookmark.setdefault("LastModified", modified)
    statistics = dict(raw.get("Statistics") or {}) if isinstance(raw.get("Statistics"), dict) else {}
    statistics["LastModified"] = modified
    bookmark["LastModified"] = modified
    raw_status = raw.get("StatusInfo") if isinstance(raw.get("StatusInfo"), dict) else {}
    status_info = dict(raw_status)
    status_info["Status"] = {
        "unread": "ReadyToRead",
        "reading": "Reading",
        "read": "Finished",
    }[state.status]
    status_info["LastModified"] = modified
    if state.status == "read":
        bookmark["ProgressPercent"] = 100
        bookmark["ContentSourceProgressPercent"] = 100
        status_info["TimesFinishedReading"] = max(1, int(status_info.get("TimesFinishedReading") or 0))
    elif state.status == "unread":
        bookmark["ProgressPercent"] = 0
        bookmark["ContentSourceProgressPercent"] = 0
    if book.format in ("cbz", "cbr") and state.status != "unread":
        page_number = state.reading_total if state.status == "read" else state.reading_page
        if page_number is not None:
            source = kobo_comics.epub_page_source(page_number)
            location = dict(bookmark.get("Location") or {})
            location["Source"] = source
            location["Value"] = source
            location["Type"] = "KoboSpan"
            bookmark["Location"] = location
    reading_state = {
        "EntitlementId": entitlement_id(book.id),
        "Created": isoformat(book.added_at),
        "LastModified": modified,
        "PriorityTimestamp": modified,
        "CurrentBookmark": bookmark,
        "Statistics": statistics,
        "StatusInfo": status_info,
    }
    return {"ChangedReadingState": {"ReadingState": reading_state}}


def library_sync(
    db: Session, device: KoboDevice, user: User, base_url: str,
) -> tuple[list[dict[str, Any]], bool]:
    _provision_shelf(db, user)
    books = eligible_books(db, user)
    books_by_id = {book.id: book for book in books}
    states = catalog.states_for(db, user, list(books_by_id))
    native_states = {
        native.book_id: native
        for native in db.scalars(
            select(KoboReadingState).where(
                KoboReadingState.user_id == user.id,
                KoboReadingState.book_id.in_(books_by_id),
            )
        )
    }
    device_books = {
        row.book_id: row
        for row in db.scalars(
            select(KoboDeviceBook).where(KoboDeviceBook.device_id == device.id, KoboDeviceBook.book_id.in_(books_by_id))
        )
    }

    events: list[dict[str, Any]] = []
    has_more = False
    for book in books:
        row = device_books.get(book.id)
        revision = delivery_revision(book)
        new_entitlement = False
        if row is None:
            if len(events) >= KOBO_SYNC_PAGE_SIZE:
                has_more = True
                break
            row = KoboDeviceBook(device_id=device.id, book_id=book.id, revision=revision)
            db.add(row)
            events.append(entitlement_event(book, base_url))
            new_entitlement = True
        elif row.revision != revision:
            if len(events) >= KOBO_SYNC_PAGE_SIZE:
                has_more = True
                break
            protocol_changed = not row.revision.startswith(KOBO_DELIVERY_PREFIX)
            row.revision = revision
            new_entitlement = protocol_changed
            events.append(entitlement_event(book, base_url, changed=not protocol_changed))

        state = states.get(book.id)
        native = native_states.get(book.id)
        current_revision = reading_state_revision(book, state, native)
        if row.state_revision != current_revision:
            if has_reading_history(state, native):
                state_event = reading_state_event(book, state, native)
                logging.getLogger("naiteca.kobo").info(
                    "Kobo reading state outbound book_id=%d status=%s progress=%.2f",
                    book.id,
                    state.status if state is not None else "unread",
                    current_progress(state, native),
                )
                if new_entitlement:
                    events[-1]["NewEntitlement"]["ReadingState"] = state_event[
                        "ChangedReadingState"
                    ]["ReadingState"]
                else:
                    if len(events) >= KOBO_SYNC_PAGE_SIZE:
                        has_more = True
                        break
                    events.append(state_event)
            else:
                logging.getLogger("naiteca.kobo").info(
                    "Kobo reading state reconciliation requested book_id=%d",
                    book.id,
                )
            row.state_revision = current_revision

    if not has_more:
        capacity = KOBO_SYNC_PAGE_SIZE - len(events)
        obsolete = db.scalars(
            select(KoboDeviceBook)
            .where(KoboDeviceBook.device_id == device.id, KoboDeviceBook.book_id.not_in(books_by_id))
            .order_by(KoboDeviceBook.book_id).limit(capacity + 1)
        ).all()
        has_more = len(obsolete) > capacity
        for row in obsolete[:capacity]:
            events.append(removed_entitlement_event(row.book_id))
            db.delete(row)

    device.last_sync_at = utcnow()
    db.commit()
    return events, has_more


def sync_token(
    device: KoboDevice,
    has_more: bool,
    incoming: str | None,
    emitted: int,
) -> str:
    decoded: dict[str, Any] = {}
    if incoming:
        try:
            value = json.loads(base64.b64decode(incoming, validate=True).decode("utf-8"))
            if isinstance(value, dict):
                decoded = value
        except (ValueError, UnicodeDecodeError, binascii.Error):
            pass
    try:
        cursor = max(0, int(decoded.get("cursor", 0))) + emitted
    except (TypeError, ValueError):
        cursor = emitted
    point_id = str(
        decoded.get("ongoingSyncPointId")
        or decoded.get("lastSuccessfulSyncPointId")
        or uuid4()
    )
    payload = (
        {"ongoingSyncPointId": point_id, "cursor": cursor}
        if has_more
        else {"lastSuccessfulSyncPointId": point_id}
    )
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(encoded).decode("ascii")


def _case_value(mapping: object, name: str, default: Any = _UNSET) -> Any:
    if not isinstance(mapping, dict):
        return default
    for key, value in mapping.items():
        if str(key).casefold() == name.casefold():
            return value
    return default


def _unwrap_reading_state(payload: dict[str, Any]) -> dict[str, Any]:
    for key in ("ReadingState", "State"):
        nested = _case_value(payload, key)
        if nested is not _UNSET and isinstance(nested, dict):
            return nested
    states = _case_value(payload, "ReadingStates")
    if isinstance(states, list) and states and isinstance(states[0], dict):
        return states[0]
    return payload


def _number(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def parse_reading_state(payload: dict[str, Any]) -> dict[str, Any]:
    state = _unwrap_reading_state(payload)
    bookmark = _case_value(state, "CurrentBookmark", {})
    if not isinstance(bookmark, dict):
        bookmark = {}
    status_info = _case_value(state, "StatusInfo", {})
    statistics = _case_value(state, "Statistics", {})
    percent = _number(_case_value(bookmark, "ProgressPercent"))
    if percent is None:
        percent = _number(_case_value(state, "ProgressPercent"))
    status = _case_value(status_info, "Status") if isinstance(status_info, dict) else None
    status_text = str(status).casefold() if status is not None else ""
    if status_text in {"finished", "complete", "completed", "read"}:
        canonical_status = "read"
        percent = 100
    elif status_text in {"reading", "in progress", "in_progress"}:
        canonical_status = "reading"
    elif status_text in {"unread", "readytoread", "not started", "not_started", "new"}:
        canonical_status = "unread"
    else:
        canonical_status = "read" if percent is not None and percent >= 100 else "reading" if percent else "unread"
    if percent is None:
        if canonical_status == "read":
            percent = 100
        elif canonical_status == "unread":
            percent = 0
        else:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "El Kobo no envió un porcentaje de lectura.")
    percent = min(100.0, max(0.0, percent))

    modified = None
    for container in (state, bookmark):
        for key in ("LastModified", "LastReadAt", "DateLastRead", "Timestamp"):
            modified = _datetime(_case_value(container, key, None)) or modified
    data: dict[str, Any] = {}
    if bookmark:
        data["CurrentBookmark"] = bookmark
    if isinstance(statistics, dict) and statistics:
        data["Statistics"] = statistics
    if status is not None:
        data["StatusInfo"] = {"Status": status}
    data["LastModified"] = isoformat(modified or utcnow())
    return {
        "progress_percent": percent,
        "status": canonical_status,
        "modified_at": modified,
        "data": data,
    }


def _reading_total(book: Book, state: UserBookState | None) -> int:
    if state and state.reading_total and state.reading_total > 0:
        return state.reading_total
    if book.page_count and book.page_count > 0:
        return book.page_count
    try:
        manifest = previews.get_manifest(book)
        if manifest.get("page_count", 0) > 0:
            return int(manifest["page_count"])
    except (OSError, previews.PreviewUnavailable):
        pass
    return 100


def _comic_location_page(book: Book, bookmark: dict[str, Any], total: int) -> int | None:
    if book.format not in ("cbz", "cbr") or not isinstance(bookmark, dict):
        return None
    location = _case_value(bookmark, "Location", {})
    if not isinstance(location, dict):
        return None
    candidates = [
        _case_value(location, "Source"),
        _case_value(location, "Value"),
    ]
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate:
            continue
        filename = unquote(candidate.split("?", 1)[0].split("#", 1)[0])
        filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
        stem = filename.rsplit(".", 1)[0] if "." in filename else filename
        for raw_number in reversed(re.findall(r"\d+", stem)):
            number = int(raw_number)
            if number == 0:
                return 1
            if number <= total:
                return number
    return None


def apply_reading_state(
    db: Session,
    device: KoboDevice,
    user: User,
    book: Book,
    payload: dict[str, Any],
) -> bool:
    parsed = parse_reading_state(payload)
    state = db.get(UserBookState, (user.id, book.id))
    previous = state
    native = db.get(KoboReadingState, (user.id, book.id))
    total = _reading_total(book, state)
    bookmark = parsed["data"].get("CurrentBookmark", {})
    location_page = _comic_location_page(book, bookmark, total)
    if location_page is not None and parsed["status"] not in {"read", "unread"}:
        parsed["progress_percent"] = location_page / total * 100
    existing_percent = current_progress(state, native)
    incoming_time = parsed["modified_at"]
    has_history = has_reading_history(previous, native)
    stale = (
        has_history
        and incoming_time is not None
        and previous is not None
        and incoming_time < previous.updated_at
    )
    if stale or (
        location_page is None
        and previous is not None
        and incoming_time is None
        and parsed["progress_percent"] + 0.5 < existing_percent
    ):
        return False

    if state is None:
        state = get_state(db, user, book.id)
    effective_time = incoming_time if has_history and incoming_time else utcnow()
    status_name = parsed["status"]
    if status_name == "read" and state.status != "read":
        state.read_at = effective_time
    elif status_name != "read":
        state.read_at = None
    if status_name == "unread":
        state.started_at = None
    elif state.started_at is None:
        state.started_at = effective_time
    state.status = status_name

    if status_name == "unread":
        page = None
    elif parsed["progress_percent"] >= 100 or status_name == "read":
        page = total
    elif location_page is not None:
        page = location_page
    elif parsed["progress_percent"] <= 0:
        page = 1
    else:
        page = min(total, max(1, math.ceil(parsed["progress_percent"] / 100 * total)))
    state.reading_page = page
    state.reading_total = total if page is not None else None
    state.updated_at = effective_time
    native_data = {
        **parsed["data"],
        "NaitecaProgress": {"Status": state.status, "Page": page, "Total": total},
    }
    logger = logging.getLogger("naiteca.kobo")
    location = bookmark.get("Location", {}) if isinstance(bookmark.get("Location", {}), dict) else {}
    location_source = _case_value(location, "Source", "")
    logger.info(
        "Kobo reading state inbound book_id=%d status=%s progress=%.2f page=%s source=%s",
        book.id,
        state.status,
        parsed["progress_percent"],
        page,
        str(location_source)[:200],
    )

    if native is None:
        native = KoboReadingState(
            user_id=user.id,
            book_id=book.id,
            progress_percent=parsed["progress_percent"],
            data=native_data,
            updated_at=state.updated_at,
        )
        db.add(native)
    else:
        native.progress_percent = parsed["progress_percent"]
        native.data = native_data
        native.updated_at = state.updated_at

    device_book = db.get(KoboDeviceBook, (device.id, book.id))
    if device_book is not None:
        device_book.state_revision = state_revision(state, native)
    device.last_sync_at = utcnow()
    db.commit()
    return True
