"""Let admins restrict which libraries a user can see.

Revision ID: 0009_user_library_access
Revises: 0008_drop_last_viewed
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_user_library_access"
down_revision: str | None = "0008_drop_last_viewed"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("restrict_libraries", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.create_table(
        "user_libraries",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column(
            "library_id", sa.Integer(), sa.ForeignKey("libraries.id", ondelete="CASCADE"), primary_key=True
        ),
    )


def downgrade() -> None:
    op.drop_table("user_libraries")
    op.drop_column("users", "restrict_libraries")
