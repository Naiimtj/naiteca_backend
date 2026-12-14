"""Store reading progress and user reader preferences.

Revision ID: 0003_reading_progress
Revises: 0002_library_dir_mtimes
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_reading_progress"
down_revision: str | None = "0002_library_dir_mtimes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    state_columns = {column["name"] for column in inspector.get_columns("user_book_states")}
    user_columns = {column["name"] for column in inspector.get_columns("users")}
    if "reading_page" not in state_columns:
        op.add_column("user_book_states", sa.Column("reading_page", sa.Integer(), nullable=True))
    if "reading_total" not in state_columns:
        op.add_column("user_book_states", sa.Column("reading_total", sa.Integer(), nullable=True))
    if "reader_theme" not in user_columns:
        op.add_column("users", sa.Column("reader_theme", sa.String(length=16), nullable=False, server_default="light"))
    if "reader_font_size" not in user_columns:
        op.add_column("users", sa.Column("reader_font_size", sa.Integer(), nullable=False, server_default="18"))


def downgrade() -> None:
    op.drop_column("users", "reader_font_size")
    op.drop_column("users", "reader_theme")
    op.drop_column("user_book_states", "reading_total")
    op.drop_column("user_book_states", "reading_page")