"""Require explicit approval before a follow grants access to reading activity.

Revision ID: 0016_follow_approval
Revises: 0015_shelf_sharing
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_follow_approval"
down_revision: str | None = "0015_shelf_sharing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("user_follows", sa.Column("accepted_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_follows", "accepted_at")