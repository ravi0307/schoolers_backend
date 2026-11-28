"""Best-effort gallery thumbnails using the existing local storage layout.

A failed decode (including the legacy media rows with opaque bytes) simply
means "no thumbnail": the parent UI falls back to the signed preview URL.
"""
from io import BytesIO
from pathlib import Path

from common.storage import CATEGORY_IMAGES, get_category_dir


def generate_thumbnail(
    data: bytes,
    filename: str,
    school_id: int,
    school_name: str,
    category: str = CATEGORY_IMAGES,
) -> str | None:
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        with Image.open(BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            image.thumbnail((480, 480))
            thumb_name = f"{Path(filename).stem}_thumb.jpg"
            target = get_category_dir(school_id, school_name, category) / thumb_name
            image.save(target, "JPEG", quality=72, optimize=True)
            return f"/api/v1/media/files/{thumb_name}"
    except Exception:
        return None
