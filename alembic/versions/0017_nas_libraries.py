"""Add read-only SMB library sources.

Revision ID: 0017_nas_libraries
Revises: 0016_follow_approval
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_nas_libraries"
down_revision: str | None = "0016_follow_approval"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("libraries") as batch:
        batch.add_column(sa.Column("source_url", sa.String(2048), nullable=True))
        batch.add_column(sa.Column("source_key", sa.String(64), nullable=True))
        batch.add_column(sa.Column("source_username", sa.String(255), nullable=True))
        batch.add_column(sa.Column("source_password", sa.Text(), nullable=True))
        batch.add_column(sa.Column("source_error", sa.String(512), nullable=True))
        batch.create_unique_constraint("uq_libraries_source_key", ["source_key"])


def downgrade() -> None:
    with op.batch_alter_table("libraries") as batch:
        batch.drop_constraint("uq_libraries_source_key", type_="unique")
        for name in ("source_error", "source_password", "source_username", "source_key", "source_url"):
            batch.drop_column(name)