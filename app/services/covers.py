"""Cover/poster processing: WebP renditions stored in the cache plus a dominant colour."""

import io
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageOps

from app.config import get_settings

COVER_SIZES = {"thumb": 360, "full": 960}
UPLOAD_FORMATS = ("JPEG", "PNG", "WEBP")
AVATAR_SIZE = 512
# PNG and WebP decode at full size (JPEG shrinks first): caps the memory any reader's upload can take.
AVATAR_MAX_PIXELS = 25_000_000


def cover_path(kind: str, entity_id: int, size: str) -> Path:
    return get_settings().cache_dir / "covers" / kind / f"{entity_id}-{size}.webp"


def has_cached_image(path: Path) -> bool:
    try:
        details = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(details.st_mode) and details.st_size > 0


def cached_cover_ids(kind: str) -> set[int]:
    root = get_settings().cache_dir / "covers" / kind
    found: dict[int, set[str]] = {}
    for path in root.glob("*.webp"):
        prefix, separator, suffix = path.stem.rpartition("-")
        if not separator or suffix not in COVER_SIZES or not prefix.isdigit() or not has_cached_image(path):
            continue
        found.setdefault(int(prefix), set()).add(suffix)
    required = set(COVER_SIZES)
    return {entity_id for entity_id, sizes in found.items() if required <= sizes}


def prepare_image(image: Image.Image) -> Image.Image:
    """Apply EXIF rotation and flatten transparency onto white."""
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA", "P", "PA"):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def decode_image(data: bytes, draft_width: int, formats: tuple[str, ...] | None = None) -> Image.Image | None:
    try:
        with Image.open(io.BytesIO(data), formats=formats) as source:
            source.draft("RGB", (draft_width * 2, draft_width * 3))
            return prepare_image(source)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def save_atomic(image: Image.Image, target: Path, fmt: str, **options) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            image.save(stream, fmt, **options)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def resized(image: Image.Image, max_width: int) -> Image.Image:
    if image.width <= max_width:
        return image
    height = round(image.height * max_width / image.width)
    return image.resize((max_width, height), Image.Resampling.LANCZOS)


def dominant_color(image: Image.Image) -> str:
    red, green, blue = image.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))[:3]
    return f"#{red:02x}{green:02x}{blue:02x}"


def store_cover(kind: str, entity_id: int, data: bytes) -> str | None:
    """Store thumb/full renditions; return the dominant colour or None if undecodable."""
    image = decode_image(data, COVER_SIZES["full"])
    if image is None:
        return None
    for size, width in COVER_SIZES.items():
        save_atomic(resized(image, width), cover_path(kind, entity_id, size), "WEBP", quality=82)
    return dominant_color(image)


def delete_cover(kind: str, entity_id: int) -> None:
    for size in COVER_SIZES:
        cover_path(kind, entity_id, size).unlink(missing_ok=True)


def uploaded_cover(kind: str, entity_id: int, size: str, load: Callable[[], bytes | None]) -> Path:
    """Rendition of an admin upload, rebuilt from its database copy if the cache lost it."""
    path = cover_path(kind, entity_id, size)
    if not path.is_file():
        data = load()
        if data:
            store_cover(kind, entity_id, data)
    return path


def clear_uploads() -> None:
    """Drop every rendition of admin uploads (e.g. after a restore); uploaded_cover rebuilds them."""
    for kind in ("custom", "custom-collections"):
        for path in (get_settings().cache_dir / "covers" / kind).glob("*.webp"):
            path.unlink(missing_ok=True)


def normalize_upload(data: bytes) -> bytes | None:
    """Re-encode an uploaded cover as WebP at full size, dropping metadata; None if it is not an image."""
    image = decode_image(data, COVER_SIZES["full"], UPLOAD_FORMATS)
    if image is None:
        return None
    buffer = io.BytesIO()
    resized(image, COVER_SIZES["full"]).save(buffer, "WEBP", quality=90)
    return buffer.getvalue()


def normalize_avatar(data: bytes) -> bytes | None:
    """Centred square WebP of a profile photo, without metadata; None if it is not a usable image."""
    try:
        with Image.open(io.BytesIO(data), formats=UPLOAD_FORMATS) as source:
            source.draft("RGB", (AVATAR_SIZE, AVATAR_SIZE))
            if source.width * source.height > AVATAR_MAX_PIXELS:
                return None
            image = prepare_image(source)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    buffer = io.BytesIO()
    ImageOps.fit(image, (AVATAR_SIZE, AVATAR_SIZE), Image.Resampling.LANCZOS).save(buffer, "WEBP", quality=85)
    return buffer.getvalue()
