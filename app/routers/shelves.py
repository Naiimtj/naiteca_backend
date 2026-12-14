"""Shelves: personal, public or shared lists of books."""

from hashlib import sha256

from fastapi import APIRouter, HTTPException, Response, status
from sqlalchemy import delete, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload

from app.deps import CurrentUser, DbSession
from app.models import (
    Collection,
    Shelf,
    ShelfExternalItem,
    User,
    shelf_books,
    shelf_collections,
    utcnow,
)
from app.schemas import (
    ShelfBookAdd,
    ShelfCollectionAdd,
    ShelfCreate,
    ShelfDetail,
    ShelfExternalItemsAdd,
    ShelfExternalItemsAdded,
    ShelfItemsAdd,
    ShelfItemsAdded,
    ShelfSummary,
    ShelfUpdate,
)
from app.services import catalog, kobo
from app.services.text import normalize

router = APIRouter(prefix="/shelves", tags=["shelves"])


def _shelf(db, user, shelf_id: int, owner_only: bool = False) -> Shelf:
    condition = Shelf.user_id == user.id if owner_only else catalog.shelf_visible(user)
    shelf = db.scalar(
        select(Shelf)
        .where(Shelf.id == shelf_id, condition)
        .options(joinedload(Shelf.owner), selectinload(Shelf.recipients))
    )
    if shelf is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Estantería no encontrada.")
    return shelf


def _conflict() -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, "Ya tienes una estantería con ese nombre.")


def _external_item_ref(item: ShelfExternalItem) -> dict:
    return {
        "id": item.id,
        "item_type": item.item_type,
        "server_url": item.server_url,
        "server_alias": item.server_alias,
        "external_id": item.external_id,
        "title": item.title,
        "subtitle": item.subtitle,
        "authors": item.authors or [],
        "library_kind": item.library_kind,
        "added_at": item.added_at,
    }


def _shelf_name(name: str, is_public: bool, has_recipients: bool) -> str:
    if normalize(name) != normalize(kobo.KOBO_SHELF_NAME):
        return name
    if is_public or has_recipients:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f'«{kobo.KOBO_SHELF_NAME}» debe ser privada.')
    return kobo.KOBO_SHELF_NAME


def _recipients(db, user, user_ids: list[int], is_public: bool) -> list[User]:
    ids = set(user_ids)
    if is_public and ids:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Elige todos los usuarios o destinatarios concretos.")
    recipients = list(db.scalars(select(User).where(User.id.in_(ids), User.is_active.is_(True)))) if ids else []
    if user.id in ids or len(recipients) != len(ids):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Selecciona usuarios activos distintos de ti.")
    return recipients


@router.get("", response_model=list[ShelfSummary])
def list_shelves(user: CurrentUser, db: DbSession) -> list[dict]:
    shelves = list(
        db.scalars(
            select(Shelf)
            .where(catalog.shelf_visible(user))
            .options(joinedload(Shelf.owner), selectinload(Shelf.recipients))
            .order_by((Shelf.user_id != user.id), Shelf.name)
        )
    )
    return catalog.shelf_summaries(db, user, shelves)


@router.post("", response_model=ShelfSummary, status_code=status.HTTP_201_CREATED)
def create_shelf(payload: ShelfCreate, user: CurrentUser, db: DbSession) -> dict:
    recipients = _recipients(db, user, payload.shared_user_ids, payload.is_public)
    shelf = Shelf(
        user_id=user.id, name=_shelf_name(payload.name, payload.is_public, bool(recipients)),
        description=payload.description, is_public=payload.is_public, recipients=recipients,
    )
    db.add(shelf)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise _conflict() from exc
    return catalog.shelf_summaries(db, user, [_shelf(db, user, shelf.id)])[0]


@router.get("/{shelf_id}", response_model=ShelfDetail)
def shelf_detail(shelf_id: int, user: CurrentUser, db: DbSession) -> dict:
    shelf = _shelf(db, user, shelf_id)
    books = list(
        db.scalars(
            catalog.book_select(user, shelf_id=shelf.id)
            .order_by(shelf_books.c.added_at.desc())
            .options(*catalog.BOOK_OPTIONS)
        ).unique()
    )
    collections = list(
        db.scalars(
            catalog.collection_select(user)
            .join(
                shelf_collections,
                shelf_collections.c.collection_id == Collection.id,
            )
            .where(shelf_collections.c.shelf_id == shelf.id)
            .order_by(shelf_collections.c.added_at.desc())
            .options(joinedload(Collection.library))
        )
    )
    external_items = list(
        db.scalars(
            select(ShelfExternalItem)
            .where(ShelfExternalItem.shelf_id == shelf.id)
            .order_by(ShelfExternalItem.added_at.desc(), ShelfExternalItem.id.desc())
        )
    )
    return {
        **catalog.shelf_summaries(db, user, [shelf])[0],
        "books": catalog.summaries(db, user, books),
        "collections": catalog.collection_summaries(db, user, collections),
        "external_items": [_external_item_ref(item) for item in external_items],
    }


@router.patch("/{shelf_id}", response_model=ShelfSummary)
def update_shelf(shelf_id: int, payload: ShelfUpdate, user: CurrentUser, db: DbSession) -> dict:
    shelf = _shelf(db, user, shelf_id, owner_only=True)
    changes = payload.model_dump(exclude_unset=True)
    recipient_ids = changes.pop("shared_user_ids", None)
    for key in ("name", "is_public"):
        if changes.get(key) is None:
            changes.pop(key, None)
    is_public = changes.get("is_public", shelf.is_public)
    if recipient_ids is not None:
        shelf.recipients = _recipients(db, user, recipient_ids, is_public)
    elif is_public:
        shelf.recipients = []
    changes["name"] = _shelf_name(changes.get("name", shelf.name), is_public, bool(shelf.recipients))
    for key, value in changes.items():
        setattr(shelf, key, value)
    shelf.updated_at = utcnow()
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise _conflict() from exc
    return catalog.shelf_summaries(db, user, [shelf])[0]


@router.delete("/{shelf_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_shelf(shelf_id: int, user: CurrentUser, db: DbSession) -> Response:
    db.delete(_shelf(db, user, shelf_id, owner_only=True))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _add_items(
    shelf: Shelf,
    payload: ShelfItemsAdd,
    user: CurrentUser,
    db: DbSession,
) -> dict[str, int]:
    book_ids = sorted(set(payload.book_ids))
    collection_ids = sorted(set(payload.collection_ids))
    if not book_ids and not collection_ids:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Selecciona al menos un libro o una colección.",
        )
    for book_id in book_ids:
        catalog.get_book(db, user, book_id)
    visible_collections = set(
        db.scalars(
            catalog.collection_select(user).where(Collection.id.in_(collection_ids))
            .with_only_columns(Collection.id)
        )
    )
    if visible_collections != set(collection_ids):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Colección no encontrada.")

    existing_books = set(
        db.scalars(
            select(shelf_books.c.book_id).where(
                shelf_books.c.shelf_id == shelf.id,
                shelf_books.c.book_id.in_(book_ids),
            )
        )
    )
    existing_collections = set(
        db.scalars(
            select(shelf_collections.c.collection_id).where(
                shelf_collections.c.shelf_id == shelf.id,
                shelf_collections.c.collection_id.in_(collection_ids),
            )
        )
    )
    new_books = [book_id for book_id in book_ids if book_id not in existing_books]
    new_collections = [
        collection_id
        for collection_id in collection_ids
        if collection_id not in existing_collections
    ]
    added_at = utcnow()
    if new_books:
        db.execute(
            insert(shelf_books),
            [
                {"shelf_id": shelf.id, "book_id": book_id, "added_at": added_at}
                for book_id in new_books
            ],
        )
    if new_collections:
        db.execute(
            insert(shelf_collections),
            [
                {
                    "shelf_id": shelf.id,
                    "collection_id": collection_id,
                    "added_at": added_at,
                }
                for collection_id in new_collections
            ],
        )
    if new_books or new_collections:
        shelf.updated_at = added_at
        db.commit()
    return {"added_books": len(new_books), "added_collections": len(new_collections)}


@router.post("/{shelf_id}/items", response_model=ShelfItemsAdded)
def add_items(
    shelf_id: int,
    payload: ShelfItemsAdd,
    user: CurrentUser,
    db: DbSession,
) -> dict[str, int]:
    shelf = _shelf(db, user, shelf_id, owner_only=True)
    return _add_items(shelf, payload, user, db)


@router.post("/{shelf_id}/external-items", response_model=ShelfExternalItemsAdded)
def add_external_items(
    shelf_id: int,
    payload: ShelfExternalItemsAdd,
    user: CurrentUser,
    db: DbSession,
) -> dict[str, int]:
    shelf = _shelf(db, user, shelf_id, owner_only=True)
    incoming = {}
    for item in payload.items:
        source_hash = sha256(
            f"{item.item_type}\0{item.server_url}\0{item.external_id}".encode()
        ).hexdigest()
        incoming[(item.item_type, source_hash)] = (item, source_hash)
    if not incoming:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Selecciona al menos un libro o una colección remotos.",
        )
    hashes = [source_hash for _, source_hash in incoming]
    existing = set(
        db.scalars(
            select(ShelfExternalItem.source_hash).where(
                ShelfExternalItem.shelf_id == shelf.id,
                ShelfExternalItem.source_hash.in_(hashes),
            )
        )
    )
    added_at = utcnow()
    new_items = []
    for (item_type, source_hash), (item, _) in incoming.items():
        if source_hash in existing:
            continue
        new_items.append(
            ShelfExternalItem(
                shelf_id=shelf.id,
                item_type=item_type,
                source_hash=source_hash,
                server_url=item.server_url,
                server_alias=item.server_alias,
                external_id=item.external_id,
                title=item.title,
                subtitle=item.subtitle,
                authors=item.authors,
                library_kind=item.library_kind,
                added_at=added_at,
            )
        )
        existing.add(source_hash)
    if new_items:
        db.add_all(new_items)
        shelf.updated_at = added_at
        db.commit()
    return {"added_items": len(new_items)}


@router.delete(
    "/{shelf_id}/external-items/{item_id}", status_code=status.HTTP_204_NO_CONTENT
)
def remove_external_item(
    shelf_id: int,
    item_id: int,
    user: CurrentUser,
    db: DbSession,
) -> Response:
    shelf = _shelf(db, user, shelf_id, owner_only=True)
    item = db.scalar(
        select(ShelfExternalItem).where(
            ShelfExternalItem.id == item_id,
            ShelfExternalItem.shelf_id == shelf.id,
        )
    )
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Elemento remoto no encontrado.")
    db.delete(item)
    shelf.updated_at = utcnow()
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{shelf_id}/books", status_code=status.HTTP_204_NO_CONTENT)
def add_book(shelf_id: int, payload: ShelfBookAdd, user: CurrentUser, db: DbSession) -> Response:
    shelf = _shelf(db, user, shelf_id, owner_only=True)
    _add_items(shelf, ShelfItemsAdd(book_ids=[payload.book_id]), user, db)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{shelf_id}/books/{book_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_book(shelf_id: int, book_id: int, user: CurrentUser, db: DbSession) -> Response:
    shelf = _shelf(db, user, shelf_id, owner_only=True)
    db.execute(delete(shelf_books).where(shelf_books.c.shelf_id == shelf.id, shelf_books.c.book_id == book_id))
    shelf.updated_at = utcnow()
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{shelf_id}/collections", status_code=status.HTTP_204_NO_CONTENT)
def add_collection(
    shelf_id: int,
    payload: ShelfCollectionAdd,
    user: CurrentUser,
    db: DbSession,
) -> Response:
    shelf = _shelf(db, user, shelf_id, owner_only=True)
    _add_items(
        shelf,
        ShelfItemsAdd(collection_ids=[payload.collection_id]),
        user,
        db,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{shelf_id}/collections/{collection_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_collection(
    shelf_id: int,
    collection_id: int,
    user: CurrentUser,
    db: DbSession,
) -> Response:
    shelf = _shelf(db, user, shelf_id, owner_only=True)
    db.execute(
        delete(shelf_collections).where(
            shelf_collections.c.shelf_id == shelf.id,
            shelf_collections.c.collection_id == collection_id,
        )
    )
    shelf.updated_at = utcnow()
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
