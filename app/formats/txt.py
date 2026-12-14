"""Plain text preview."""

from pathlib import Path

from app.formats.base import BookMetadata, FormatError, Paginator, TextDocument, text_blocks_from_plain

_PREVIEW_BYTES = 2 * 1024 * 1024


def read_metadata(path: Path) -> BookMetadata:
    return BookMetadata()


def extract_text(path: Path, max_pages: int, page_chars: int) -> TextDocument:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(_PREVIEW_BYTES)
    except OSError as exc:
        raise FormatError(str(exc)) from exc
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "replace")
    paginator = Paginator(max_pages, page_chars)
    paginator.add_document(text_blocks_from_plain(text))
    return TextDocument(pages=paginator.finish(), assets=[])
