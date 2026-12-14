"""Cache NAS directory mtimes for incremental scans.

Revision ID: 0028_nas_scan_cache
Revises: 0027_book_reader_fonts
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0028_nas_scan_cache"
down_revision: str | None = "0027_book_reader_fonts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "library_sources",
        sa.Column("dir_mtimes", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("library_sources") as batch:
        batch.drop_column("dir_mtimes")
