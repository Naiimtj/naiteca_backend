"""Catalog queries and response assembly shared by the routers."""

from collections import defaultdict
from math import ceil

from fastapi import HTTPException, status
from sqlalchemy import Select, and_, case, distinct, exists, func, or_, select
from sqlalchemy.orm import Session, joinedload, load_only, selectinload

from app import formats
from app.models import (
    Author,
    Book,
    Collection,
    Library,
    LibrarySource,
    Shelf,
    ShelfExternalItem,
    Tag,
    User,
    UserBookState,
    UserCollectionState,
    book_authors,
    book_tags,
    shelf_books,
    shelf_collections,
    shelf_shares,
    user_libraries,
)
from app.services.text import name_key, normalize, sort_key

BOOK_OPTIONS = (selectinload(Book.authors), joinedload(Book.collection), joinedload(Book.library))
READER_OPTIONS = (
    load_only(
        Book.library_id, Book.source_id, Book.collection_id, Book.version_language,
        Book.relative_path, Book.format, Book.file_size, Book.file_mtime,
    ),
    joinedload(Book.source).load_only(LibrarySource.url, LibrarySource.username, LibrarySource.password_encrypted),
)
MAX_TERMS = 8
ONESHOT_COLLECTION_PREFIX = "_oneshots/"


def oneshot_collection_filter(column):
    return func.lower(column).startswith(ONESHOT_COLLECTION_PREFIX, autoescape=True)


def image_ref(available: bool, version: int, color: str | None) -> dict:
    return {"available": available, "version": version, "color": color}


def library_ref(library: Library) -> dict:
    return {
        "id": library.id, "name": library.name, "slug": library.slug, "kind": library.kind,
        "read_only": library.read_only,
    }


def terms(query: str | None) -> list[str]:
    return normalize(query).split()[:MAX_TERMS]


def visible(user: User):
    active = Library.deleted_at.is_(None)
    if user.is_admin:
        return active
    if not user.restrict_libraries:
        return and_(active, Library.is_visible.is_(True))
    granted = select(user_libraries.c.library_id).where(user_libraries.c.user_id == user.id)
    return and_(active, Library.is_visible.is_(True), Library.id.in_(granted))


def get_library(db: Session, user: User, slug: str) -> Library:
    library = db.scalar(select(Library).where(Library.slug == slug, visible(user)))
    if library is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Biblioteca no encontrada.")
    return library


def get_book(db: Session, user: User, book_id: int) -> Book:
    book = db.scalar(
        select(Book)
        .join(Library, Library.id == Book.library_id)
        .where(Book.id == book_id, Book.missing.is_(False), visible(user))
        .options(*BOOK_OPTIONS, selectinload(Book.tags))
    )
    if book is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Libro no encontrado.")
    return book


def get_collection(db: Session, user: User, collection_id: int) -> Collection:
    collection = db.scalar(
        select(Collection)
        .join(Library, Library.id == Collection.library_id)
        .where(Collection.id == collection_id, Collection.missing.is_(False), visible(user))
        .options(joinedload(Collection.library))
    )
    if collection is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Colección no encontrada.")
    return collection


# ---------------------------------------------------------------------- states
def states_for(db: Session, user: User, book_ids: list[int]) -> dict[int, UserBookState]:
    if not book_ids:
        return {}
    rows = db.scalars(
        select(UserBookState).where(UserBookState.user_id == user.id, UserBookState.book_id.in_(book_ids))
    )
    return {state.book_id: state for state in rows}


def state_dict(state: UserBookState | None) -> dict:
    if state is None:
        return {
            "status": "unread",
            "is_favorite": False,
            "hidden_from_reading": False,
            "bookmarks": [],
            "reading_mode": None,
            "reader_font_family": None,
        }
    return {
        "status": state.status,
        "is_favorite": state.is_favorite,
        "hidden_from_reading": state.hidden_from_reading,
        "reading_page": state.reading_page,
        "reading_total": state.reading_total,
        "bookmarks": state.bookmarks or [],
        "reading_mode": state.reading_mode,
        "reader_font_family": state.reader_font_family,
        "downloaded_at": state.downloaded_at,
        "read_at": state.read_at,
    }


def has_poster(collection: Collection) -> bool:
    return collection.custom_poster_color is not None or collection.poster_file is not None


def poster_ref(collection: Collection) -> dict:
    """The uploaded image beats the folder poster; both share poster_version."""
    color = collection.custom_poster_color or collection.poster_color
    return image_ref(has_poster(collection), collection.poster_version, color)


def collection_cover_mode(collection: Collection, kind: str) -> str:
    if collection.cover_mode:
        return collection.cover_mode
    # Page one of a comic is rarely its cover, so comics default to the poster.
    return "poster" if kind == "comics" and has_poster(collection) else "page"


def own_cover(book: Book) -> dict:
    """The admin upload beats the scanned sidecar or embedded image."""
    if book.custom_cover_color is not None:
        return image_ref(True, book.cover_version, book.custom_cover_color)
    return image_ref(book.cover_source is not None, book.cover_version, book.cover_color)


def shows_poster(book: Book) -> bool:
    """Uploaded and sidecar images always win; otherwise the book, then its collection, picks."""
    if book.collection is None or book.custom_cover_color is not None or book.cover_source == "sidecar":
        return False
    return (book.cover_mode or collection_cover_mode(book.collection, book.library.kind)) == "poster"


def poster_stand_ins(db: Session, books: list[Book]) -> dict[int, Book]:
    """Per collection without an image of its own, the first volume with a cover: the poster its comics blur."""
    ids = {book.collection_id for book in books if shows_poster(book) and not has_poster(book.collection)}
    if not ids:
        return {}
    ranked = (
        select(
            Book.id.label("book_id"),
            func.row_number()
            .over(partition_by=Book.collection_id, order_by=series_order())
            .label("position"),
        )
        .where(
            Book.collection_id.in_(ids), Book.missing.is_(False),
            or_(Book.custom_cover_color.is_not(None), Book.cover_source.is_not(None)),
        )
        .subquery()
    )
    found = db.scalars(select(Book).join(ranked, ranked.c.book_id == Book.id).where(ranked.c.position == 1))
    return {book.collection_id: book for book in found}


def cover_fields(book: Book, stand_ins: dict[int, Book]) -> dict:
    """`cover` is the book's own image; a `placeholder` replaces it with a poster under the number."""
    placeholder = None
    if shows_poster(book):
        collection = book.collection
        if has_poster(collection):
            placeholder = {"collection_id": collection.id, "poster": poster_ref(collection), "book_id": None}
        elif (stand_in := stand_ins.get(collection.id)) is not None:
            placeholder = {"collection_id": collection.id, "poster": own_cover(stand_in), "book_id": stand_in.id}
    return {"cover": own_cover(book), "placeholder": placeholder}


def book_summary(book: Book, state: UserBookState | None, stand_ins: dict[int, Book]) -> dict:
    return {
        "id": book.id,
        "title": book.title,
        "subtitle": book.subtitle,
        "authors": [{"id": author.id, "name": author.name} for author in book.authors],
        "format": book.format,
        "series_index": book.series_index,
        "series_index_end": book.series_index_end,
        "version_language": book.version_language,
        "collection": (
            {"id": book.collection.id, "name": book.collection.name} if book.collection else None
        ),
        "library": library_ref(book.library),
        **cover_fields(book, stand_ins),
        "state": state_dict(state),
        "added_at": book.added_at,
    }


def summaries(db: Session, user: User, books: list[Book]) -> list[dict]:
    states = states_for(db, user, [book.id for book in books])
    stand_ins = poster_stand_ins(db, books)
    return [book_summary(book, states.get(book.id), stand_ins) for book in books]


def cover_peek(book: Book, stand_ins: dict[int, Book]) -> dict:
    return {
        "id": book.id,
        "title": book.title,
        "series_index": book.series_index,
        "series_index_end": book.series_index_end,
        **cover_fields(book, stand_ins),
    }


# ----------------------------------------------------------------------- books
def book_select(
    user: User,
    *,
    library_id: int | None = None,
    collection_id: int | None = None,
    oneshots: bool = False,
    query: str | None = None,
    author_id: int | None = None,
    tag_id: int | None = None,
    fmt: str | None = None,
    language: str | None = None,
    version_language: str | None = None,
    oneshot_languages: dict[int, str] | None = None,
    read_status: str | None = None,
    favorite: bool | None = None,
    shelf_id: int | None = None,
    exclude_comic_volumes: bool = False,
) -> Select:
    statement = (
        select(Book)
        .join(Library, Library.id == Book.library_id)
        .where(Book.missing.is_(False), visible(user))
    )
    if library_id is not None:
        statement = statement.where(Book.library_id == library_id)
    if collection_id is not None:
        statement = statement.where(Book.collection_id == collection_id)
    if exclude_comic_volumes:
        statement = statement.where(Library.kind != "comics")
    if oneshots:
        statement = statement.where(oneshot_book_scope(oneshot_languages or {}))
    for term in terms(query):
        statement = statement.where(Book.search_text.contains(term, autoescape=True))
    if author_id is not None:
        statement = statement.where(
            exists().where(book_authors.c.book_id == Book.id, book_authors.c.author_id == author_id)
        )
    if tag_id is not None:
        statement = statement.where(
            exists().where(book_tags.c.book_id == Book.id, book_tags.c.tag_id == tag_id)
        )
    if fmt:
        statement = statement.where(Book.format == fmt)
    if language:
        statement = statement.where(Book.language == language)
    if version_language:
        statement = statement.where(Book.version_language == version_language)
    if read_status or favorite:
        statement = statement.outerjoin(
            UserBookState, and_(UserBookState.book_id == Book.id, UserBookState.user_id == user.id)
        )
        if read_status == "unread":
            statement = statement.where(or_(UserBookState.status.is_(None), UserBookState.status == "unread"))
        elif read_status:
            statement = statement.where(UserBookState.status == read_status)
        if favorite:
            statement = statement.where(UserBookState.is_favorite.is_(True))
    if shelf_id is not None:
        statement = statement.join(
            shelf_books, and_(shelf_books.c.book_id == Book.id, shelf_books.c.shelf_id == shelf_id)
        )
    return statement


def series_order() -> list:
    return [Book.series_index.is_(None), Book.series_index, Book.sort_title, Book.id]


def series_filter(book: Book):
    return and_(
        Book.library_id == book.library_id,
        Book.collection_id == book.collection_id,
        Book.version_language == book.version_language,
        Book.missing.is_(False),
    )


def next_in_series(db: Session, book: Book) -> Book | None:
    siblings = select(
        Book.id, func.lead(Book.id).over(order_by=series_order()).label("next_id"),
    ).where(series_filter(book)).subquery()
    return db.scalar(
        select(Book)
        .join(siblings, siblings.c.next_id == Book.id)
        .where(siblings.c.id == book.id)
        .options(*READER_OPTIONS)
    )


def sort_books(statement: Select, sort: str, order: str) -> Select:
    descending = order == "desc"
    if sort == "added":
        columns = [Book.added_at, Book.id]
    elif sort == "author":
        columns = [Book.author_sort, Book.sort_title, Book.id]
    elif sort == "published":
        columns = [Book.published, Book.sort_title, Book.id]
    elif sort == "series":
        statement = statement.outerjoin(Collection, Collection.id == Book.collection_id)
        return statement.order_by(Collection.sort_name, *series_order())
    else:
        columns = [Book.sort_title, Book.id]
    return statement.order_by(*[column.desc() if descending else column.asc() for column in columns])


def paginate_books(db: Session, user: User, statement: Select, page: int, size: int) -> dict:
    total = db.scalar(select(func.count()).select_from(statement.order_by(None).subquery())) or 0
    books = list(
        db.scalars(statement.options(*BOOK_OPTIONS).offset((page - 1) * size).limit(size)).unique()
    )
    return {
        "items": summaries(db, user, books),
        "total": total,
        "page": page,
        "size": size,
        "pages": ceil(total / size) if total else 0,
    }


# ----------------------------------------------------------------- collections
def collection_select(user: User, *, library_id: int | None = None, query: str | None = None) -> Select:
    statement = (
        select(Collection)
        .join(Library, Library.id == Collection.library_id)
        .where(
            Collection.missing.is_(False),
            ~oneshot_collection_filter(Collection.folder),
            visible(user),
        )
    )
    if library_id is not None:
        statement = statement.where(Collection.library_id == library_id)
    for term in terms(query):
        statement = statement.where(Collection.search_text.contains(term, autoescape=True))
    return statement


def _collection_json_has_genre(db: Session, genre: str):
    if db.get_bind().dialect.name == "mysql":
        return func.json_contains(Collection.genres, func.json_quote(genre)) == 1
    entries = func.json_each(Collection.genres).table_valued("value")
    return select(entries.c.value).where(entries.c.value == genre).exists()


def _book_has_tag_genre(genre: str):
    return (
        select(book_tags.c.book_id)
        .join(Tag, Tag.id == book_tags.c.tag_id)
        .where(book_tags.c.book_id == Book.id, Tag.name_key == name_key(genre))
        .exists()
    )


def collection_has_genre(db: Session, genre: str):
    tagged_volume = select(Book.id).where(
        Book.collection_id == Collection.id,
        Book.missing.is_(False),
        _book_has_tag_genre(genre),
    ).exists()
    return or_(_collection_json_has_genre(db, genre), tagged_volume)


def book_has_genre(db: Session, genre: str):
    inherited = select(Collection.id).where(
        Collection.id == Book.collection_id,
        _collection_json_has_genre(db, genre),
    ).exists()
    return or_(inherited, _book_has_tag_genre(genre))


def _genre_facets(rows) -> list[dict]:
    labels: dict[str, str] = {}
    owners: dict[str, set[int]] = defaultdict(set)
    for owner_id, values in rows:
        candidates = values if isinstance(values, list) else [values]
        for value in candidates:
            if owner_id is None or not isinstance(value, str) or not value.strip():
                continue
            label = value.strip()
            key = label.casefold()
            labels.setdefault(key, label)
            owners[key].add(owner_id)
    return [
        {"value": labels[key], "label": labels[key], "count": len(owners[key])}
        for key in sorted(owners, key=lambda item: normalize(labels[item]))
    ]


def collection_genre_facets(db: Session, user: User, library_id: int) -> list[dict]:
    rows = list(
        db.execute(
            collection_select(user, library_id=library_id).with_only_columns(
                Collection.id, Collection.genres
            )
        )
    )
    rows.extend(
        db.execute(
            select(Book.collection_id, Tag.name)
            .join(book_tags, book_tags.c.book_id == Book.id)
            .join(Tag, Tag.id == book_tags.c.tag_id)
            .join(Collection, Collection.id == Book.collection_id)
            .join(Library, Library.id == Collection.library_id)
            .where(
                Collection.library_id == library_id,
                Collection.missing.is_(False),
                ~oneshot_collection_filter(Collection.folder),
                Library.kind == "comics",
                Book.missing.is_(False),
                visible(user),
            )
        )
    )
    return _genre_facets(rows)


def book_genre_facets(db: Session, user: User, library_id: int) -> list[dict]:
    active = and_(Book.library_id == library_id, Book.missing.is_(False), visible(user))
    rows = list(
        db.execute(
            select(Book.id, Collection.genres)
            .join(Library, Library.id == Book.library_id)
            .outerjoin(Collection, Collection.id == Book.collection_id)
            .where(active)
        )
    )
    rows.extend(
        db.execute(
            select(Book.id, Tag.name)
            .join(Library, Library.id == Book.library_id)
            .join(book_tags, book_tags.c.book_id == Book.id)
            .join(Tag, Tag.id == book_tags.c.tag_id)
            .where(active)
        )
    )
    return _genre_facets(rows)


def latest_addition():
    return (
        select(func.max(Book.added_at))
        .where(Book.collection_id == Collection.id, Book.missing.is_(False))
        .scalar_subquery()
    )


def collection_language_info(
    db: Session, user: User, collection_ids: list[int],
) -> tuple[dict[int, str], dict[int, list[str]]]:
    if not collection_ids:
        return {}, {}
    available: dict[int, set[str]] = defaultdict(set)
    for collection_id, language in db.execute(
        select(Book.collection_id, Book.version_language).where(
            Book.collection_id.in_(collection_ids), Book.missing.is_(False),
        ).distinct()
    ):
        available[collection_id].add(language)
    preferences = {
        state.collection_id: state.preferred_language
        for state in db.scalars(select(UserCollectionState).where(
            UserCollectionState.user_id == user.id,
            UserCollectionState.collection_id.in_(collection_ids),
        ))
    }
    language_order = {"es": 0, "en": 1}
    available_languages = {
        collection_id: sorted(
            available.get(collection_id) or {"es"},
            key=lambda value: language_order.get(value, 2),
        )
        for collection_id in collection_ids
    }
    selected_languages = {
        collection_id: (
            preferences.get(collection_id)
            if preferences.get(collection_id) in languages
            else "es" if "es" in languages else languages[0]
        )
        for collection_id, languages in available_languages.items()
    }
    return selected_languages, available_languages


def oneshot_collection_languages(
    db: Session, user: User, library_id: int | None = None,
) -> dict[int, str]:
    statement = (
        select(Collection.id)
        .join(Library, Library.id == Collection.library_id)
        .where(
            Collection.missing.is_(False),
            oneshot_collection_filter(Collection.folder),
            visible(user),
        )
    )
    if library_id is not None:
        statement = statement.where(Collection.library_id == library_id)
    selected, _available = collection_language_info(db, user, list(db.scalars(statement)))
    return selected


def selected_collection_language(db: Session, user: User, collection_id: int) -> str:
    selected, _available = collection_language_info(db, user, [collection_id])
    return selected.get(collection_id, "es")


def book_editions(db: Session, book: Book) -> list[dict]:
    if book.collection_id is None or book.collection is None:
        return [{"id": book.id, "version_language": book.version_language}]
    statement = select(Book.id, Book.version_language).where(
        Book.collection_id == book.collection_id,
        Book.missing.is_(False),
    )
    if book.series_index is not None:
        statement = statement.where(Book.series_index == book.series_index)
        statement = statement.where(
            Book.series_index_end.is_(None)
            if book.series_index_end is None
            else Book.series_index_end == book.series_index_end
        )
    elif book.collection.folder.casefold().startswith(ONESHOT_COLLECTION_PREFIX):
        statement = statement.where(
            Book.series_index.is_(None), Book.series_index_end.is_(None)
        )
    else:
        statement = statement.where(Book.id == book.id)
    rows = db.execute(statement.order_by(Book.id)).all()
    by_language: dict[str, int] = {}
    for edition_id, language in rows:
        if language not in by_language or edition_id == book.id:
            by_language[language] = edition_id
    by_language.setdefault(book.version_language, book.id)
    language_order = {"es": 0, "en": 1}
    return [
        {"id": edition_id, "version_language": language}
        for language, edition_id in sorted(
            by_language.items(),
            key=lambda item: (language_order.get(item[0], 2), item[0]),
        )
    ]


def _selected_book_scope(selected: dict[int, str]):
    return or_(*(
        and_(Book.collection_id == collection_id, Book.version_language == language)
        for collection_id, language in selected.items()
    ))


def oneshot_book_scope(selected: dict[int, str]):
    if not selected:
        return Book.collection_id.is_(None)
    return or_(Book.collection_id.is_(None), _selected_book_scope(selected))


def collection_summaries(db: Session, user: User, collections: list[Collection]) -> list[dict]:
    ids = [collection.id for collection in collections]
    if not ids:
        return []
    selected, available = collection_language_info(db, user, ids)
    selected_scope = _selected_book_scope(selected)
    ranked = (
        select(
            Book.id.label("book_id"),
            func.row_number()
            .over(partition_by=Book.collection_id, order_by=series_order())
            .label("position"),
        )
        .where(Book.collection_id.in_(ids), Book.missing.is_(False), selected_scope)
        .subquery()
    )
    preview_books = list(
        db.scalars(
            select(Book).join(ranked, ranked.c.book_id == Book.id).where(ranked.c.position <= 3)
            .order_by(ranked.c.position)
        )
    )
    stand_ins = poster_stand_ins(db, preview_books)
    previews: dict[int, list[dict]] = defaultdict(list)
    authors: dict[int, str] = {}
    for book in preview_books:
        previews[book.collection_id].append(cover_peek(book, stand_ins))
    first_authors = db.execute(
        select(Book.collection_id, Author.name)
        .join(book_authors, book_authors.c.book_id == Book.id)
        .join(Author, Author.id == book_authors.c.author_id)
        .where(
            Book.collection_id.in_(ids), Book.missing.is_(False), selected_scope,
            book_authors.c.position == 0,
        )
        .order_by(*series_order())
    )
    for collection_id, name in first_authors:
        authors.setdefault(collection_id, name)
    read_counts = dict(
        db.execute(
            select(Book.collection_id, func.count())
            .join(UserBookState, UserBookState.book_id == Book.id)
            .where(
                Book.collection_id.in_(ids), Book.missing.is_(False), selected_scope,
                UserBookState.user_id == user.id, UserBookState.status == "read",
            )
            .group_by(Book.collection_id)
        ).all()
    )
    book_counts = dict(
        db.execute(
            select(Book.collection_id, func.count())
            .where(Book.collection_id.in_(ids), Book.missing.is_(False), selected_scope)
            .group_by(Book.collection_id)
        ).all()
    )
    return [
        {
            "id": collection.id,
            "name": collection.name,
            "author": (collection.authors[0] if collection.authors else None)
            or collection.author_hint or authors.get(collection.id),
            "book_count": book_counts.get(collection.id, 0),
            "read_count": read_counts.get(collection.id, 0),
            "available_languages": available[collection.id],
            "selected_language": selected[collection.id],
            "library": library_ref(collection.library),
            "poster": poster_ref(collection),
            "preview": previews.get(collection.id, []),
            "updated_at": collection.updated_at,
        }
        for collection in collections
    ]


def volume_availability(books: list[Book], total: int | None) -> tuple[int, str | None]:
    """Whole volume numbers the books cover, and whether they complete volumes 1..total."""
    owned: set[int] = set()
    for book in books:
        if book.series_index is None or book.series_index % 1:
            continue
        first = int(book.series_index)
        last = int(book.series_index_end) if book.series_index_end else first
        owned.update(range(first, min(max(last, first), first + 100000) + 1))
    if total is None:
        return len(owned), None
    wanted = set(range(1, total + 1))
    return len(owned & wanted), "available" if wanted <= owned else "partial"


# ---------------------------------------------------------------------- facets
def facets(db: Session, user: User, library_id: int) -> dict:
    active = and_(Book.library_id == library_id, Book.missing.is_(False))
    authors = db.execute(
        select(Author.id, Author.name, func.count(distinct(Book.id)))
        .join(book_authors, book_authors.c.author_id == Author.id)
        .join(Book, Book.id == book_authors.c.book_id)
        .where(active)
        .group_by(Author.id, Author.name, Author.sort_name)
        .order_by(Author.sort_name)
        .limit(500)
    ).all()
    tags = db.execute(
        select(Tag.id, Tag.name, func.count(distinct(Book.id)))
        .join(book_tags, book_tags.c.tag_id == Tag.id)
        .join(Book, Book.id == book_tags.c.book_id)
        .where(active)
        .group_by(Tag.id, Tag.name)
        .order_by(Tag.name)
        .limit(300)
    ).all()
    fmts = db.execute(
        select(Book.format, func.count()).where(active).group_by(Book.format).order_by(Book.format)
    ).all()
    languages = db.execute(
        select(Book.language, func.count())
        .where(active, Book.language.is_not(None))
        .group_by(Book.language)
        .order_by(Book.language)
    ).all()
    return {
        "authors": [{"value": str(key), "label": name, "count": count} for key, name, count in authors],
        "tags": [{"value": str(key), "label": name, "count": count} for key, name, count in tags],
        "genres": book_genre_facets(db, user, library_id),
        "formats": [
            {"value": fmt, "label": formats.FORMATS[fmt].label if fmt in formats.FORMATS else fmt.upper(), "count": count}
            for fmt, count in fmts
        ],
        "languages": [{"value": code, "label": code, "count": count} for code, count in languages],
    }


# ---------------------------------------------------------------------- search
def search(db: Session, user: User, query: str) -> dict:
    words = terms(query)
    if not words:
        return {"books": [], "collections": [], "authors": []}
    prefix = sort_key(query)
    books = list(
        db.scalars(
            book_select(user, query=query, exclude_comic_volumes=True)
            .order_by(Book.sort_title.startswith(prefix, autoescape=True).desc(), Book.sort_title)
            .options(*BOOK_OPTIONS)
            .limit(12)
        ).unique()
    )
    collections = list(
        db.scalars(
            collection_select(user, query=query)
            .options(joinedload(Collection.library))
            .order_by(Collection.sort_name)
            .limit(6)
        )
    )
    author_statement = (
        select(Author, func.count(distinct(Book.id)))
        .join(book_authors, book_authors.c.author_id == Author.id)
        .join(Book, Book.id == book_authors.c.book_id)
        .join(Library, Library.id == Book.library_id)
        .where(Book.missing.is_(False), visible(user))
        .group_by(Author.id)
        .order_by(Author.sort_name)
        .limit(6)
    )
    for word in words:
        author_statement = author_statement.where(Author.sort_name.contains(word, autoescape=True))
    authors = db.execute(author_statement).all()
    return {
        "books": summaries(db, user, books),
        "collections": collection_summaries(db, user, collections),
        "authors": [{"id": author.id, "name": author.name, "book_count": count} for author, count in authors],
    }


# ------------------------------------------------------------------------ home
def home(db: Session, user: User) -> dict:
    def by_state(condition, order_column) -> list[dict]:
        books = list(
            db.scalars(
                book_select(user)
                .join(UserBookState, and_(UserBookState.book_id == Book.id, UserBookState.user_id == user.id))
                .where(condition)
                .order_by(order_column.desc())
                .options(*BOOK_OPTIONS)
                .limit(12)
            ).unique()
        )
        return summaries(db, user, books)

    reading = by_state(
        and_(
            UserBookState.status == "reading",
            UserBookState.hidden_from_reading.is_(False),
        ),
        UserBookState.updated_at,
    )
    # A collection counts as started from the first volume the user marked reading or read.
    # Vanished volumes are left out: they are hidden, so they could never be marked unread again.
    started = (
        select(
            Book.collection_id, Book.version_language,
            func.min(UserBookState.started_at).label("started_at"),
        )
        .join(UserBookState, and_(UserBookState.book_id == Book.id, UserBookState.user_id == user.id))
        .where(
            Book.collection_id.is_not(None), Book.missing.is_(False),
            UserBookState.status.in_(("reading", "read")),
        )
        .group_by(Book.collection_id, Book.version_language)
        .subquery()
    )
    collection_news = list(
        db.scalars(
            book_select(user, read_status="unread")
            .join(
                started,
                and_(
                    started.c.collection_id == Book.collection_id,
                    started.c.version_language == Book.version_language,
                ),
            )
            .where(Book.added_at > started.c.started_at)
            # latest arrivals first, each collection in reading order
            .order_by(
                func.max(Book.added_at).over(partition_by=Book.collection_id).desc(),
                Book.collection_id,
                *series_order(),
            )
            .options(*BOOK_OPTIONS)
            .limit(14)
        ).unique()
    )
    libraries = db.scalars(
        select(Library).where(visible(user), Library.available.is_(True)).order_by(Library.sort_order, Library.name)
    )
    recent = []
    for library in libraries:
        books = list(
            db.scalars(
                book_select(user, library_id=library.id)
                .order_by(Book.added_at.desc(), Book.id.desc())
                .options(*BOOK_OPTIONS)
                .limit(14)
            ).unique()
        )
        if books:
            recent.append({"library": library_ref(library), "books": summaries(db, user, books)})
    collections = list(
        db.scalars(
            collection_select(user)
            .options(joinedload(Collection.library))
            .order_by(latest_addition().desc(), Collection.id.desc())
            .limit(12)
        )
    )
    counts = db.execute(
        select(
            func.sum(case((UserBookState.status == "read", 1), else_=0)),
            func.sum(case((UserBookState.is_favorite.is_(True), 1), else_=0)),
        )
        .join(Book, Book.id == UserBookState.book_id)
        .where(UserBookState.user_id == user.id, Book.missing.is_(False))
    ).one()
    total_books = db.scalar(select(func.count()).select_from(book_select(user).subquery())) or 0
    total_collections = db.scalar(select(func.count()).select_from(collection_select(user).subquery())) or 0
    return {
        "reading": reading,
        "collection_news": summaries(db, user, collection_news),
        "recent": recent,
        "collections": collection_summaries(db, user, collections),
        "stats": {
            "books": total_books,
            "collections": total_collections,
            "read": counts[0] or 0,
            "favorites": counts[1] or 0,
        },
    }


# --------------------------------------------------------------------- shelves
def shelf_visible(user: User):
    return or_(
        Shelf.user_id == user.id,
        Shelf.is_public.is_(True),
        exists().where(shelf_shares.c.shelf_id == Shelf.id, shelf_shares.c.user_id == user.id),
    )


def shelf_summaries(db: Session, user: User, shelves: list[Shelf]) -> list[dict]:
    ids = [shelf.id for shelf in shelves]
    if not ids:
        return []
    active_books = list(
        db.execute(
            select(shelf_books.c.shelf_id, Book)
            .join(Book, Book.id == shelf_books.c.book_id)
            .join(Library, Library.id == Book.library_id)
            .where(
                shelf_books.c.shelf_id.in_(ids),
                Book.missing.is_(False),
                visible(user),
            )
            .order_by(shelf_books.c.added_at.desc())
            .options(joinedload(Book.collection), joinedload(Book.library))
        )
    )
    active_collections = list(
        db.execute(
            select(shelf_collections.c.shelf_id, Collection)
            .join(Collection, Collection.id == shelf_collections.c.collection_id)
            .join(Library, Library.id == Collection.library_id)
            .where(
                shelf_collections.c.shelf_id.in_(ids),
                Collection.missing.is_(False),
                ~oneshot_collection_filter(Collection.folder),
                visible(user),
            )
            .order_by(shelf_collections.c.added_at.desc())
            .options(joinedload(Collection.library))
        )
    )
    book_counts: dict[int, int] = defaultdict(int)
    shown: dict[int, list[Book]] = defaultdict(list)
    for shelf_id, book in active_books:
        book_counts[shelf_id] += 1
        if len(shown[shelf_id]) < 3:
            shown[shelf_id].append(book)
    collection_counts: dict[int, int] = defaultdict(int)
    collections_by_shelf: dict[int, list[Collection]] = defaultdict(list)
    for shelf_id, collection in active_collections:
        collection_counts[shelf_id] += 1
        collections_by_shelf[shelf_id].append(collection)
    external_counts = db.execute(
        select(
            ShelfExternalItem.shelf_id,
            ShelfExternalItem.item_type,
            func.count(ShelfExternalItem.id),
        )
        .where(ShelfExternalItem.shelf_id.in_(ids))
        .group_by(ShelfExternalItem.shelf_id, ShelfExternalItem.item_type)
    )
    for shelf_id, item_type, count in external_counts:
        counts = book_counts if item_type == "book" else collection_counts
        counts[shelf_id] += count

    stand_ins = poster_stand_ins(
        db, [book for books in shown.values() for book in books]
    )
    previews = {
        shelf_id: [cover_peek(book, stand_ins) for book in books]
        for shelf_id, books in shown.items()
    }
    unique_collections = {
        collection.id: collection
        for collections in collections_by_shelf.values()
        for collection in collections
    }
    collection_preview = {
        summary["id"]: summary["preview"][0] if summary["preview"] else None
        for summary in collection_summaries(db, user, list(unique_collections.values()))
    }
    for shelf_id, collections in collections_by_shelf.items():
        shelf_preview = previews.setdefault(shelf_id, [])
        for collection in collections:
            peek = collection_preview.get(collection.id)
            if (
                len(shelf_preview) < 3
                and peek is not None
                and all(item["id"] != peek["id"] for item in shelf_preview)
            ):
                shelf_preview.append(peek)
    return [
        {
            "id": shelf.id,
            "name": shelf.name,
            "description": shelf.description,
            "is_public": shelf.is_public,
            "visibility": "public" if shelf.is_public else "shared" if shelf.recipients else "private",
            "shared_with": shelf.recipients if shelf.user_id == user.id else [],
            "is_owner": shelf.user_id == user.id,
            "owner": {"id": shelf.owner.id, "display_name": shelf.owner.display_name},
            "book_count": book_counts.get(shelf.id, 0),
            "collection_count": collection_counts.get(shelf.id, 0),
            "preview": previews.get(shelf.id, []),
            "updated_at": shelf.updated_at,
        }
        for shelf in shelves
    ]
