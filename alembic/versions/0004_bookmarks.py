"""Store per-user book bookmarks in the database backup.

Revision ID: 0004_bookmarks
Revises: 0003_reading_progress
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_bookmarks"
down_revision: str | None = "0003_reading_progress"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("user_book_states", sa.Column("bookmarks", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_book_states", "bookmarks")