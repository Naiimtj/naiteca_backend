"""Store collections as first-class shelf items.

Revision ID: 0025_shelf_collections
Revises: 0024_reader_tap_to_turn
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025_shelf_collections"
down_revision: str | None = "0024_reader_tap_to_turn"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "shelf_collections",
        sa.Column("shelf_id", sa.Integer(), nullable=False),
        sa.Column("collection_id", sa.Integer(), nullable=False),
        sa.Column("added_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["shelf_id"], ["shelves.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["collection_id"], ["collections.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("shelf_id", "collection_id"),
    )


def downgrade() -> None:
    op.drop_table("shelf_collections")
