"""Profile photos uploaded by each user.

Revision ID: 0020_user_avatars
Revises: 0019_follow_privacy
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020_user_avatars"
down_revision: str | None = "0019_follow_privacy"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("avatar_version", sa.String(16), nullable=True))
    op.create_table(
        "user_avatars",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("data", sa.LargeBinary(16 * 1024 * 1024), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("user_avatars")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("avatar_version")
