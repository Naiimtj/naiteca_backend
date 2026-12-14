"""Per-user side-tap page navigation preference.

Revision ID: 0024_reader_tap_to_turn
Revises: 0023_kobo_sync
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024_reader_tap_to_turn"
down_revision: str | None = "0023_kobo_sync"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "reader_tap_to_turn",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_column("reader_tap_to_turn")
