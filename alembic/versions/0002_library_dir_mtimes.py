"""Add libraries.dir_mtimes cache used to skip unchanged folders on scan.

Revision ID: 0002_library_dir_mtimes
Revises: 0001_initial
Create Date: 2026-09-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_library_dir_mtimes"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("libraries", sa.Column("dir_mtimes", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("libraries", "dir_mtimes")
