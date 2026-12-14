"""Libraries (one per top-level folder of DATA_DIR)."""

from fastapi import APIRouter, Request
from sqlalchemy import func, select

from app.deps import CurrentUser, DbSession
from app.models import Book, Library
from app.routers.common import image_response
from app.schemas import FacetItem, Facets, LibraryOut
from app.services import catalog, covers

router = APIRouter(prefix="/libraries", tags=["libraries"])


def oneshot_counts(db, user, library_ids: list[int]) -> dict[int, int]:
    if not library_ids:
        return {}
    selected = catalog.oneshot_collection_languages(db, user)
    return dict(
        db.execute(
            select(Book.library_id, func.count())
            .where(
                Book.library_id.in_(library_ids),
                Book.missing.is_(False),
                catalog.oneshot_book_scope(selected),
            )
            .group_by(Book.library_id)
        ).all()
    )


def library_out(library: Library, oneshots: int) -> dict:
    return {
        **catalog.library_ref(library),
        "description": library.description,
        "book_count": library.book_count,
        "collection_count": library.collection_count,
        "oneshot_count": oneshots,
        "poster": catalog.image_ref(library.poster_file is not None, library.poster_version, library.poster_color),
        "last_scanned_at": library.last_scanned_at,
        "folder": library.folder,
        "is_visible": library.is_visible,
        "sort_order": library.sort_order,
        "available": library.available,
    }


@router.get("", response_model=list[LibraryOut])
def list_libraries(user: CurrentUser, db: DbSession) -> list[dict]:
    libraries = list(
        db.scalars(
            select(Library)
            .where(catalog.visible(user), Library.available.is_(True))
            .order_by(Library.sort_order, Library.name)
        )
    )
    counts = oneshot_counts(db, user, [library.id for library in libraries])
    return [library_out(library, counts.get(library.id, 0)) for library in libraries]


@router.get("/{slug}", response_model=LibraryOut)
def get_library(slug: str, user: CurrentUser, db: DbSession) -> dict:
    library = catalog.get_library(db, user, slug)
    return library_out(library, oneshot_counts(db, user, [library.id]).get(library.id, 0))


@router.get("/{slug}/facets", response_model=Facets)
def library_facets(slug: str, user: CurrentUser, db: DbSession) -> dict:
    return catalog.facets(db, user, catalog.get_library(db, user, slug).id)


@router.get("/{slug}/collection-genres", response_model=list[FacetItem])
def collection_genres(slug: str, user: CurrentUser, db: DbSession) -> list[dict]:
    return catalog.collection_genre_facets(db, user, catalog.get_library(db, user, slug).id)


@router.get("/{slug}/poster")
def library_poster(slug: str, request: Request, user: CurrentUser, db: DbSession, size: str = "full"):
    library = catalog.get_library(db, user, slug)
    size = size if size in covers.COVER_SIZES else "full"
    return image_response(covers.cover_path("libraries", library.id, size), request, "image/webp")
