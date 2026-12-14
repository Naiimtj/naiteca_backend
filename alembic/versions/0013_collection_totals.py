"""Add the total volumes and chapters of a collection.

Revision ID: 0013_collection_totals
Revises: 0012_drop_collection_subtitle
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_collection_totals"
down_revision: str | None = "0012_drop_collection_subtitle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("collections", sa.Column("total_volumes", sa.Integer(), nullable=True))
    op.add_column("collections", sa.Column("total_chapters", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("collections", "total_chapters")
    op.drop_column("collections", "total_volumes")
