"""Choose which reading activity to share with each follower.

Revision ID: 0019_follow_privacy
Revises: 0018_library_sources
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019_follow_privacy"
down_revision: str | None = "0018_library_sources"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("user_follows", sa.Column("share_reading", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("user_follows", sa.Column("share_read", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    with op.batch_alter_table("user_follows") as batch:
        batch.drop_column("share_read")
        batch.drop_column("share_reading")