"""Pydantic request and response schemas."""

import re
from datetime import UTC, datetime
from typing import Annotated, Generic, Literal, TypeVar
from urllib.parse import urlsplit, urlunsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
    PlainSerializer,
    SecretStr,
    StringConstraints,
)
from pydantic_core import PydanticCustomError

T = TypeVar("T")


def _serialize_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _password(value: str) -> str:
    if len(value) < 8:
        raise PydanticCustomError("password", "La contraseña debe tener al menos 8 caracteres.")
    if len(value.encode("utf-8")) > 72:
        raise PydanticCustomError("password", "La contraseña no puede superar los 72 bytes.")
    if value.strip() != value:
        raise PydanticCustomError("password", "La contraseña no puede empezar ni terminar con espacios.")
    return value


def _blank_to_none(value: object) -> object:
    return None if isinstance(value, str) and not value.strip() else value


def _none_to_list(value: object) -> object:
    return [] if value is None else value


def _external_server_url(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError as exc:
        raise PydanticCustomError(
            "external_server_url", "El servidor remoto no tiene una URL válida."
        ) from exc
    scheme = parsed.scheme.lower()
    if (
        scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise PydanticCustomError(
            "external_server_url",
            "El servidor remoto debe usar HTTP o HTTPS sin credenciales ni parámetros.",
        )
    path = re.sub(r"/+$", "", parsed.path)
    path = re.sub(r"/api$", "", path, flags=re.IGNORECASE)
    return urlunsplit((scheme, parsed.netloc.lower(), path, "", "")).rstrip("/")


def _username(value: object) -> object:
    if not isinstance(value, str):
        return value
    value = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,31}", value):
        raise PydanticCustomError(
            "username",
            "El usuario debe tener entre 2 y 32 caracteres: letras sin acentos, números, punto o guiones.",
        )
    return value


UTCDateTime = Annotated[datetime, PlainSerializer(_serialize_datetime, return_type=str)]
Password = Annotated[str, AfterValidator(_password)]
OptionalEmail = Annotated[EmailStr | None, BeforeValidator(_blank_to_none)]
# Blank text becomes None first; limits go on the str type because on the whole union they crash with None.
Blankable = Annotated[T | None, BeforeValidator(_blank_to_none)]
Note = Blankable[Annotated[str, StringConstraints(max_length=500)]]
Username = Annotated[str, BeforeValidator(_username)]
DisplayName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
AvatarColor = Literal["amber", "rose", "violet", "sky", "emerald", "slate", "orange", "teal"]
Theme = Literal["system", "light", "dark"]
ReadStatus = Literal["unread", "reading", "read"]
LibraryKind = Literal["books", "comics"]
ReadingMode = Literal["western", "oriental", "webtoon"]
VersionLanguage = Literal["es", "en"]
CoverMode = Literal["poster", "page"]
CollectionStatus = Literal["ongoing", "completed", "hiatus", "cancelled"]
# "library:<id>" is the row with the latest books of that library
HomeSection = Annotated[
    str, StringConstraints(pattern=r"^(reading|collection_news|collections|library:[0-9]{1,10})$")
]
ExternalServerUrl = Annotated[
    str,
    StringConstraints(max_length=2048),
    AfterValidator(_external_server_url),
]


class Schema(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    size: int
    pages: int


# ----------------------------------------------------------------------- users
class UserRef(Schema):
    id: int
    username: str
    display_name: str
    avatar_color: str
    avatar_version: str | None


FollowStatus = Literal["none", "pending", "accepted"]


class FollowSharing(BaseModel):
    share_reading: bool
    share_read: bool


class FollowSharingUpdate(BaseModel):
    share_reading: bool | None = None
    share_read: bool | None = None


class UserSummary(UserRef):
    is_following: bool
    follow_status: FollowStatus
    follower_status: FollowStatus
    activity_sharing: FollowSharing | None
    follower_sharing: FollowSharing | None


class UserReadingStats(BaseModel):
    books_read: int
    comics_read: int
    estimated_reading_minutes: int | None
    unestimated_count: int


ReaderFontFamily = Literal[
    "book", "newsreader", "literata", "lora", "atkinson", "georgia"
]
ReaderTheme = Literal[
    "original", "quiet", "paper", "bold", "calm", "focus", "light", "dark"
]


class UserOut(Schema):
    id: int
    username: str
    display_name: str
    email: str | None
    bio: str | None
    avatar_color: str
    avatar_version: str | None
    theme: str
    reader_theme: ReaderTheme
    reader_font_size: int
    reader_margins: int
    reader_line_height: float
    reader_font_family: ReaderFontFamily
    reader_letter_spacing: float
    reader_brightness: float
    reader_bold: bool
    reader_word_spacing: float
    reader_paragraph_spacing: float
    reader_columns: int
    reader_justify: bool
    reader_customization: bool
    reader_tap_to_turn: bool
    home_hidden_sections: Annotated[list[str], BeforeValidator(_none_to_list)]
    is_admin: bool
    can_download: bool
    must_change_password: bool
    created_at: UTCDateTime
    last_login_at: UTCDateTime | None


class AdminUserOut(UserOut):
    is_active: bool
    restrict_libraries: bool
    library_ids: list[int]
    updated_at: UTCDateTime


class ProfileUpdate(BaseModel):
    display_name: DisplayName | None = None
    email: OptionalEmail = None
    bio: Note = None
    avatar_color: AvatarColor | None = None
    theme: Theme | None = None
    reader_theme: ReaderTheme | None = None
    reader_font_size: int | None = Field(default=None, ge=14, le=26)
    reader_margins: int | None = Field(default=None, ge=0, le=48)
    reader_line_height: float | None = Field(default=None, ge=1.2, le=2.4, allow_inf_nan=False)
    reader_font_family: ReaderFontFamily | None = None
    reader_letter_spacing: float | None = Field(default=None, ge=0, le=0.12, allow_inf_nan=False)
    reader_brightness: float | None = Field(default=None, ge=0.5, le=1, allow_inf_nan=False)
    reader_bold: bool | None = None
    reader_word_spacing: float | None = Field(default=None, ge=0, le=0.3, allow_inf_nan=False)
    reader_paragraph_spacing: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    reader_columns: int | None = Field(default=None, ge=0, le=2)
    reader_justify: bool | None = None
    reader_customization: bool | None = None
    reader_tap_to_turn: bool | None = None
    home_hidden_sections: Annotated[list[HomeSection], Field(max_length=200)] | None = None


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: Password


class UserCreate(BaseModel):
    username: Username
    display_name: DisplayName
    email: OptionalEmail = None
    password: Password
    is_admin: bool = False
    can_download: bool = True
    restrict_libraries: bool = False
    library_ids: list[int] = Field(default_factory=list, max_length=1000)
    must_change_password: bool = True


class UserUpdate(BaseModel):
    username: Username | None = None
    display_name: DisplayName | None = None
    email: OptionalEmail = None
    is_admin: bool | None = None
    is_active: bool | None = None
    can_download: bool | None = None
    restrict_libraries: bool | None = None
    library_ids: list[int] | None = Field(default=None, max_length=1000)


class PasswordReset(BaseModel):
    new_password: Password
    must_change_password: bool = True


class MeStats(BaseModel):
    read: int
    reading: int
    favorites: int
    shelves: int
    downloads: int


class KoboDeviceCreate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class KoboDeviceOut(Schema):
    id: int
    name: str
    created_at: UTCDateTime
    last_sync_at: UTCDateTime | None
    shelf_book_count: int
    synced_book_count: int


class KoboDeviceCreated(KoboDeviceOut):
    token: str
    sync_url: str
    shelf_id: int


# -------------------------------------------------------------------- catalog
class ImageRef(BaseModel):
    available: bool
    version: int
    color: str | None


class LibraryRef(Schema):
    id: int
    name: str
    slug: str
    kind: LibraryKind
    read_only: bool = False


class LibraryOut(LibraryRef):
    description: str | None
    book_count: int
    collection_count: int
    oneshot_count: int = 0
    poster: ImageRef
    last_scanned_at: UTCDateTime | None


class LibraryAdminOut(LibraryOut):
    folder: str
    is_visible: bool
    sort_order: int
    available: bool


class LibraryUpdate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] | None = None
    kind: LibraryKind | None = None
    description: Note = None
    is_visible: bool | None = None
    sort_order: int | None = Field(default=None, ge=0, le=1000)


class LibrarySourceConnection(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    password: SecretStr | None = Field(default=None, max_length=1024)


class LibrarySourceSave(LibrarySourceConnection):
    library_id: int | None = Field(default=None, ge=1)
    name: DisplayName | None = None
    kind: LibraryKind = "books"


class LibrarySourceOut(BaseModel):
    id: int
    library_id: int
    name: str
    kind: LibraryKind
    url: str
    username: str
    has_password: bool
    available: bool
    error: str | None
    book_count: int
    collection_count: int
    last_scanned_at: UTCDateTime | None


class LibrarySourceCheckOut(BaseModel):
    url: str
    folders: list[str]
    book_files: int


class NamedRef(Schema):
    id: int
    name: str


class BookState(BaseModel):
    status: ReadStatus = "unread"
    is_favorite: bool = False
    hidden_from_reading: bool = False
    reading_page: int | None = None
    reading_total: int | None = None
    bookmarks: list[float] = Field(default_factory=list)
    reading_mode: ReadingMode | None = None
    reader_font_family: ReaderFontFamily | None = None
    downloaded_at: UTCDateTime | None = None
    read_at: UTCDateTime | None = None


class CoverPlaceholder(BaseModel):
    """Poster a comic without a cover of its own shows (blurred, with its number).

    It is the collection image or, if the collection has none, the cover of volume `book_id`.
    """

    collection_id: int
    poster: ImageRef
    book_id: int | None


class BookSummary(BaseModel):
    id: int
    title: str
    subtitle: str | None
    authors: list[NamedRef]
    format: str
    series_index: float | None
    series_index_end: float | None
    version_language: VersionLanguage
    collection: NamedRef | None
    library: LibraryRef
    cover: ImageRef
    placeholder: CoverPlaceholder | None
    state: BookState
    added_at: UTCDateTime


class ReadingActivityBook(BookSummary):
    activity_at: UTCDateTime | None


class BookLink(BaseModel):
    id: int
    title: str
    series_index: float | None
    series_index_end: float | None


class BookNeighbors(BaseModel):
    previous: BookLink | None
    next: BookLink | None


class BookEdition(BaseModel):
    id: int
    version_language: VersionLanguage


class BookDetail(BookSummary):
    editions: list[BookEdition]
    description: str | None
    publisher: str | None
    language: str | None
    published: str | None
    isbn: str | None
    series_name: str | None
    page_count: int | None
    contributors: dict[str, list[str]]
    tags: list[NamedRef]
    filename: str
    file_size: int
    format_label: str
    preview_kind: str | None
    can_download: bool
    shelves: list[int]
    neighbors: BookNeighbors
    metadata_locked: bool
    cover_source: Literal["upload", "sidecar", "embedded"] | None
    cover_mode: CoverMode | None
    collection_cover_mode: CoverMode | None
    collection_reading_mode: ReadingMode | None
    updated_at: UTCDateTime


class CoverPeek(BaseModel):
    id: int
    title: str
    series_index: float | None
    series_index_end: float | None
    cover: ImageRef
    placeholder: CoverPlaceholder | None


class CollectionSummary(BaseModel):
    id: int
    name: str
    author: str | None
    book_count: int
    read_count: int
    available_languages: list[VersionLanguage]
    selected_language: VersionLanguage
    library: LibraryRef
    poster: ImageRef
    preview: list[CoverPeek]
    updated_at: UTCDateTime


class CollectionDetail(CollectionSummary):
    poster_source: Literal["upload", "folder"] | None
    cover_mode: CoverMode
    reading_mode: ReadingMode | None
    authors: list[str]
    genres: list[str]
    first_published: int | None
    status: CollectionStatus | None
    total_volumes: int | None
    total_chapters: int | None
    owned_volumes: int
    availability: Literal["available", "partial"] | None
    language: str | None
    description: str | None
    mangadex_url: str | None
    download_size: int
    shelves: list[int]
    books: list[BookSummary]


class CollectionState(BaseModel):
    reading_mode: ReadingMode | None


class CollectionStateUpdate(BaseModel):
    reading_mode: ReadingMode | None = None
    language: VersionLanguage | None = None


class AuthorOut(BaseModel):
    id: int
    name: str
    book_count: int


class FacetItem(BaseModel):
    value: str
    label: str
    count: int


class Facets(BaseModel):
    authors: list[FacetItem]
    tags: list[FacetItem]
    genres: list[FacetItem]
    formats: list[FacetItem]
    languages: list[FacetItem]


class SearchResults(BaseModel):
    books: list[BookSummary]
    collections: list[CollectionSummary]
    authors: list[AuthorOut]


class HomeShelf(BaseModel):
    library: LibraryRef
    books: list[BookSummary]


class HomeStats(BaseModel):
    books: int
    collections: int
    read: int
    favorites: int


class HomeOut(BaseModel):
    reading: list[BookSummary]
    # unread books that reached a collection after the user started it
    collection_news: list[BookSummary]
    recent: list[HomeShelf]
    collections: list[CollectionSummary]
    stats: HomeStats


class StateUpdate(BaseModel):
    status: ReadStatus | None = None
    is_favorite: bool | None = None
    hidden_from_reading: bool | None = None
    reading_page: int | None = Field(default=None, ge=1, le=100000)
    reading_total: int | None = Field(default=None, ge=1, le=100000)
    bookmarks: Annotated[
        list[Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]],
        Field(max_length=200),
    ] | None = None
    # null clears the book's own style so it follows its collection again
    reading_mode: ReadingMode | None = None
    # null follows the account's default reader font
    reader_font_family: ReaderFontFamily | None = None


class BookDeletion(BaseModel):
    book_ids: list[int] = Field(min_length=1, max_length=500)


class DeletionFailure(BaseModel):
    id: int
    title: str | None
    detail: str


class DeletionResult(BaseModel):
    deleted: list[int]
    failed: list[DeletionFailure]


class DeletionProgress(BaseModel):
    active: bool
    processed: int
    total: int


# -------------------------------------------------------------------- shelves
class ShelfOwner(BaseModel):
    id: int
    display_name: str


class ShelfSummary(BaseModel):
    id: int
    name: str
    description: str | None
    is_public: bool
    visibility: Literal["private", "public", "shared"]
    shared_with: list[UserRef]
    is_owner: bool
    owner: ShelfOwner
    book_count: int
    collection_count: int
    preview: list[CoverPeek]
    updated_at: UTCDateTime


class ShelfExternalItemOut(BaseModel):
    id: int
    item_type: Literal["book", "collection"]
    server_url: str
    server_alias: str
    external_id: int
    title: str
    subtitle: str | None
    authors: list[str]
    library_kind: LibraryKind
    added_at: UTCDateTime


class ShelfDetail(ShelfSummary):
    books: list[BookSummary]
    collections: list[CollectionSummary]
    external_items: list[ShelfExternalItemOut]


ShelfName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
SharedUserIds = Annotated[list[Annotated[int, Field(gt=0)]], Field(max_length=100)]


class ShelfCreate(BaseModel):
    name: ShelfName
    description: Note = None
    is_public: bool = False
    shared_user_ids: SharedUserIds = Field(default_factory=list)


class ShelfUpdate(BaseModel):
    name: ShelfName | None = None
    description: Note = None
    is_public: bool | None = None
    shared_user_ids: SharedUserIds | None = None


class ShelfBookAdd(BaseModel):
    book_id: int


class ShelfCollectionAdd(BaseModel):
    collection_id: int


class ShelfItemsAdd(BaseModel):
    book_ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=1000)
    collection_ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=1000)


class ShelfItemsAdded(BaseModel):
    added_books: int
    added_collections: int


class ShelfExternalItemAdd(BaseModel):
    item_type: Literal["book", "collection"]
    server_url: ExternalServerUrl
    server_alias: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
    ]
    external_id: Annotated[int, Field(gt=0)]
    title: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)
    ]
    subtitle: Annotated[
        str | None, StringConstraints(max_length=255)
    ] = None
    authors: list[Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]] = Field(
        default_factory=list, max_length=50
    )
    library_kind: LibraryKind


class ShelfExternalItemsAdd(BaseModel):
    items: list[ShelfExternalItemAdd] = Field(max_length=1000)


class ShelfExternalItemsAdded(BaseModel):
    added_items: int


# ---------------------------------------------------------------------- admin
class ScanStatusOut(BaseModel):
    state: str
    started_at: UTCDateTime | None
    finished_at: UTCDateTime | None
    library: str | None
    processed: int
    total: int
    added: int
    updated: int
    removed: int
    errors: list[str]


class ScanRequest(BaseModel):
    library_id: int | None = None
    deep: bool = False


class LibraryStat(BaseModel):
    id: int
    name: str
    kind: str
    books: int
    collections: int
    size_bytes: int


class FormatStat(BaseModel):
    format: str
    label: str
    count: int
    size_bytes: int


class Totals(BaseModel):
    books: int
    collections: int
    authors: int
    size_bytes: int
    users: int
    missing: int


class StatsOut(BaseModel):
    libraries: list[LibraryStat]
    formats: list[FormatStat]
    totals: Totals


class BackupFile(BaseModel):
    tier: str
    name: str
    size_bytes: int
    created_at: UTCDateTime


class BackupRestore(BaseModel):
    confirm: str = Field(max_length=255, description="Nombre exacto del archivo que se va a restaurar.")


class BackupRestoreOut(BaseModel):
    restored: BackupFile
    safety_backup: BackupFile
    source_revision: str


class CoverModeUpdate(BaseModel):
    mode: CoverMode | None


Year = Annotated[int, Field(ge=1000, le=2100)]
Count = Annotated[int, Field(ge=1, le=100000)]


class CollectionMetadataUpdate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)] | None = None
    authors: Annotated[
        list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]],
        Field(max_length=30),
    ] | None = None
    genres: Annotated[
        list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]],
        Field(max_length=30),
    ] | None = None
    first_published: Year | None = None
    status: CollectionStatus | None = None
    total_volumes: Count | None = None
    total_chapters: Count | None = None
    language: Blankable[Annotated[str, StringConstraints(strip_whitespace=True, max_length=16)]] = None
    description: Blankable[Annotated[str, StringConstraints(strip_whitespace=True, max_length=8000)]] = None
    mangadex_id: Blankable[Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]] = None


class MetadataCandidate(BaseModel):
    id: str
    title: str
    spanish_title: str | None
    year: int | None
    status: CollectionStatus | None
    volumes: int | None
    chapters: int | None
    authors: list[str]
    genres: list[str]
    description: str | None
    description_language: Literal["es", "en"] | None
    url: str


class BookMetadataUpdate(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)] | None = None
    subtitle: Blankable[Annotated[str, StringConstraints(max_length=255)]] = None
    authors: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]] | None = None
    description: Blankable[Annotated[str, StringConstraints(max_length=8000)]] = None
    publisher: Blankable[Annotated[str, StringConstraints(max_length=255)]] = None
    language: Blankable[Annotated[str, StringConstraints(max_length=16)]] = None
    published: Blankable[Annotated[str, StringConstraints(pattern=r"^\d{4}(-\d{2}(-\d{2})?)?$")]] = None
    isbn: Blankable[Annotated[str, StringConstraints(max_length=32)]] = None
    series_index: float | None = Field(default=None, ge=0, le=100000)
    series_index_end: float | None = Field(default=None, ge=0, le=100000)
    tags: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]] | None = None
