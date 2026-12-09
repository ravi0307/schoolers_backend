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
import os
import re
import tempfile
import time
import uuid
import warnings
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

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

# Account avatars are not school-owned assets: a Master or Sub-Master has no
# school at all, and a single account keeps its photo if it moves between
# portals. They live in one flat directory under the media root, named by an
# unguessable UUID so a public URL cannot be enumerated.
CATEGORY_AVATARS = "avatars"
AVATAR_MAX_BYTES = 2 * 1024 * 1024
ALLOWED_AVATAR_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
_AVATAR_FILENAME = re.compile(r"^[0-9a-f]{32}\.(?:jpg|png|webp)$")

# A compressed image can be small on disk and huge after decoding. Keep the
# same budget for thumbnail generation and upload validation.
MAX_IMAGE_PIXELS = 40_000_000


class _PixelBudgetExceeded(Exception):
    """Internal: an opened raster exceeds :data:`MAX_IMAGE_PIXELS`."""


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


def is_flat_upload_path(path: Path) -> bool:
    """Whether a resolved path lives directly in a legacy flat upload directory.

    The resolver's backward-compatibility fallback returns files straight from
    the upload root or its sibling ``images`` directory — locations shared by
    every school, where a filename alone identifies nothing about ownership.
    Callers that serve files publicly must treat such paths as schoolless and
    apply the broadest ticket-reference check.
    """
    root = Path(settings.UPLOAD_LOCAL_PATH)
    flat_dirs = (root.resolve(), (root.parent / "images").resolve())
    try:
        return path.resolve().parent in flat_dirs
    except OSError:
        return False


def _write_atomically(path: Path, data: bytes) -> None:
    """Write bytes via a temporary file so a partial write leaves no final file."""
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".upload-", suffix=path.suffix, delete=False
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass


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
    _write_atomically(path, file_bytes)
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
    _write_atomically(path, file_bytes)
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
    _write_atomically(path, file_bytes)
    return filename


def get_avatar_dir() -> Path:
    """Return the account-avatar directory: <root>/avatars/."""
    directory = get_upload_dir() / CATEGORY_AVATARS
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def save_avatar(file_bytes: bytes, content_type: str) -> str:
    """Save an account avatar and return its generated filename.

    Only raster photos are accepted (JPEG/PNG/WebP): SVG is excluded because
    an avatar is served inline from the API origin, and an SVG can carry
    script. The bytes are re-checked against the declared type so a renamed
    HTML/PDF/text file cannot masquerade as a photo. The caller stores the
    returned filename behind a URL prefix; the on-disk path is never exposed.
    """
    if content_type not in ALLOWED_AVATAR_TYPES:
        raise ValueError("Profile photo must be a JPEG, PNG, or WebP image")
    if not file_bytes:
        raise ValueError("The selected image is empty")
    if len(file_bytes) > AVATAR_MAX_BYTES:
        raise ValueError("Profile photo must be 2 MB or smaller")
    # Raises ValueError when the declared type contradicts the bytes. Pillow is
    # required in the auth image; if it is missing the raster check fails closed
    # instead of publishing unverified bytes.
    validate_media_content(file_bytes, content_type)

    filename = f"{uuid.uuid4().hex}{ALLOWED_AVATAR_TYPES[content_type]}"
    _write_atomically(get_avatar_dir() / filename, file_bytes)
    return filename


def resolve_avatar_path(filename: str) -> Path:
    """Resolve an avatar filename to its path, rejecting anything not minted here."""
    if not _AVATAR_FILENAME.fullmatch(filename or ""):
        raise FileNotFoundError(filename)
    path = get_avatar_dir() / filename
    if not path.is_file():
        raise FileNotFoundError(filename)
    return path


def delete_avatar_file(filename: str | None) -> bool:
    """Best-effort delete of a replaced/removed avatar. Never raises."""
    if not filename:
        return False
    try:
        path = resolve_avatar_path(filename)
    except FileNotFoundError:
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return True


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

    # 2. Backward compatibility: flat upload directories used before the
    #    scoped layout existed. Older deployments stored files either directly
    #    in the upload root or in a sibling "images" directory, so both are
    #    checked. The README's upgrade steps preserve either location.
    root = get_upload_dir()
    for flat_dir in (root, root.parent / "images"):
        flat_path = flat_dir / filename
        if flat_path.is_file():
            return flat_path

    raise FileNotFoundError(filename)


def resolve_document_path(filename: str, school_id: int, school_name: str | None = None) -> Path:
    """Find a school's document across directories left by school renames.

    Thin wrapper over :func:`resolve_scoped_upload_path` constrained to the
    ``documents`` category, kept for the callers that only ever store documents.
    """
    return resolve_scoped_upload_path(
        filename, school_id, school_name, categories=(CATEGORY_DOCUMENTS,)
    )


def resolve_scoped_upload_path(
    filename: str,
    school_id: int,
    school_name: str | None = None,
    categories: tuple[str, ...] = (CATEGORY_DOCUMENTS, CATEGORY_IMAGES, CATEGORY_VIDEOS),
) -> Path:
    """Find a school-scoped upload across categories and renamed directories.

    This read-only lookup is constrained to directories whose name starts with
    the school's numeric id, so a renamed school's files stay reachable without
    opening another school's storage. It intentionally avoids
    ``get_category_dir`` because that helper creates missing directories.
    """
    if ".." in Path(filename).parts or "/" in filename or "\\" in filename:
        raise FileNotFoundError(filename)
    if settings.UPLOAD_BACKEND != "local":
        raise NotImplementedError(
            f"Upload backend '{settings.UPLOAD_BACKEND}' is not configured"
        )
    root = Path(settings.UPLOAD_LOCAL_PATH)
    try:
        root_resolved = root.resolve()
        directories = list(root.iterdir())
    except OSError:
        raise FileNotFoundError(filename) from None

    prefix = f"{school_id}-"
    candidates = []
    current_slug = _slugify(school_name) if school_name is not None else None
    if current_slug:
        candidates.append(root / f"{prefix}{current_slug}")
    candidates.extend(
        directory for directory in directories
        if directory.name.startswith(prefix)
        and re.fullmatch(r"[0-9]+-[a-z0-9-]+", directory.name)
    )
    for school_dir in dict.fromkeys(candidates):
        for category in categories:
            category_dir = school_dir / category
            try:
                if not category_dir.resolve().is_relative_to(root_resolved):
                    continue
            except OSError:
                continue
            candidate = category_dir / filename
            if candidate.is_file():
                return candidate
    # Legacy flat layout: before the per-school directories existed, files were
    # stored directly in the upload root (or in the sibling "images" directory
    # the old UPLOAD_LOCAL_PATH pointed at). Keep those URLs working after an
    # upgrade, as the README's migration steps promise.
    for flat_dir in (root, root.parent / "images"):
        candidate = flat_dir / filename
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(filename)


def delete_stored_media(file_url: str | None, school_id: int | None = None, school_name: str | None = None, category: str | None = None) -> bool:
    """Remove the file behind a gallery row that no longer references it.

    Only handles paths this service minted (/api/v1/media/files/{filename}) and
    never raises: the row is already committed by the time cleanup runs, so a
    missing or unremovable file must not fail the request and leave the caller
    thinking the edit failed. Returns whether a file was actually removed.
    """
    if not file_url:
        return False
    prefix = "/api/v1/media/files/"
    if not file_url.startswith(prefix):
        return False
    filename = file_url[len(prefix):]
    # Map media_kind ("image"/"video") to the category directory name
    # ("images"/"videos") used when storing files. Already-plural category
    # names pass through unchanged.
    category_map = {"image": "images", "video": "videos"}
    category = category_map.get(category, category) if category else None
    try:
        path = resolve_upload_path(filename, school_id=school_id, school_name=school_name, category=category)
    except FileNotFoundError:
        return False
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


def _media_signature(media_id: int, school_id: int, expires_at: int, audience: str | None = None) -> str:
    payload_text = f"{media_id}:{school_id}:{expires_at}"
    if audience is not None:
        payload_text += f":{audience}"
    payload = payload_text.encode("utf-8")
    return hmac.new(settings.JWT_SECRET_KEY.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def signed_media_url(media_id: int, school_id: int, file_url: str | None, expires_in: int = 3600, audience: str | None = None) -> str | None:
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
        f"&token={_media_signature(media_id, school_id, expires_at, audience)}"
        f"{f'&audience={audience}' if audience is not None else ''}"
    )


def verify_media_signature(token: str, expires: str, media_id: int, school_id: int, audience: str | None = None) -> bool:
    if (
        not isinstance(token, str)
        or not token.isascii()
        or not token
        or not isinstance(expires, str)
        or not expires.isascii()
        or not expires.isdigit()
        or len(expires) > 20
    ):
        return False
    expires_at = int(expires)
    if expires_at < int(time.time()):
        return False
    expected = _media_signature(media_id, school_id, expires_at, audience)
    return hmac.compare_digest(token, expected)


def _validate_raster(data: bytes, content_type: str) -> None:
    """Decode the bytes with Pillow and require the declared raster format.

    The pixel budget is enforced from this module's own constant by checking
    ``width * height`` after opening, rather than by mutating Pillow's shared
    ``Image.MAX_IMAGE_PIXELS`` global. The global is not thread-safe: FastAPI
    runs the avatar route on its threadpool, and concurrent uploads can race to
    restore the global to Pillow's default while another upload is still inside
    ``Image.open``, letting an oversized compressed raster decode.
    """
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError:  # pragma: no cover - declared in the service requirements
        # Fail closed: without the decoder a non-image payload that shares the
        # declared type's magic bytes would be published unverified.
        raise ValueError("Server cannot verify image content") from None

    expected_format = {
        "image/jpeg": "JPEG",
        "image/png": "PNG",
        "image/gif": "GIF",
        "image/webp": "WEBP",
    }[content_type]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                if image.format != expected_format:
                    raise ValueError("File content does not match its media type")
                if image.width <= 0 or image.height <= 0:
                    raise ValueError("File content does not match its media type")
                # Enforce the pixel budget explicitly instead of relying on the
                # shared Pillow global, which concurrent uploads can corrupt.
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise _PixelBudgetExceeded()
                image.verify()
            with Image.open(BytesIO(data)) as image:
                image.load()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, _PixelBudgetExceeded):
        raise ValueError(f"Image exceeds the {MAX_IMAGE_PIXELS:,}-pixel limit") from None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        raise ValueError("File content does not match its media type") from None


def validate_media_content(data: bytes, content_type: str) -> None:
    """Reject files whose bytes contradict their declared media type.

    The allowlist governs the extension; this adds a content check so HTML,
    SVG, PDF, or plain text cannot masquerade as a gallery photo or video, and
    so raster payloads are actually decoded before they are published.
    """
    if content_type not in ALLOWED_MEDIA_TYPES:
        raise ValueError("Unsupported media content type")
    if data[:5].lstrip().startswith((b"<!DOC", b"<html", b"<?xml", b"<svg")) or data[:4] == b"%PDF":
        raise ValueError("File content does not match its media type")

    if content_type in {
        "image/jpeg", "image/png", "image/gif", "image/webp",
    }:
        _validate_raster(data, content_type)
        return

    # SVG is intentionally not accepted for new gallery uploads: inline SVG can
    # execute script when opened directly. Existing SVG files remain servable
    # with a sandbox CSP by the media router.
    if content_type == "image/svg+xml":
        raise ValueError("Unsupported media content type")

    if content_type == "video/mp4":
        _validate_iso_media(data)
    elif content_type == "video/quicktime":
        _validate_quicktime_media(data)
    elif content_type == "video/webm":
        _validate_webm(data)


def _validate_iso_media(data: bytes) -> None:
    """Require a plausible ISO-BMFF ftyp box, not just four matching bytes."""
    invalid = ValueError("File content does not match its media type")
    if len(data) < 16 or data[4:8] != b"ftyp":
        raise invalid
    box_size = int.from_bytes(data[:4], "big")
    if box_size == 1:  # 64-bit largesize form
        if len(data) < 24:
            raise invalid
        box_size = int.from_bytes(data[8:16], "big")
        if box_size < 24 or box_size > len(data):
            raise invalid
        brand = data[16:20]
    else:
        if box_size < 16 or box_size > len(data):
            raise invalid
        brand = data[8:12]
    if not all(
        byte == 0x20 or 48 <= byte <= 57 or 65 <= byte <= 90 or 97 <= byte <= 122
        for byte in brand
    ):
        raise invalid


# QuickTime files need not carry an ftyp atom; a movie may start with moov or
# mdat instead. These are the top-level atoms that legitimately open a MOV.
_QUICKTIME_TOP_LEVEL_ATOMS = {b"moov", b"mdat", b"wide", b"free", b"skip"}


def _validate_quicktime_media(data: bytes) -> None:
    """Accept a QuickTime movie with or without a leading ftyp atom."""
    invalid = ValueError("File content does not match its media type")
    # An ftyp-branded MOV still gets the strict ISO-BMFF brand check.
    if data[4:8] == b"ftyp":
        _validate_iso_media(data)
        return
    if len(data) < 8 or data[4:8] not in _QUICKTIME_TOP_LEVEL_ATOMS:
        raise invalid
    box_size = int.from_bytes(data[:4], "big")
    if box_size == 1:  # 64-bit largesize form
        if len(data) < 16:
            raise invalid
        box_size = int.from_bytes(data[8:16], "big")
        min_size = 16
    elif box_size == 0:  # atom extends to the end of the file
        box_size = len(data)
        min_size = 8
    else:
        min_size = 8
    if box_size < min_size or box_size > len(data):
        raise invalid


def _validate_webm(data: bytes) -> None:
    """Require a DocType element equal to ``webm`` in the bounded EBML header."""
    invalid = ValueError("File content does not match its media type")
    if len(data) < 4 or data[:4] != b"\x1a\x45\xdf\xa3":
        raise invalid

    def read_vint(pos: int, end: int, max_bytes: int, is_size: bool):
        """Decode one EBML VINT; IDs are raw bytes, sizes are their integer value."""
        if pos >= end:
            return None
        first = data[pos]
        marker = 0x80
        length = 0
        for candidate in range(1, max_bytes + 1):
            if first & marker:
                length = candidate
                break
            marker >>= 1
        if not length or pos + length > end:
            return None
        if is_size:
            value = first & (marker - 1)
            for byte in data[pos + 1:pos + length]:
                value = (value << 8) | byte
            if value == (1 << (7 * length)) - 1:  # unknown size
                return None
            return value, pos + length
        return data[pos:pos + length], pos + length

    header = read_vint(4, len(data), 8, is_size=True)
    if header is None:
        raise invalid
    header_size, pos = header
    end = min(pos + header_size, len(data))
    while pos < end:
        element = read_vint(pos, end, 4, is_size=False)
        if element is None:
            break
        element_id, value_pos = element
        payload = read_vint(value_pos, end, 8, is_size=True)
        if payload is None:
            break
        size, payload_pos = payload
        payload_end = payload_pos + size
        if payload_end > end:
            break
        if element_id == b"\x42\x82":  # DocType
            if data[payload_pos:payload_end] != b"webm":
                raise invalid
            return
        pos = payload_end
    raise invalid


# URL pattern for local school uploads (exact path match for security).
# Only rewrites exact server-minted paths: /api/v1/schools/{school_id}/uploads/{filename}
_SCHOOL_UPLOAD_RE = re.compile(
    r"^/api/v1/schools/(?P<school_id>\d+)/uploads/(?P<filename>[^/?#]+)$"
)

# School ids are small integers; reject absurdly long digit sequences before
# int() so a stored reference cannot hit Python's integer-conversion limit.
_MAX_SCHOOL_ID_DIGITS = 18

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _normalize_origin(origin: str | None) -> str:
    """Normalize a scheme://host[:port] origin for comparison, or "" if invalid.

    The effective port is normalised away when it is the scheme's default, so
    ``https://example.com`` and ``https://example.com:443`` compare equal.
    Origins carrying userinfo, a non-numeric/out-of-range port, or no host are
    rejected rather than guessed at.
    """
    text = str(origin or "").strip().rstrip("/")
    if not text:
        return ""
    try:
        parsed = urlparse(text)
        port = parsed.port  # raises ValueError for a malformed port
    except ValueError:
        return ""
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return ""
    if parsed.username or parsed.password:
        return ""
    if port is not None and not (0 < port < 65536):
        return ""
    effective = port if port is not None else _DEFAULT_PORTS.get(scheme)
    host_part = f"[{host}]" if ":" in host else host
    if effective is None or effective == _DEFAULT_PORTS.get(scheme):
        return f"{scheme}://{host_part}"
    return f"{scheme}://{host_part}:{effective}"


def _public_api_origins() -> list[str]:
    """The configured public API origins, split from their raw setting."""
    raw = settings.PUBLIC_API_ORIGINS
    if isinstance(raw, (list, tuple)):
        return [str(origin) for origin in raw]
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


def trusted_api_origins(request_origin: str | None = None) -> tuple[str, ...]:
    """Origins treated as this deployment's own API for absolute upload URLs.

    Combines the explicitly configured ``PUBLIC_API_ORIGINS``, the localhost
    gateway defaults used in development, and the current request origin (the
    gateway strips Host, so the request origin alone is not enough behind it).
    """
    candidates = [
        *_public_api_origins(),
        f"http://localhost:{settings.GATEWAY_PORT}",
        f"http://127.0.0.1:{settings.GATEWAY_PORT}",
        request_origin,
    ]
    seen = set()
    origins = []
    for candidate in candidates:
        normalized = _normalize_origin(candidate)
        if normalized and normalized not in seen:
            seen.add(normalized)
            origins.append(normalized)
    return tuple(origins)


def is_school_upload_url(
    url: str, trusted_origins: tuple[str, ...] = ()
) -> tuple[int, str] | None:
    """Check if a URL is a local school upload path.

    Returns (school_id, filename) if the URL matches the exact pattern
    ``/api/v1/schools/<school_id>/uploads/<filename>``, otherwise None.

    A relative path always matches. An absolute URL matches only when its
    origin is one of ``trusted_origins`` (the deployment's own API origin), so
    a same-origin absolute reference is treated exactly like its relative form
    while unrelated external origins stay unmatched. Malformed strings,
    legacy flat paths, and out-of-range ids all return None.
    """
    if not isinstance(url, str):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc:
        normalized = _normalize_origin(url)
        trusted = {_normalize_origin(origin) for origin in trusted_origins if origin}
        if not normalized or normalized not in trusted:
            return None  # external (untrusted) URL
    match = _SCHOOL_UPLOAD_RE.fullmatch(parsed.path)
    if match is None:
        return None
    digits = match["school_id"]
    if len(digits) > _MAX_SCHOOL_ID_DIGITS:
        return None
    try:
        school_id = int(digits)
    except ValueError:
        return None
    return school_id, match["filename"]


def extract_upload_filename(
    url: str, expected_school_id: int, trusted_origins: tuple[str, ...] = ()
) -> str | None:
    """Extract filename from a school upload URL if it belongs to the expected school.

    Returns the filename only if ``url`` is a same-school upload path (relative,
    or absolute on a trusted origin). Otherwise returns None (external URLs,
    other schools, unparseable strings, or out-of-range ids do not match).
    """
    parsed = is_school_upload_url(url, trusted_origins)
    if parsed is None:
        return None
    school_id, filename = parsed
    if school_id != expected_school_id:
        return None
    return filename
