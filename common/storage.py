"""Shared media upload helpers — local disk in dev, same contract for S3 later.

Uploads are organised per school under category subdirectories:

    <UPLOAD_LOCAL_PATH>/<school-id>-<school-slug>/
        ├── images/
        ├── documents/
        └── videos/

Existing uploads that were stored flat under the previous media root remain
accessible through :func:`resolve_upload_path` (backward-compatible fallback).
"""

import hashlib
import hmac
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from common.config import settings

ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
}

ALLOWED_DOCUMENT_TYPES = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "image/jpeg": ".jpg",
    "image/png": ".png",
}

ALLOWED_VIDEO_TYPES = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
}

# Gallery media accepts both photographs and short videos.
ALLOWED_MEDIA_TYPES = ALLOWED_IMAGE_TYPES | ALLOWED_VIDEO_TYPES

EXTENSION_TO_MEDIA_TYPE = {ext: mime for mime, ext in ALLOWED_IMAGE_TYPES.items()}
EXTENSION_TO_MEDIA_TYPE.update({ext: mime for mime, ext in ALLOWED_VIDEO_TYPES.items()})

# Category directory names under each school directory.
CATEGORY_IMAGES = "images"
CATEGORY_DOCUMENTS = "documents"
CATEGORY_VIDEOS = "videos"


def _slugify(name: str) -> str:
    """Return a URL-safe, lowercase slug for a school name.

    Strips spaces, punctuation, and other unsafe characters so that school
    directory names never collide or enable path traversal. Two schools with
    different names that slugify identically are still distinguished by their
    unique school id, which is always the first path component.
    """
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name.strip()).strip("-").lower()
    return slug or "school"


def get_upload_dir() -> Path:
    """Return the configured media root directory, creating it if needed."""
    if settings.UPLOAD_BACKEND != "local":
        raise NotImplementedError(
            f"Upload backend '{settings.UPLOAD_BACKEND}' is not configured"
        )
    directory = Path(settings.UPLOAD_LOCAL_PATH)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def get_school_dir(school_id: int, school_name: str) -> Path:
    """Return the per-school media directory: <root>/<school-id>-<slug>/."""
    safe_name = _slugify(school_name)
    return get_upload_dir() / f"{school_id}-{safe_name}"


def get_category_dir(school_id: int, school_name: str, category: str) -> Path:
    """Return a per-school, per-category directory: <root>/<school-id>-<slug>/<category>/."""
    school_dir = get_school_dir(school_id, school_name)
    category_dir = school_dir / category
    category_dir.mkdir(parents=True, exist_ok=True)
    return category_dir


def save_image(
    file_bytes: bytes,
    content_type: str,
    school_id: int,
    school_name: str,
) -> str:
    """Save a school-scoped image and return its relative storage key.

    The file is stored at:
        <root>/<school-id>-<slug>/images/<timestamp><ext>
    and the returned value is the filename (caller prepends the URL prefix).
    """
    if content_type not in ALLOWED_IMAGE_TYPES:
        raise ValueError("Only JPEG, PNG, GIF, WebP, and SVG images are allowed")
    if len(file_bytes) > settings.UPLOAD_MAX_BYTES:
        raise ValueError("Image must be 5 MB or smaller")

    extension = ALLOWED_IMAGE_TYPES[content_type]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    filename = f"image_{timestamp}{extension}"
    path = get_category_dir(school_id, school_name, CATEGORY_IMAGES) / filename
    path.write_bytes(file_bytes)
    return filename


def save_document(
    file_bytes: bytes,
    content_type: str,
    school_id: int,
    school_name: str,
    original_filename: str | None = None,
) -> str:
    """Save a school-scoped document and return its storage key.

    The file is stored at:
        <root>/<school-id>-<slug>/documents/<timestamp><ext>
    """
    if content_type not in ALLOWED_DOCUMENT_TYPES:
        raise ValueError(
            "Only PDF, DOC/DOCX, and JPEG/PNG documents are allowed"
        )
    if len(file_bytes) > settings.UPLOAD_MAX_BYTES:
        raise ValueError("Document must be 5 MB or smaller")

    extension = ALLOWED_DOCUMENT_TYPES[content_type]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    filename = f"doc_{timestamp}{extension}"
    path = get_category_dir(school_id, school_name, CATEGORY_DOCUMENTS) / filename
    path.write_bytes(file_bytes)
    return filename


def save_media(
    file_bytes: bytes,
    content_type: str,
    school_id: int,
    school_name: str,
    filename_prefix: str | None = None,
) -> str:
    """Store a school-scoped gallery photo or short video and return its storage key.

    Images go to <root>/<school-id>-<slug>/images/ and videos to
    <root>/<school-id>-<slug>/videos/.
    """
    if content_type not in ALLOWED_MEDIA_TYPES:
        raise ValueError("Only JPEG, PNG, GIF, WebP, SVG images and MP4, WebM, MOV videos are allowed")
    if len(file_bytes) > settings.UPLOAD_MAX_BYTES:
        raise ValueError("Media file must be 5 MB or smaller")

    extension = ALLOWED_MEDIA_TYPES[content_type]
    kind = "video" if content_type in ALLOWED_VIDEO_TYPES else "image"
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    if filename_prefix:
        safe_prefix = re.sub(r"[^A-Za-z0-9]+", "_", filename_prefix).strip("_") or "gallery"
    else:
        safe_prefix = "gallery"
    filename = f"{kind}_{safe_prefix}_{timestamp}{extension}"
    path = get_category_dir(school_id, school_name, CATEGORY_IMAGES if kind == "image" else CATEGORY_VIDEOS) / filename
    path.write_bytes(file_bytes)
    return filename


def resolve_upload_path(
    filename: str,
    school_id: int | None = None,
    school_name: str | None = None,
    category: str | None = None,
) -> Path:
    """Resolve a stored file's absolute path.

    Looks first in the school-scoped directory (when ``school_id`` and
    ``category`` are provided), then falls back to the previous flat upload
    directory for backward compatibility with uploads made before this
    refactoring.
    """
    # Reject path traversal attempts in the filename component itself.
    if ".." in Path(filename).parts or "/" in filename or "\\" in filename:
        raise FileNotFoundError(filename)

    # 1. School-scoped lookup (new layout)
    if school_id is not None and school_name is not None and category:
        # Map media_kind ("image"/"video") to category directory name
        # ("images"/"videos") used when storing files.
        category_map = {"image": "images", "video": "videos"}
        category = category_map.get(category, category)
        path = get_category_dir(school_id, school_name, category) / filename
        if path.is_file():
            return path

    # 2. Backward compatibility: flat upload directory used before this
    #    refactoring.  The old UPLOAD_LOCAL_PATH was
    #    /Users/ravi/Desktop/schoolers/images, i.e. the parent of the new
    #    media root with "images" appended.  We derive it from the configured
    #    media root so the fallback stays correct even if the path is changed.
    old_flat_dir = get_upload_dir().parent / "images"
    flat_path = old_flat_dir / filename
    if flat_path.is_file():
        return flat_path

    raise FileNotFoundError(filename)


def delete_stored_media(file_url: str | None, school_id: int | None = None, school_name: str | None = None, category: str | None = None) -> bool:
    """Remove the file behind a gallery row that no longer references it.

    Only handles paths this service minted (/api/v1/media/files/{filename}) and
    never raises: the row is already committed by the time cleanup runs, so a
    missing or unremovable file must not fail the request and leave the caller
    thinking the edit failed. Returns whether a file was actually removed.
    """
    import sys
    print(f"DEBUG delete_stored_media: file_url={file_url}, school_id={school_id}, school_name={school_name}, category={category}", file=sys.stderr)
    if not file_url:
        print("DEBUG delete_stored_media: no file_url, returning False", file=sys.stderr)
        return False
    prefix = "/api/v1/media/files/"
    if not file_url.startswith(prefix):
        print(f"DEBUG delete_stored_media: file_url doesn't start with prefix", file=sys.stderr)
        return False
    filename = file_url[len(prefix):]
    print(f"DEBUG delete_stored_media: filename={filename}", file=sys.stderr)
    # Map media_kind ("image"/"video") to the category directory name
    # ("images"/"videos") used when storing files. Already-plural category
    # names pass through unchanged.
    category_map = {"image": "images", "video": "videos"}
    print(f"DEBUG delete_stored_media: category_map={category_map}, input category={category}", file=sys.stderr)
    category = category_map.get(category, category) if category else None
    print(f"DEBUG delete_stored_media: mapped category={category}", file=sys.stderr)
    try:
        path = resolve_upload_path(filename, school_id=school_id, school_name=school_name, category=category)
    except FileNotFoundError:
        print(f"DEBUG delete_stored_media: FileNotFoundError for {filename}", file=sys.stderr)
        return False
    print(f"DEBUG delete_stored_media: resolved path={path}, exists={path.is_file()}", file=sys.stderr)
    try:
        path.unlink()
    except OSError:
        return False
    return True


def media_type_for_filename(filename: str) -> str | None:
    return EXTENSION_TO_MEDIA_TYPE.get(Path(filename).suffix.lower())


# ---------------------------------------------------------------------------
# Secure delivery helpers for the parent gallery
# ---------------------------------------------------------------------------


def _media_signature(media_id: int, school_id: int, expires_at: int) -> str:
    payload = f"{media_id}:{school_id}:{expires_at}".encode("utf-8")
    return hmac.new(settings.JWT_SECRET_KEY.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def signed_media_url(media_id: int, school_id: int, file_url: str | None, expires_in: int = 3600) -> str | None:
    """Turn an internal API path into a short-lived, per-media signed URL.

    Storage paths and bucket names are never returned; the browser only sees
    the gateway path plus a token bound to this media id and school.
    """
    if not file_url:
        return None
    expires_at = int(time.time()) + expires_in
    separator = "&" if "?" in file_url else "?"
    return (
        f"{file_url}{separator}expires={expires_at}"
        f"&token={_media_signature(media_id, school_id, expires_at)}"
    )


def verify_media_signature(token: str, expires: str, media_id: int, school_id: int) -> bool:
    try:
        expires_at = int(expires)
    except (TypeError, ValueError):
        return False
    if expires_at < int(time.time()):
        return False
    expected = _media_signature(media_id, school_id, expires_at)
    return hmac.compare_digest(token or "", expected)


def validate_media_content(data: bytes, content_type: str) -> None:
    """Reject files whose bytes contradict their declared media type.

    The allowlist still governs the extension; this adds a cheap content check
    so an HTML/SVG/PDF payload cannot masquerade as a gallery photo or video.
    """
    if content_type == "image/svg+xml" or content_type not in ALLOWED_MEDIA_TYPES:
        raise ValueError("Unsupported media content type")
    if data[:5].lstrip().startswith((b"<!DOC", b"<html", b"<?xml", b"<svg")):
        raise ValueError("File content does not match its media type")
    if data[:4] == b"%PDF":
        raise ValueError("File content does not match its media type")