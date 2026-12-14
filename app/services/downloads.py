"""Bounded-memory ZIP downloads of the original catalogued files."""

import re
from collections.abc import Buffer, Generator, Sequence
from io import BytesIO, RawIOBase
from pathlib import PurePosixPath
from zipfile import ZIP_STORED, ZipFile

from app.models import Book
from app.services.paths import book_file


def safe_filename(name: str) -> str:
    return re.sub(r'[\\/\x00-\x1f\x7f:*?"<>|]', "_", name).strip(" .") or "archivo"


class _ZipBuffer(RawIOBase):
    def __init__(self) -> None:
        super().__init__()
        self.buffer = BytesIO()

    def writable(self) -> bool:
        return True

    def write(self, data: Buffer) -> int:
        return self.buffer.write(data)

    def take(self) -> bytes:
        data = self.buffer.getvalue()
        self.buffer.seek(0)
        self.buffer.truncate()
        return data


def collection_zip(books: Sequence[Book]) -> Generator[bytes, None, None]:
    names: set[str] = set()
    with _ZipBuffer() as buffer:
        with ZipFile(buffer, "w", compression=ZIP_STORED, allowZip64=True) as archive:
            for book in books:
                original = safe_filename(book.filename)
                filename = original
                suffix = 2
                parts = PurePosixPath(original)
                while filename.casefold() in names:
                    filename = f"{parts.stem} ({suffix}){parts.suffix}"
                    suffix += 1
                names.add(filename.casefold())
                with book_file(book).open("rb") as source:
                    with archive.open(filename, "w", force_zip64=True) as target:
                        while chunk := source.read(1024 * 1024):
                            target.write(chunk)
                            yield buffer.take()
                yield buffer.take()
        yield buffer.take()