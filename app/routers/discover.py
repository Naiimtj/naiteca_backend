"""Home feed, global search and author pages."""

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import distinct, func, select

from app.deps import CurrentUser, DbSession
from app.models import Author, Book, Library, book_authors
from app.schemas import AuthorOut, HomeOut, SearchResults
from app.services import catalog

router = APIRouter(tags=["discover"])


@router.get("/home", response_model=HomeOut)
def home(user: CurrentUser, db: DbSession) -> dict:
    return catalog.home(db, user)


@router.get("/search", response_model=SearchResults)
def search(user: CurrentUser, db: DbSession, q: str = Query(min_length=1, max_length=200)) -> dict:
    return catalog.search(db, user, q)


@router.get("/authors/{author_id}", response_model=AuthorOut)
def author_detail(author_id: int, user: CurrentUser, db: DbSession) -> dict:
    row = db.execute(
        select(Author, func.count(distinct(Book.id)))
        .join(book_authors, book_authors.c.author_id == Author.id)
        .join(Book, Book.id == book_authors.c.book_id)
        .join(Library, Library.id == Book.library_id)
        .where(Author.id == author_id, Book.missing.is_(False), catalog.visible(user))
        .group_by(Author.id)
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Autor no encontrado.")
    author, count = row
    return {"id": author.id, "name": author.name, "book_count": count}
