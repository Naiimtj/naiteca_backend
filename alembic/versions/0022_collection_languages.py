"""Store separate Spanish and English editions in collections.

Revision ID: 0022_collection_languages
Revises: 0021_reader_typography
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022_collection_languages"
down_revision: str | None = "0021_reader_typography"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("books") as batch:
        batch.add_column(sa.Column("version_language", sa.String(2), nullable=False, server_default="es"))
    op.execute(sa.text(
        "UPDATE books SET version_language = 'en' WHERE lower(relative_path) LIKE '%/en/%'"
    ))
    with op.batch_alter_table("user_collection_states") as batch:
        batch.alter_column("reading_mode", existing_type=sa.String(16), nullable=True)
        batch.add_column(sa.Column("preferred_language", sa.String(2), nullable=True))


def downgrade() -> None:
    op.execute(sa.text(
        "DELETE FROM user_collection_states "
        "WHERE reading_mode IS NULL"
    ))
    with op.batch_alter_table("user_collection_states") as batch:
        batch.drop_column("preferred_language")
        batch.alter_column("reading_mode", existing_type=sa.String(16), nullable=False)
    with op.batch_alter_table("books") as batch:
        batch.drop_column("version_language")
