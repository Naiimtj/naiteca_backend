"""Collection images uploaded by admins.

Revision ID: 0007_collection_posters
Revises: 0006_covers_reading_modes
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_collection_posters"
down_revision: str | None = "0006_covers_reading_modes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("collections", sa.Column("custom_poster_color", sa.String(7), nullable=True))
    op.create_table(
        "collection_posters",
        sa.Column(
            "collection_id", sa.Integer(), sa.ForeignKey("collections.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("data", sa.LargeBinary(16 * 1024 * 1024), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("collection_posters")
    op.drop_column("collections", "custom_poster_color")
