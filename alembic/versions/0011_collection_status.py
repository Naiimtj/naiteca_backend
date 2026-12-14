"""Replace the collection publisher and last year with its publication status.

Revision ID: 0011_collection_status
Revises: 0010_collection_metadata
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_collection_status"
down_revision: str | None = "0010_collection_metadata"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("collections", "publisher")
    op.drop_column("collections", "last_published")
    op.add_column("collections", sa.Column("status", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("collections", "status")
    op.add_column("collections", sa.Column("last_published", sa.Integer(), nullable=True))
    op.add_column("collections", sa.Column("publisher", sa.String(255), nullable=True))
