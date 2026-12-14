"""Per-user book typography preferences.

Revision ID: 0021_reader_typography
Revises: 0020_user_avatars
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021_reader_typography"
down_revision: str | None = "0020_user_avatars"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("reader_margins", sa.Integer(), nullable=False, server_default="20"))
    op.add_column("users", sa.Column("reader_line_height", sa.Double(), nullable=False, server_default="1.72"))
    op.add_column("users", sa.Column("reader_font_family", sa.String(24), nullable=False, server_default="newsreader"))
    op.add_column("users", sa.Column("reader_letter_spacing", sa.Double(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_column("reader_letter_spacing")
        batch.drop_column("reader_font_family")
        batch.drop_column("reader_line_height")
        batch.drop_column("reader_margins")