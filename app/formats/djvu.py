"""DjVu support through the djvulibre command line tools (optional)."""

import io
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

from app.formats.base import BookMetadata, FormatError
from app.services.text import clean, split_people

_TIMEOUT = 60


def available() -> bool:
    return bool(shutil.which("ddjvu") and shutil.which("djvused"))


def _run(args: list[str]) -> str:
    try:
        result = subprocess.run(args, capture_output=True, timeout=_TIMEOUT, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FormatError(f"djvulibre failed: {exc}") from exc
    return result.stdout.decode("utf-8", "replace")


def page_count(path: Path) -> int:
    if not available():
        raise FormatError("djvulibre is not installed")
    try:
        return int(_run(["djvused", "-e", "n", str(path)]).strip() or 0)
    except ValueError as exc:
        raise FormatError("Invalid DjVu page count") from exc


def render_pages(path: Path, indices: list[int], width: int) -> dict[int, Image.Image]:
    if not available():
        raise FormatError("djvulibre is not installed")
    images: dict[int, Image.Image] = {}
    for index in indices:
        with tempfile.NamedTemporaryFile(suffix=".ppm") as target:
            _run([
                "ddjvu", "-format=ppm", f"-page={index + 1}", f"-size={width}x{width * 3}",
                str(path), target.name,
            ])
            with Image.open(target.name) as image:
                images[index] = image.convert("RGB")
    return images


def read_metadata(path: Path) -> BookMetadata:
    if not available():
        return BookMetadata()
    meta = BookMetadata(page_count=page_count(path))
    output = _run(["djvused", "-e", "print-meta", str(path)])
    fields = dict(re.findall(r'^(\w+)\s+"((?:[^"\\]|\\.)*)"', output, re.MULTILINE))
    meta.title = clean(fields.get("title"))[:500] or None
    meta.authors = split_people(clean(fields.get("author")))[:10]
    if meta.page_count:
        rendered = render_pages(path, [0], 900).get(0)
        if rendered:
            buffer = io.BytesIO()
            rendered.save(buffer, "JPEG", quality=90)
            meta.cover = buffer.getvalue()
    return meta
