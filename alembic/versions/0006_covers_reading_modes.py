"""Uploaded covers, poster/page cover modes and per-user reading modes.

Revision ID: 0006_covers_reading_modes
Revises: 0005_series_index_end
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_covers_reading_modes"
down_revision: str | None = "0005_series_index_end"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("collections", sa.Column("cover_mode", sa.String(16), nullable=True))
    op.add_column("books", sa.Column("cover_mode", sa.String(16), nullable=True))
    op.add_column("books", sa.Column("custom_cover_color", sa.String(7), nullable=True))
    op.add_column("user_book_states", sa.Column("reading_mode", sa.String(16), nullable=True))
    op.create_table(
        "book_covers",
        sa.Column("book_id", sa.Integer(), sa.ForeignKey("books.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("data", sa.LargeBinary(16 * 1024 * 1024), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "user_collection_states",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column(
            "collection_id", sa.Integer(), sa.ForeignKey("collections.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("reading_mode", sa.String(16), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("user_collection_states")
    op.drop_table("book_covers")
    op.drop_column("user_book_states", "reading_mode")
    op.drop_column("books", "custom_cover_color")
    op.drop_column("books", "cover_mode")
    op.drop_column("collections", "cover_mode")
