"""Per-book reader font overrides.

Revision ID: 0027_book_reader_fonts
Revises: 0026_home_reader_personalization
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027_book_reader_fonts"
down_revision: str | None = "0026_home_reader_personalization"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user_book_states",
        sa.Column("reader_font_family", sa.String(length=24), nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("user_book_states") as batch:
        batch.drop_column("reader_font_family")
