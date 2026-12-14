"""Safe multipart helpers for parent barter image uploads.

FastAPI/Starlette hands us a spooled file object. Checking its declared size
before reading, then reading in bounded chunks, keeps a single oversized photo
from being buffered entirely in worker memory before storage validation runs.
The body cap is applied by the service's ASGI middleware before multipart
parsing, so this module only needs to bound each individual file.
"""
import re
from io import BytesIO
from xml.etree import ElementTree

try:
    from PIL import Image, UnidentifiedImageError
except ImportError:  # pragma: no cover - Pillow is declared in requirements
    Image = None
    UnidentifiedImageError = OSError

from common.body_limits import (
    MAX_UPLOADS_PER_REQUEST,
    MULTIPART_OVERHEAD_BYTES,
    UPLOAD_BODY_LIMIT_BYTES,
)
from common.config import settings
from common.exceptions import AppError
from common.storage import ALLOWED_IMAGE_TYPES, MAX_IMAGE_PIXELS

MAX_READ_CHUNK_BYTES = 64 * 1024

_RASTER_FORMATS = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/gif": "GIF",
    "image/webp": "WEBP",
}
_DECODER_ERRORS = (
    (OSError, ValueError, SyntaxError)
    if Image is None
    else (UnidentifiedImageError, OSError, ValueError, SyntaxError,
          Image.DecompressionBombError)
)

_SVG_DOCTYPE = re.compile(br"<!DOCTYPE|<!ENTITY", re.IGNORECASE)
_SVG_DOCTYPE_TEXT = re.compile(r"<!DOCTYPE|<!ENTITY", re.IGNORECASE)
# XML parsers accept more than UTF-8. Decode the likely encodings before
# parsing so an encoded DOCTYPE cannot slip past the raw-byte check.
_SVG_TEXT_ENCODINGS = (
    "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be",
    "utf-32", "utf-32-le", "utf-32-be",
)


def _size_error() -> AppError:
    limit_mb = settings.UPLOAD_MAX_BYTES // (1024 * 1024)
    return AppError(f"Image must be {limit_mb} MB or smaller")


def declared_upload_size(upload) -> int | None:
    """Return the trustworthy declared size when the client supplied one."""
    candidates = [getattr(upload, "size", None)]
    headers = getattr(upload, "headers", None)
    if headers is not None:
        candidates.append(headers.get("content-length"))

    for value in candidates:
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


async def read_upload_limited(upload) -> bytes:
    """Read one upload with a hard cap, rejecting oversized content early."""
    declared = declared_upload_size(upload)
    if declared is not None and declared > settings.UPLOAD_MAX_BYTES:
        raise _size_error()

    chunks = []
    total = 0
    while True:
        chunk = await upload.read(MAX_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > settings.UPLOAD_MAX_BYTES:
            raise _size_error()
        chunks.append(chunk)
    return b"".join(chunks)


def _decodes_as_raster(content_type: str, data: bytes) -> bool:
    """Use a real decoder so marker-only byte sequences cannot pass."""
    expected_format = _RASTER_FORMATS.get(content_type)
    if not expected_format:
        return False
    if Image is None:
        raise AppError("Image validation is unavailable")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format != expected_format:
                return False
            image.verify()
        # verify() checks file structure but may not decode pixel data. Reopen
        # and bound the decoded dimensions before load(): a small compressed
        # file can otherwise expand into hundreds of megabytes in the worker.
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
            if width <= 0 or height <= 0:
                return False
            if width * height > MAX_IMAGE_PIXELS:
                raise AppError("Image dimensions are too large")
            # load() completes the decode and rejects truncated image streams.
            image.load()
    except _DECODER_ERRORS:
        return False
    return True


def _has_svg_doctype(data: bytes) -> bool:
    """Detect a DTD in raw bytes or in any encoding the XML parser accepts."""
    if _SVG_DOCTYPE.search(data):
        return True
    for encoding in _SVG_TEXT_ENCODINGS:
        try:
            decoded = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if _SVG_DOCTYPE_TEXT.search(decoded):
            return True
    return False


def _is_svg(data: bytes) -> bool:
    # Entity declarations allow expansion attacks; the upload cap alone is not
    # enough to bound the expanded document. Reject them before parsing.
    if _has_svg_doctype(data):
        return False
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return False
    if root.tag.startswith("{"):
        namespace, _, local_name = root.tag[1:].partition("}")
        return namespace == "http://www.w3.org/2000/svg" and local_name == "svg"
    return root.tag == "svg"


def validate_image_bytes(content_type: str, data: bytes) -> None:
    """Reject files that a decoder cannot render as the declared image type.

    Raster files are fully decoded with Pillow, so a magic prefix or stray
    markers cannot produce a successful upload for an unrenderable file.
    SVGs are accepted only as well-formed SVG XML; the serving route still
    applies sandboxing headers.
    """
    if content_type not in ALLOWED_IMAGE_TYPES:
        raise AppError("Only JPEG, PNG, GIF, WebP, and SVG images are allowed")
    if content_type == "image/svg+xml":
        valid = _is_svg(data)
    else:
        valid = _decodes_as_raster(content_type, data)
    if not valid:
        raise AppError("The uploaded file does not match its image type")
