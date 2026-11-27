"""Safe multipart helpers for parent barter image uploads.

FastAPI/Starlette hands us a spooled file object. Checking its declared size
before reading, then reading in bounded chunks, keeps a single oversized photo
from being buffered entirely in worker memory before storage validation runs.
"""
from common.config import settings
from common.exceptions import AppError

MAX_READ_CHUNK_BYTES = 64 * 1024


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
