"""Best-effort gallery thumbnails using the existing local storage layout.

A failed decode (including the legacy media rows with opaque bytes) simply
means "no thumbnail": the parent UI falls back to the signed preview URL.
"""
import warnings
from io import BytesIO
from pathlib import Path

from common.storage import MAX_IMAGE_PIXELS, CATEGORY_IMAGES, get_category_dir

_SUPPORTED_FORMATS = {"JPEG", "PNG", "GIF", "WEBP"}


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
    previous_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            # Pillow 13 requires a concrete sequence here; a set raises
            # TypeError, which would silently disable every thumbnail.
            with Image.open(BytesIO(data), formats=list(_SUPPORTED_FORMATS)) as source:
                if source.format not in _SUPPORTED_FORMATS:
                    return None
                # Check before EXIF transpose/RGB conversion: those allocate a
                # full-size buffer even though the saved thumbnail is 480px.
                if source.width <= 0 or source.height <= 0:
                    return None
                if source.width * source.height > MAX_IMAGE_PIXELS:
                    return None
                source.draft("RGB", (480, 480))
                image = ImageOps.exif_transpose(source).convert("RGB")
                image.thumbnail((480, 480))
                thumb_name = f"{Path(filename).stem}_thumb.jpg"
                target = get_category_dir(school_id, school_name, category) / thumb_name
                image.save(target, "JPEG", quality=72, optimize=True)
                return f"/api/v1/media/files/{thumb_name}"
    except Exception:
        return None
    finally:
        Image.MAX_IMAGE_PIXELS = previous_limit
