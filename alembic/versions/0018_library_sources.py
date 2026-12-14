"""Allow local and multiple NAS sources in the same library.

Revision ID: 0018_library_sources
Revises: 0017_nas_libraries
"""

import hashlib
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018_library_sources"
down_revision: str | None = "0017_nas_libraries"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "library_sources",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("library_id", sa.Integer(), sa.ForeignKey("libraries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("url_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("username", sa.String(255), nullable=False),
        sa.Column("password_encrypted", sa.Text(), nullable=True),
        sa.Column("available", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("error", sa.String(512), nullable=True),
        sa.Column("book_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("collection_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_scanned_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_library_sources_library_id", "library_sources", ["library_id"])
    with op.batch_alter_table("books") as batch:
        batch.add_column(sa.Column("source_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_book_source", "library_sources", ["source_id"], ["id"], ondelete="CASCADE")
        batch.create_index("ix_books_source_id", ["source_id"])
    with op.batch_alter_table("collections") as batch:
        batch.add_column(sa.Column("poster_source_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_collection_poster_source", "library_sources", ["poster_source_id"], ["id"], ondelete="SET NULL",
        )
    with op.batch_alter_table("libraries") as batch:
        batch.add_column(sa.Column("poster_source_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_library_poster_source", "library_sources", ["poster_source_id"], ["id"], ondelete="SET NULL",
        )

    connection = op.get_bind()
    metadata = sa.MetaData()
    libraries = sa.Table("libraries", metadata, autoload_with=connection)
    sources = sa.Table("library_sources", metadata, autoload_with=connection)
    books = sa.Table("books", metadata, autoload_with=connection)
    collections = sa.Table("collections", metadata, autoload_with=connection)
    for library in connection.execute(sa.select(libraries).where(libraries.c.source_url.is_not(None))).mappings():
        source_id = library["id"]
        connection.execute(sources.insert().values(
            id=source_id, library_id=library["id"], url=library["source_url"],
            url_hash=library["source_key"] or hashlib.sha256(library["source_url"].encode()).hexdigest(),
            username=library["source_username"] or "", password_encrypted=library["source_password"],
            available=library["available"], error=library["source_error"],
            book_count=library["book_count"], collection_count=library["collection_count"],
            last_scanned_at=library["last_scanned_at"],
        ))
        connection.execute(libraries.update().where(libraries.c.id == library["id"]).values(
            folder=library["folder"] if library["folder"].startswith(".nas-") else f".nas-{source_id}",
            poster_source_id=source_id if library["poster_file"] else None,
        ))
        connection.execute(collections.update().where(
            collections.c.library_id == library["id"], collections.c.poster_file.is_not(None),
        ).values(poster_source_id=source_id))
        for book in connection.execute(sa.select(books.c.id, books.c.relative_path).where(books.c.library_id == library["id"])):
            digest = hashlib.sha1(f"nas:{source_id}/{book.relative_path}".encode("utf-8", "surrogateescape")).hexdigest()
            connection.execute(books.update().where(books.c.id == book.id).values(source_id=source_id, path_hash=digest))

    with op.batch_alter_table("libraries") as batch:
        batch.drop_constraint("uq_libraries_source_key", type_="unique")
        for name in ("source_error", "source_password", "source_username", "source_key", "source_url"):
            batch.drop_column(name)


def downgrade() -> None:
    connection = op.get_bind()
    metadata = sa.MetaData()
    libraries = sa.Table("libraries", metadata, autoload_with=connection)
    sources = sa.Table("library_sources", metadata, autoload_with=connection)
    books = sa.Table("books", metadata, autoload_with=connection)
    attached = list(connection.execute(sa.select(sources)).mappings())
    seen: set[int] = set()
    for source in attached:
        folder = connection.scalar(sa.select(libraries.c.folder).where(libraries.c.id == source["library_id"]))
        if source["library_id"] in seen or not folder.startswith(".nas-"):
            raise RuntimeError("Las bibliotecas con varios origenes no se pueden convertir a la version anterior.")
        seen.add(source["library_id"])
    with op.batch_alter_table("libraries") as batch:
        batch.add_column(sa.Column("source_url", sa.String(2048), nullable=True))
        batch.add_column(sa.Column("source_key", sa.String(64), nullable=True))
        batch.add_column(sa.Column("source_username", sa.String(255), nullable=True))
        batch.add_column(sa.Column("source_password", sa.Text(), nullable=True))
        batch.add_column(sa.Column("source_error", sa.String(512), nullable=True))
        batch.create_unique_constraint("uq_libraries_source_key", ["source_key"])
    libraries = sa.Table("libraries", sa.MetaData(), autoload_with=connection)
    for source in attached:
        connection.execute(libraries.update().where(libraries.c.id == source["library_id"]).values(
            source_url=source["url"], source_key=source["url_hash"], source_username=source["username"],
            source_password=source["password_encrypted"], source_error=source["error"],
        ))
        for book in connection.execute(sa.select(books.c.id, books.c.relative_path).where(books.c.source_id == source["id"])):
            digest = hashlib.sha1(book.relative_path.encode("utf-8", "surrogateescape")).hexdigest()
            connection.execute(books.update().where(books.c.id == book.id).values(path_hash=digest))
    with op.batch_alter_table("libraries") as batch:
        batch.drop_constraint("fk_library_poster_source", type_="foreignkey")
        batch.drop_column("poster_source_id")
    with op.batch_alter_table("collections") as batch:
        batch.drop_constraint("fk_collection_poster_source", type_="foreignkey")
        batch.drop_column("poster_source_id")
    with op.batch_alter_table("books") as batch:
        batch.drop_constraint("fk_book_source", type_="foreignkey")
        batch.drop_index("ix_books_source_id")
        batch.drop_column("source_id")
    op.drop_table("library_sources")