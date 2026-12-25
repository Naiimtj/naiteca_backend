"""SQLAlchemy ORM models.

Timestamps are stored as naive UTC datetimes; schemas serialise them with a
``Z`` suffix.
"""

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
    UniqueConstraint,
    false,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


book_authors = Table(
    "book_authors",
    Base.metadata,
    Column("book_id", ForeignKey("books.id", ondelete="CASCADE"), primary_key=True),
    Column("author_id", ForeignKey("authors.id", ondelete="CASCADE"), primary_key=True),
    Column("position", Integer, nullable=False, server_default="0"),
)

book_tags = Table(
    "book_tags",
    Base.metadata,
    Column("book_id", ForeignKey("books.id", ondelete="CASCADE"), primary_key=True),
    Column("tag_id", ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True),
)

user_libraries = Table(
    "user_libraries",
    Base.metadata,
    Column("user_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("library_id", ForeignKey("libraries.id", ondelete="CASCADE"), primary_key=True),
)

shelf_books = Table(
    "shelf_books",
    Base.metadata,
    Column("shelf_id", ForeignKey("shelves.id", ondelete="CASCADE"), primary_key=True),
    Column("book_id", ForeignKey("books.id", ondelete="CASCADE"), primary_key=True),
    Column("added_at", DateTime, nullable=False, default=utcnow),
)

shelf_collections = Table(
    "shelf_collections",
    Base.metadata,
    Column("shelf_id", ForeignKey("shelves.id", ondelete="CASCADE"), primary_key=True),
    Column("collection_id", ForeignKey("collections.id", ondelete="CASCADE"), primary_key=True),
    Column("added_at", DateTime, nullable=False, default=utcnow),
)

shelf_shares = Table(
    "shelf_shares",
    Base.metadata,
    Column("shelf_id", ForeignKey("shelves.id", ondelete="CASCADE"), primary_key=True),
    Column("user_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True),
)

user_follows = Table(
    "user_follows",
    Base.metadata,
    Column("follower_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("followed_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True),
    Column("created_at", DateTime, nullable=False, default=utcnow),
    Column("accepted_at", DateTime, nullable=True),
    Column("share_reading", Boolean, nullable=False, default=True, server_default=true()),
    Column("share_read", Boolean, nullable=False, default=True, server_default=true()),
    CheckConstraint("follower_id <> followed_id", name="ck_user_follows_not_self"),
)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(255), unique=True)
    bio: Mapped[str | None] = mapped_column(String(500))
    avatar_color: Mapped[str] = mapped_column(String(16), default="amber", server_default="amber")
    # random token of the current UserAvatar, new on every upload; None without a photo
    avatar_version: Mapped[str | None] = mapped_column(String(16))
    theme: Mapped[str] = mapped_column(String(16), default="system", server_default="system")
    reader_theme: Mapped[str] = mapped_column(String(16), default="light", server_default="light")
    reader_font_size: Mapped[int] = mapped_column(Integer, default=18, server_default="18")
    reader_margins: Mapped[int] = mapped_column(Integer, default=20, server_default="20")
    reader_line_height: Mapped[float] = mapped_column(Double, default=1.72, server_default="1.72")
    reader_font_family: Mapped[str] = mapped_column(String(24), default="newsreader", server_default="newsreader")
    reader_letter_spacing: Mapped[float] = mapped_column(Double, default=0, server_default="0")
    reader_brightness: Mapped[float] = mapped_column(Double, default=1, server_default="1")
    reader_bold: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    reader_word_spacing: Mapped[float] = mapped_column(Double, default=0, server_default="0")
    reader_paragraph_spacing: Mapped[float] = mapped_column(Double, default=0, server_default="0")
    reader_columns: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    reader_justify: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    reader_customization: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    reader_tap_to_turn: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # keys of the home page rows the user chose not to see
    home_hidden_sections: Mapped[list[str] | None] = mapped_column(JSON)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    can_download: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # when set, a non-admin only sees the libraries in `allowed_libraries`
    restrict_libraries: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true()
    )
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)

    allowed_libraries: Mapped[list["Library"]] = relationship(
        secondary=user_libraries, order_by="Library.id"
    )

    @property
    def library_ids(self) -> list[int]:
        return [library.id for library in self.allowed_libraries]


class Library(Base):
    __tablename__ = "libraries"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(140), unique=True)
    folder: Mapped[str] = mapped_column(String(255), unique=True)
    kind: Mapped[str] = mapped_column(String(16), default="books", server_default="books")
    description: Mapped[str | None] = mapped_column(String(500))
    is_visible: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    available: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    poster_file: Mapped[str | None] = mapped_column(String(512))
    poster_source_id: Mapped[int | None] = mapped_column(ForeignKey(
        "library_sources.id", ondelete="SET NULL", name="fk_library_poster_source", use_alter=True,
    ))
    poster_mtime: Mapped[float | None] = mapped_column(Double)
    poster_color: Mapped[str | None] = mapped_column(String(7))
    poster_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    book_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    collection_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_scanned_at: Mapped[datetime | None] = mapped_column(DateTime)
    # relative folder -> mtime cache used to skip re-reading unchanged directories on scan
    dir_mtimes: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    sources: Mapped[list["LibrarySource"]] = relationship(
        back_populates="library", foreign_keys="LibrarySource.library_id",
        order_by="LibrarySource.id", passive_deletes="all",
    )

    @property
    def read_only(self) -> bool:
        return self.folder.startswith(".nas-")


class LibrarySource(Base):
    __tablename__ = "library_sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(ForeignKey("libraries.id", ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(String(2048))
    url_hash: Mapped[str] = mapped_column(String(64), unique=True)
    username: Mapped[str] = mapped_column(String(255))
    password_encrypted: Mapped[str | None] = mapped_column(Text)
    available: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    error: Mapped[str | None] = mapped_column(String(512))
    book_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    collection_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_scanned_at: Mapped[datetime | None] = mapped_column(DateTime)
    # relative folder -> mtime cache used to skip unchanged remote directories on scan
    dir_mtimes: Mapped[dict | None] = mapped_column(JSON)

    library: Mapped[Library] = relationship(back_populates="sources", foreign_keys=[library_id])


class Collection(Base):
    __tablename__ = "collections"
    __table_args__ = (UniqueConstraint("library_id", "folder_hash", name="uq_collection_folder"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    sort_name: Mapped[str] = mapped_column(String(255), index=True)
    author_hint: Mapped[str | None] = mapped_column(String(255))
    folder: Mapped[str] = mapped_column(String(1024))
    folder_hash: Mapped[str] = mapped_column(String(40))
    search_text: Mapped[str] = mapped_column(String(1024), default="", server_default="")
    poster_file: Mapped[str | None] = mapped_column(String(1024))
    poster_source_id: Mapped[int | None] = mapped_column(ForeignKey(
        "library_sources.id", ondelete="SET NULL", name="fk_collection_poster_source",
    ))
    poster_mtime: Mapped[float | None] = mapped_column(Double)
    poster_color: Mapped[str | None] = mapped_column(String(7))
    poster_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # set while an admin-uploaded image (CollectionPoster) replaces the folder poster
    custom_poster_color: Mapped[str | None] = mapped_column(String(7))
    # "poster" or "page" for books without an image of their own; None follows the library kind
    cover_mode: Mapped[str | None] = mapped_column(String(16))
    # Admin-edited metadata; the scanner never touches these columns.
    authors: Mapped[list[str] | None] = mapped_column(JSON)
    genres: Mapped[list[str] | None] = mapped_column(JSON)
    first_published: Mapped[int | None] = mapped_column(Integer)
    # lastVolume / lastChapter of the finished series, to compare with the volumes owned
    total_volumes: Mapped[int | None] = mapped_column(Integer)
    total_chapters: Mapped[int | None] = mapped_column(Integer)
    # "ongoing", "completed", "hiatus" or "cancelled"
    status: Mapped[str | None] = mapped_column(String(16))
    language: Mapped[str | None] = mapped_column(String(16))
    description: Mapped[str | None] = mapped_column(Text)
    # MangaDex title the metadata was taken from, kept to credit the source
    mangadex_id: Mapped[str | None] = mapped_column(String(36))
    book_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    missing: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    library: Mapped[Library] = relationship()
    poster_source: Mapped[LibrarySource | None] = relationship(foreign_keys=[poster_source_id])


class Author(Base):
    __tablename__ = "authors"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    name_key: Mapped[str] = mapped_column(String(255), unique=True)
    sort_name: Mapped[str] = mapped_column(String(255), index=True)


class Tag(Base):
    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    name_key: Mapped[str] = mapped_column(String(120), unique=True)


class Book(Base):
    __tablename__ = "books"
    __table_args__ = (
        UniqueConstraint("library_id", "path_hash", name="uq_book_path"),
        Index("ix_books_library_missing", "library_id", "missing"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(ForeignKey("libraries.id", ondelete="CASCADE"))
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("library_sources.id", ondelete="CASCADE", name="fk_book_source"), index=True,
    )
    collection_id: Mapped[int | None] = mapped_column(
        ForeignKey("collections.id", ondelete="SET NULL"), index=True
    )
    relative_path: Mapped[str] = mapped_column(String(1024))
    path_hash: Mapped[str] = mapped_column(String(40))
    filename: Mapped[str] = mapped_column(String(512))
    format: Mapped[str] = mapped_column(String(16), index=True)
    file_size: Mapped[int] = mapped_column(BigInteger)
    file_mtime: Mapped[float] = mapped_column(Double)
    content_hash: Mapped[str | None] = mapped_column(String(40), index=True)
    sidecar_mtime: Mapped[float | None] = mapped_column(Double)

    title: Mapped[str] = mapped_column(String(512))
    sort_title: Mapped[str] = mapped_column(String(512), index=True)
    subtitle: Mapped[str | None] = mapped_column(String(255))
    author_sort: Mapped[str] = mapped_column(String(255), default="", server_default="")
    search_text: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    publisher: Mapped[str | None] = mapped_column(String(255))
    language: Mapped[str | None] = mapped_column(String(16), index=True)
    version_language: Mapped[str] = mapped_column(String(2), default="es", server_default="es")
    published: Mapped[str | None] = mapped_column(String(10))
    isbn: Mapped[str | None] = mapped_column(String(32))
    series_name: Mapped[str | None] = mapped_column(String(255))
    series_index: Mapped[float | None] = mapped_column(Double)
    # last number of a file that bundles several ("01-10 - ...")
    series_index_end: Mapped[float | None] = mapped_column(Double)
    page_count: Mapped[int | None] = mapped_column(Integer)
    contributors: Mapped[dict | None] = mapped_column(JSON)

    cover_source: Mapped[str | None] = mapped_column(String(16))
    cover_color: Mapped[str | None] = mapped_column(String(7))
    cover_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cover_mode: Mapped[str | None] = mapped_column(String(16))
    # set while an admin-uploaded cover (BookCover) exists
    custom_cover_color: Mapped[str | None] = mapped_column(String(7))
    metadata_locked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    missing: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    scanned_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    library: Mapped[Library] = relationship()
    source: Mapped[LibrarySource | None] = relationship()
    collection: Mapped[Collection | None] = relationship()
    authors: Mapped[list[Author]] = relationship(
        secondary=book_authors, order_by=book_authors.c.position, viewonly=True
    )
    tags: Mapped[list[Tag]] = relationship(secondary=book_tags, order_by=Tag.name, viewonly=True)

    @property
    def read_only(self) -> bool:
        return self.source_id is not None


class BookCover(Base):
    """Cover uploaded by an admin, kept in the database so backups include it."""

    __tablename__ = "book_covers"

    book_id: Mapped[int] = mapped_column(ForeignKey("books.id", ondelete="CASCADE"), primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary(16 * 1024 * 1024))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class CollectionPoster(Base):
    """Collection image uploaded by an admin, kept in the database so backups include it."""

    __tablename__ = "collection_posters"

    collection_id: Mapped[int] = mapped_column(
        ForeignKey("collections.id", ondelete="CASCADE"), primary_key=True
    )
    data: Mapped[bytes] = mapped_column(LargeBinary(16 * 1024 * 1024))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class UserAvatar(Base):
    """Profile photo uploaded by a user, kept in the database so backups include it."""

    __tablename__ = "user_avatars"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary(16 * 1024 * 1024))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class KoboDevice(Base):
    __tablename__ = "kobo_devices"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(80))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime)


class KoboDeviceBook(Base):
    __tablename__ = "kobo_device_books"

    device_id: Mapped[int] = mapped_column(
        ForeignKey("kobo_devices.id", ondelete="CASCADE"), primary_key=True
    )
    book_id: Mapped[int] = mapped_column(
        ForeignKey("books.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[str] = mapped_column(String(64))
    state_revision: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class KoboReadingState(Base):
    __tablename__ = "kobo_reading_states"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    book_id: Mapped[int] = mapped_column(
        ForeignKey("books.id", ondelete="CASCADE"), primary_key=True
    )
    progress_percent: Mapped[float] = mapped_column(Double)
    data: Mapped[dict | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class UserBookState(Base):
    __tablename__ = "user_book_states"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="unread", server_default="unread")
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    hidden_from_reading: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    reading_page: Mapped[int | None] = mapped_column(Integer)
    reading_total: Mapped[int | None] = mapped_column(Integer)
    bookmarks: Mapped[list[float] | None] = mapped_column(JSON)
    # overrides the reader's style for its collection
    reading_mode: Mapped[str | None] = mapped_column(String(16))
    # overrides the account's default reader font for this book
    reader_font_family: Mapped[str | None] = mapped_column(String(24))
    downloaded_at: Mapped[datetime | None] = mapped_column(DateTime)
    read_at: Mapped[datetime | None] = mapped_column(DateTime)
    # first marked reading or read; cleared when marked unread again
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class UserCollectionState(Base):
    __tablename__ = "user_collection_states"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    collection_id: Mapped[int] = mapped_column(
        ForeignKey("collections.id", ondelete="CASCADE"), primary_key=True
    )
    reading_mode: Mapped[str | None] = mapped_column(String(16))
    preferred_language: Mapped[str | None] = mapped_column(String(2))


class Shelf(Base):
    __tablename__ = "shelves"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_shelf_user_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str | None] = mapped_column(String(500))
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    owner: Mapped[User] = relationship()
    recipients: Mapped[list[User]] = relationship(
        secondary=shelf_shares, order_by="User.display_name, User.id", passive_deletes=True
    )


class ShelfExternalItem(Base):
    """A public-safe snapshot that points to an item hosted by another instance."""

    __tablename__ = "shelf_external_items"
    __table_args__ = (
        UniqueConstraint(
            "shelf_id", "item_type", "source_hash", name="uq_shelf_external_source"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    shelf_id: Mapped[int] = mapped_column(
        ForeignKey("shelves.id", ondelete="CASCADE"), index=True
    )
    item_type: Mapped[str] = mapped_column(String(16))
    source_hash: Mapped[str] = mapped_column(String(64))
    server_url: Mapped[str] = mapped_column(String(2048))
    server_alias: Mapped[str] = mapped_column(String(80))
    external_id: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(512))
    subtitle: Mapped[str | None] = mapped_column(String(255))
    authors: Mapped[list[str] | None] = mapped_column(JSON)
    library_kind: Mapped[str] = mapped_column(String(16))
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
