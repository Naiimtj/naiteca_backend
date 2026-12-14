"""Store references to books and collections from other Naiteca servers.

Revision ID: 0029_federated_shelves
Revises: 0028_nas_scan_cache
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029_federated_shelves"
down_revision: str | None = "0028_nas_scan_cache"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "shelf_external_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("shelf_id", sa.Integer(), nullable=False),
        sa.Column("item_type", sa.String(length=16), nullable=False),
        sa.Column("source_hash", sa.String(length=64), nullable=False),
        sa.Column("server_url", sa.String(length=2048), nullable=False),
        sa.Column("server_alias", sa.String(length=80), nullable=False),
        sa.Column("external_id", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=False),
        sa.Column("subtitle", sa.String(length=255), nullable=True),
        sa.Column("authors", sa.JSON(), nullable=True),
        sa.Column("library_kind", sa.String(length=16), nullable=False),
        sa.Column("added_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["shelf_id"], ["shelves.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "shelf_id",
            "item_type",
            "source_hash",
            name="uq_shelf_external_source",
        ),
    )
    op.create_index(
        op.f("ix_shelf_external_items_shelf_id"),
        "shelf_external_items",
        ["shelf_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_shelf_external_items_shelf_id"),
        table_name="shelf_external_items",
    )
    op.drop_table("shelf_external_items")
