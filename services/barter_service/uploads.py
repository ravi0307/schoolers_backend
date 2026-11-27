"""Safe multipart helpers for parent barter image uploads.

FastAPI/Starlette hands us a spooled file object. Checking its declared size
before reading, then reading in bounded chunks, keeps a single oversized photo
from being buffered entirely in worker memory before storage validation runs.
The body cap is applied by the service's ASGI middleware before multipart
parsing, so this module only needs to bound each individual file.
"""
import re
import struct
from xml.etree import ElementTree

from common.body_limits import (
    MAX_UPLOADS_PER_REQUEST,
    MULTIPART_OVERHEAD_BYTES,
    UPLOAD_BODY_LIMIT_BYTES,
)
from common.config import settings
from common.exceptions import AppError
from common.storage import ALLOWED_IMAGE_TYPES

MAX_READ_CHUNK_BYTES = 64 * 1024

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_SVG_DOCTYPE = re.compile(br"<!DOCTYPE|<!ENTITY", re.IGNORECASE)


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


def _is_png(data: bytes) -> bool:
    if len(data) < 33 or not data.startswith(_PNG_SIGNATURE):
        return False
    if data[8:12] != b"\x00\x00\x00\x0d" or data[12:16] != b"IHDR":
        return False
    width, height = struct.unpack(">II", data[16:24])
    if not width or not height:
        return False
    # Walk the chunk stream: a signature with a missing or truncated IEND is
    # not a renderable image even though its magic bytes look valid.
    offset = 8
    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset:offset + 4])[0]
        chunk_type = data[offset + 4:offset + 8]
        if offset + 12 + length > len(data):
            return False
        if chunk_type == b"IEND":
            return length == 0
        offset += 12 + length
    return False


def _is_jpeg(data: bytes) -> bool:
    if len(data) < 4 or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return False
    # Require a Start-of-Frame marker, not just the SOI/EOI bookends.
    for marker in range(0xC0, 0xD0):
        if marker in (0xC4, 0xC8, 0xCC):
            continue
        if b"\xff" + bytes([marker]) in data:
            return True
    return False


def _is_gif(data: bytes) -> bool:
    if len(data) < 14 or data[:6] not in (b"GIF87a", b"GIF89a") or not data.endswith(b";"):
        return False
    width, height = struct.unpack("<HH", data[6:10])
    return bool(width and height)


def _is_webp(data: bytes) -> bool:
    if len(data) < 16 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return False
    declared_size = struct.unpack("<I", data[4:8])[0]
    return declared_size == len(data) - 8


def _matches_image_structure(content_type: str, data: bytes) -> bool:
    validators = {
        "image/png": _is_png,
        "image/jpeg": _is_jpeg,
        "image/gif": _is_gif,
        "image/webp": _is_webp,
    }
    validator = validators.get(content_type)
    return bool(validator and validator(data))


def _is_svg(data: bytes) -> bool:
    # Entity declarations allow expansion attacks; the upload cap alone is not
    # enough to bound the expanded document. Reject them before parsing.
    if _SVG_DOCTYPE.search(data):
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
    """Reject files whose bytes are not a renderable declared image type.

    Raster files must carry their framing (IHDR/IEND, SOF/EOI, GIF trailer, or
    a consistent RIFF size), not just a magic prefix. SVGs are accepted only as
    well-formed SVG XML; the serving route still applies sandboxing headers.
    """
    if content_type not in ALLOWED_IMAGE_TYPES:
        raise AppError("Only JPEG, PNG, GIF, WebP, and SVG images are allowed")
    if content_type == "image/svg+xml":
        valid = _is_svg(data)
    else:
        valid = _matches_image_structure(content_type, data)
    if not valid:
        raise AppError("The uploaded file does not match its image type")
