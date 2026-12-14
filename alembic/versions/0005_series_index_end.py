"""Store the last number of files that bundle several issues ("01-10 - ...").

Revision ID: 0005_series_index_end
Revises: 0004_bookmarks
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_series_index_end"
down_revision: str | None = "0004_bookmarks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("books", sa.Column("series_index_end", sa.Double(), nullable=True))
    # Make the next scan re-read existing comics so they pick up ranges and specials ("024_1").
    op.execute("UPDATE books SET file_mtime = 0 WHERE library_id IN (SELECT id FROM libraries WHERE kind = 'comics')")
    op.execute("UPDATE libraries SET dir_mtimes = NULL WHERE kind = 'comics'")


def downgrade() -> None:
    op.drop_column("books", "series_index_end")
