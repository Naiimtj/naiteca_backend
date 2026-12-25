"""Keep retired libraries for catalog identity without exposing them.

Revision ID: 0030_retire_libraries
Revises: 0029_federated_shelves
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030_retire_libraries"
down_revision: str | None = "0029_federated_shelves"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("libraries", sa.Column("deleted_at", sa.DateTime(), nullable=True))
    op.create_index(
        op.f("ix_libraries_deleted_at"),
        "libraries",
        ["deleted_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_libraries_deleted_at"), table_name="libraries")
    op.drop_column("libraries", "deleted_at")
