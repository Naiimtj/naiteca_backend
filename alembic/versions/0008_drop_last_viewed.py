"""Drop the recently viewed timestamp.

Revision ID: 0008_drop_last_viewed
Revises: 0007_collection_posters
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_drop_last_viewed"
down_revision: str | None = "0007_collection_posters"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("user_book_states", "last_viewed_at")


def downgrade() -> None:
    op.add_column("user_book_states", sa.Column("last_viewed_at", sa.DateTime(), nullable=True))
