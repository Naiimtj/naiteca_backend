"""Drop the collection subtitle.

Revision ID: 0012_drop_collection_subtitle
Revises: 0011_collection_status
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012_drop_collection_subtitle"
down_revision: str | None = "0011_collection_status"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("collections", "subtitle")


def downgrade() -> None:
    op.add_column("collections", sa.Column("subtitle", sa.String(255), nullable=True))
