"""Initial schema: users, libraries, collections, books, authors, tags, states and shelves.

Revision ID: 0001_initial
Revises:
Create Date: 2026-09-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("display_name", sa.String(120), nullable=False),
        sa.Column("email", sa.String(255), nullable=True),
        sa.Column("bio", sa.String(500), nullable=True),
        sa.Column("avatar_color", sa.String(16), nullable=False, server_default="amber"),
        sa.Column("theme", sa.String(16), nullable=False, server_default="system"),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("can_download", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("must_change_password", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("last_login_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("username"),
        sa.UniqueConstraint("email"),
    )

    op.create_table(
        "libraries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("slug", sa.String(140), nullable=False),
        sa.Column("folder", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False, server_default="books"),
        sa.Column("description", sa.String(500), nullable=True),
        sa.Column("is_visible", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("poster_file", sa.String(512), nullable=True),
        sa.Column("poster_mtime", sa.Double(), nullable=True),
        sa.Column("poster_color", sa.String(7), nullable=True),
        sa.Column("poster_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("book_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("collection_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_scanned_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("slug"),
        sa.UniqueConstraint("folder"),
    )

    op.create_table(
        "collections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("library_id", sa.Integer(), sa.ForeignKey("libraries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("sort_name", sa.String(255), nullable=False),
        sa.Column("author_hint", sa.String(255), nullable=True),
        sa.Column("folder", sa.String(1024), nullable=False),
        sa.Column("folder_hash", sa.String(40), nullable=False),
        sa.Column("search_text", sa.String(1024), nullable=False, server_default=""),
        sa.Column("poster_file", sa.String(1024), nullable=True),
        sa.Column("poster_mtime", sa.Double(), nullable=True),
        sa.Column("poster_color", sa.String(7), nullable=True),
        sa.Column("poster_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("book_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("missing", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("library_id", "folder_hash", name="uq_collection_folder"),
    )
    op.create_index(op.f("ix_collections_library_id"), "collections", ["library_id"])
    op.create_index(op.f("ix_collections_sort_name"), "collections", ["sort_name"])

    op.create_table(
        "authors",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("name_key", sa.String(255), nullable=False),
        sa.Column("sort_name", sa.String(255), nullable=False),
        sa.UniqueConstraint("name_key"),
    )
    op.create_index(op.f("ix_authors_sort_name"), "authors", ["sort_name"])

    op.create_table(
        "tags",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("name_key", sa.String(120), nullable=False),
        sa.UniqueConstraint("name_key"),
    )

    op.create_table(
        "books",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("library_id", sa.Integer(), sa.ForeignKey("libraries.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "collection_id", sa.Integer(), sa.ForeignKey("collections.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("relative_path", sa.String(1024), nullable=False),
        sa.Column("path_hash", sa.String(40), nullable=False),
        sa.Column("filename", sa.String(512), nullable=False),
        sa.Column("format", sa.String(16), nullable=False),
        sa.Column("file_size", sa.BigInteger(), nullable=False),
        sa.Column("file_mtime", sa.Double(), nullable=False),
        sa.Column("content_hash", sa.String(40), nullable=True),
        sa.Column("sidecar_mtime", sa.Double(), nullable=True),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("sort_title", sa.String(512), nullable=False),
        sa.Column("subtitle", sa.String(255), nullable=True),
        sa.Column("author_sort", sa.String(255), nullable=False, server_default=""),
        sa.Column("search_text", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("publisher", sa.String(255), nullable=True),
        sa.Column("language", sa.String(16), nullable=True),
        sa.Column("published", sa.String(10), nullable=True),
        sa.Column("isbn", sa.String(32), nullable=True),
        sa.Column("series_name", sa.String(255), nullable=True),
        sa.Column("series_index", sa.Double(), nullable=True),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("contributors", sa.JSON(), nullable=True),
        sa.Column("cover_source", sa.String(16), nullable=True),
        sa.Column("cover_color", sa.String(7), nullable=True),
        sa.Column("cover_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("metadata_locked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("missing", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("added_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("scanned_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("library_id", "path_hash", name="uq_book_path"),
    )
    op.create_index("ix_books_library_missing", "books", ["library_id", "missing"])
    op.create_index(op.f("ix_books_collection_id"), "books", ["collection_id"])
    op.create_index(op.f("ix_books_format"), "books", ["format"])
    op.create_index(op.f("ix_books_content_hash"), "books", ["content_hash"])
    op.create_index(op.f("ix_books_sort_title"), "books", ["sort_title"])
    op.create_index(op.f("ix_books_language"), "books", ["language"])
    op.create_index(op.f("ix_books_added_at"), "books", ["added_at"])

    op.create_table(
        "book_authors",
        sa.Column("book_id", sa.Integer(), sa.ForeignKey("books.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("author_id", sa.Integer(), sa.ForeignKey("authors.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
    )

    op.create_table(
        "book_tags",
        sa.Column("book_id", sa.Integer(), sa.ForeignKey("books.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tag_id", sa.Integer(), sa.ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True),
    )

    op.create_table(
        "user_book_states",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("book_id", sa.Integer(), sa.ForeignKey("books.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="unread"),
        sa.Column("is_favorite", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_viewed_at", sa.DateTime(), nullable=True),
        sa.Column("downloaded_at", sa.DateTime(), nullable=True),
        sa.Column("read_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )

    op.create_table(
        "shelves",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.String(500), nullable=True),
        sa.Column("is_public", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("user_id", "name", name="uq_shelf_user_name"),
    )
    op.create_index(op.f("ix_shelves_user_id"), "shelves", ["user_id"])

    op.create_table(
        "shelf_books",
        sa.Column("shelf_id", sa.Integer(), sa.ForeignKey("shelves.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("book_id", sa.Integer(), sa.ForeignKey("books.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("added_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    for table in (
        "shelf_books", "shelves", "user_book_states", "book_tags", "book_authors",
        "books", "tags", "authors", "collections", "libraries", "users",
    ):
        op.drop_table(table)
