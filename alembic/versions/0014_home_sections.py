"""Hidden home sections per user and when each book was started.

Revision ID: 0014_home_sections
Revises: 0013_collection_totals
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_home_sections"
down_revision: str | None = "0013_collection_totals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("home_hidden_sections", sa.JSON(), nullable=True))
    op.add_column("user_book_states", sa.Column("started_at", sa.DateTime(), nullable=True))
    # No start date was kept before: the read date or last change can only hide books, never invent news.
    op.execute(
        "UPDATE user_book_states SET started_at = COALESCE(read_at, updated_at) WHERE status IN ('reading', 'read')"
    )


def downgrade() -> None:
    op.drop_column("user_book_states", "started_at")
    op.drop_column("users", "home_hidden_sections")
