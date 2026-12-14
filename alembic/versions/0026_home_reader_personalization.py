"""Home reading visibility and richer reader personalization.

Revision ID: 0026_home_reader_personalization
Revises: 0025_shelf_collections
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026_home_reader_personalization"
down_revision: str | None = "0025_shelf_collections"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("reader_brightness", sa.Double(), nullable=False, server_default="1"),
    )
    op.add_column(
        "users",
        sa.Column("reader_bold", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "users",
        sa.Column("reader_word_spacing", sa.Double(), nullable=False, server_default="0"),
    )
    op.add_column(
        "users",
        sa.Column(
            "reader_paragraph_spacing", sa.Double(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "users",
        sa.Column("reader_columns", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "users",
        sa.Column("reader_justify", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column(
        "users",
        sa.Column(
            "reader_customization", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
    )
    op.add_column(
        "user_book_states",
        sa.Column(
            "hidden_from_reading", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade() -> None:
    with op.batch_alter_table("user_book_states") as batch:
        batch.drop_column("hidden_from_reading")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("reader_customization")
        batch.drop_column("reader_justify")
        batch.drop_column("reader_columns")
        batch.drop_column("reader_paragraph_spacing")
        batch.drop_column("reader_word_spacing")
        batch.drop_column("reader_bold")
        batch.drop_column("reader_brightness")
