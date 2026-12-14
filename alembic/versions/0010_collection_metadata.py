"""Let admins edit the metadata of a collection.

Revision ID: 0010_collection_metadata
Revises: 0009_user_library_access
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_collection_metadata"
down_revision: str | None = "0009_user_library_access"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    ("subtitle", sa.String(255)),
    ("authors", sa.JSON()),
    ("genres", sa.JSON()),
    ("publisher", sa.String(255)),
    ("first_published", sa.Integer()),
    ("last_published", sa.Integer()),
    ("language", sa.String(16)),
    ("description", sa.Text()),
    ("mangadex_id", sa.String(36)),
)


def upgrade() -> None:
    for name, type_ in COLUMNS:
        op.add_column("collections", sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(COLUMNS):
        op.drop_column("collections", name)
