"""
Schoolers Media Service — the school photo/video gallery.

Admins and teachers upload photos and short videos; parents can browse the
gallery read-only. Files are stored through the shared storage helpers and
served back under /media/files/{filename} with a short-lived signature, so
<img>/<video> tags can render them without an Authorization header while an
unsigned stored key alone cannot fetch the bytes.
Legacy rows may store a nested key such as ``<school>/images/<filename>``;
those are served by the companion path route after strict validation.
"""
import logging
import re
from datetime import date
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Query, Response, UploadFile
from fastapi.params import File as FileParam, Form as FormParam, Query as QueryParam
from fastapi.responses import FileResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session

import common.storage as storage
from common.config import settings
from common.database import get_db
from common.dependencies import require_role, require_school_scope, CurrentUser
from common.exceptions import AppError, ForbiddenError, NotFoundError
from common.models import AcademicYear, GalleryAlbum, GalleryCategory, Media, School, SchoolClass, Student
from common.authz import is_school_admin
from common.parent_notifications import (
    notify_parents_for_parent_ids,
    parents_for_class,
    parents_for_school,
    parents_for_student,
    schedule_deliveries,
)
from common import teacher_scope
from common.teacher_notifications import notify_teacher
from common.storage import (
    ALLOWED_VIDEO_TYPES,
    media_type_for_filename,
    resolve_upload_path,
    save_media,
    validate_media_content,
    verify_media_signature,
)
import repository as repo
import thumbnails
from resources_api import router as resources_router
from schemas import (
    GalleryAcademicYearRead,
    GalleryAlbumCreate,
    GalleryAlbumUpdate,
    GalleryCategoryCreate,
    GalleryCategoryRead,
    GalleryReportCreate,
    GalleryReportRead,
    MediaRead,
    ParentActivityPage,
    ParentAlbumPage,
    ParentAlbumRead,
    ParentGalleryMediaRead,
    ParentGalleryPage,
    ParentGallerySummaryRead,
    TeacherAlbumRead,
)

router = APIRouter(prefix="/media", tags=["media"])
# Register the static /resources path before /{media_id}, which otherwise
# captures the literal segment and fails integer validation.
router.include_router(resources_router)
logger = logging.getLogger(__name__)

REPORT_REASONS = {
    "incorrect_association": "Incorrect media association",
    "privacy": "Privacy concern",
    "inappropriate": "Inappropriate content",
    "incorrect_description": "Incorrect description",
    "other": "Other",
}


def _plain(value, default=None):
    """Resolve FastAPI's default marker objects when handlers are called directly.

    The project's tests drive request handlers as ordinary functions, so an
    omitted optional form/query parameter is still the ``Form``/``Query`` marker
    rather than ``None``. At runtime FastAPI always passes a plain value.
    """
    return default if isinstance(value, (FormParam, QueryParam, FileParam)) else value


def _get_school_name(db: Session, school_id: int) -> str:
    school = db.query(School).filter(School.school_id == school_id).first()
    return school.name if school else ""


def _media_kind_for(content_type: str) -> str:
    return "video" if content_type in ALLOWED_VIDEO_TYPES else "image"


def _validate_multipart_text(title: str | None, description: str | None) -> None:
    """Apply Media column limits before any bytes are written to storage.

    FastAPI does not validate raw ``Form`` parameters against MediaCreate, so
    direct multipart uploads must enforce the same limits explicitly.
    """
    if title is not None:
        if not title.strip():
            raise AppError("Title cannot be empty")
        if len(title) > 150:
            raise AppError("Title must be 150 characters or fewer")
    if description is not None and len(description) > 500:
        raise AppError("Description must be 500 characters or fewer")


def _batch_gallery_title(title: str, index: int, total: int) -> str:
    """Add a batch suffix without exceeding Media.title's VARCHAR(150)."""
    if total == 1:
        return title
    suffix = f" ({index}/{total})"
    return f"{title[:150 - len(suffix)].rstrip()}{suffix}"


def _require_teacher_gallery_scope(
    db: Session,
    current_user: CurrentUser,
    school_id: int,
    class_id: int | None,
    student_ids: list[int],
) -> None:
    """A teacher may only tag classes/students they actually monitor."""
    if current_user.role != "teacher":
        return
    actor = teacher_scope.require_teacher_actor(current_user)
    if class_id is not None and not teacher_scope.can_monitor_class(db, actor, class_id, school_id=school_id):
        raise ForbiddenError("You can only upload to classes you're assigned to")
    if student_ids:
        rows = db.query(Student.student_id, Student.class_id).filter(
            Student.school_id == school_id,
            Student.is_active.is_(True),
            Student.student_id.in_(student_ids)
        ).all()
        if len(rows) != len(set(student_ids)):
            raise AppError("Student association is not valid for this school")
        if any(
            not teacher_scope.can_monitor_class(db, actor, row.class_id, school_id=school_id)
            for row in rows
        ):
            raise ForbiddenError("You can only tag students from your assigned classes")
        if class_id is not None and any(row.class_id != class_id for row in rows):
            raise AppError("Selected students must belong to the selected class")


def _require_album_owner(album, current_user: CurrentUser) -> None:
    if not is_school_admin(current_user.role) and album.created_by != current_user.user_id:
        raise ForbiddenError("You can only manage albums you created")


def _notify_parents_about_media(
    db: Session,
    school_id: int,
    media,
    album,
    class_id: int | None,
    student_ids: list[int],
    background_tasks: BackgroundTasks,
) -> None:
    """Send the existing parent gallery notification once a row is published."""
    if album is not None and not repo.album_is_parent_visible(album):
        return
    if student_ids:
        recipients = []
        for student_id in student_ids:
            recipients.extend(parents_for_student(db, student_id))
    else:
        recipients = (
            parents_for_class(db, school_id, class_id)
            if class_id is not None
            else parents_for_school(db, school_id)
        )
    created = notify_parents_for_parent_ids(
        db,
        school_id,
        [parent.parent_id for parent, _ in recipients],
        category="gallery",
        title=f"New gallery item: {media.title}",
        message=(
            f"A new {media.media_kind} was added to the school gallery: "
            f"{media.title}."
        ),
        source_module="media",
        source_type="gallery_media",
        source_event_key=f"media:{media.media_id}:published",
        priority="normal",
        deep_link=f"/parent/gallery?albumId={media.album_id or ''}&mediaId={media.media_id}",
    )
    if created:
        db.commit()
        schedule_deliveries(background_tasks, created)


def _file_response(path: Path, filename: str) -> FileResponse:
    """Serve bytes without caching; sandbox legacy SVG on the API origin."""
    media_type = media_type_for_filename(filename)
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if media_type == "image/svg+xml":
        headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return FileResponse(path, media_type=media_type, headers=headers)


# Path shapes minted by older seed/import scripts. New uploads only ever use
# the flat form; the nested form is kept readable for backward compatibility.
_STORAGE_CATEGORIES = {"images", "videos", "documents"}
_SCHOOL_DIR_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _is_school_directory(name: str, school_id: int) -> bool:
    """Accept only a slug directory belonging to this exact school id."""
    prefix = f"{school_id}-"
    slug = name[len(prefix):] if name.startswith(prefix) else ""
    return bool(slug) and bool(_SCHOOL_DIR_SLUG.fullmatch(slug))


def _current_school_directory(school_id: int, school_name: str | None) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", (school_name or "").strip()).strip("-").lower()
    return f"{school_id}-{slug or 'school'}"


def _safe_media_basename(file_path: str) -> str:
    """Return the filename component of a stored media key.

    Accepts ``<filename>``, ``<category>/<filename>`` and
    ``<school-dir>/<category>/<filename>``. Anything else — traversal,
    absolute paths, backslashes or deeper nesting — is rejected. The school
    directory itself is deliberately not trusted for path resolution; the
    owning Media row supplies the school id and category instead.
    """
    if not file_path or "//" in file_path:
        raise NotFoundError("File not found")
    parts = Path(file_path).parts
    if not parts or len(parts) > 3:
        raise NotFoundError("File not found")
    if any(
        part in {"", ".", ".."}
        or "/" in part
        or "\\" in part
        or part.startswith("/")
        for part in parts
    ):
        raise NotFoundError("File not found")
    if len(parts) >= 2 and parts[-2] not in _STORAGE_CATEGORIES:
        raise NotFoundError("File not found")
    basename = parts[-1]
    if Path(basename).name != basename or basename in {".", ".."}:
        raise NotFoundError("File not found")
    return basename


@router.post("", response_model=MediaRead, status_code=201)
async def upload_media(
    title: str = Form(...),
    class_id: int | None = Form(default=None),
    file: UploadFile = File(...),
    description: str | None = Form(default=None),
    album_id: int | None = Form(default=None),
    student_ids: list[int] = Form(default=[]),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "staff")),
    background_tasks: BackgroundTasks = None,
):
    description = _plain(description)
    album_id = _plain(album_id)
    class_id = _plain(class_id)
    student_ids = _plain(student_ids, [])
    _validate_multipart_text(title, description)

    class_id = int(class_id) if class_id is not None else None
    student_ids = [int(value) for value in (student_ids or [])]
    if class_id is not None and not db.query(SchoolClass.class_id).filter(
        SchoolClass.class_id == class_id, SchoolClass.school_id == school_id,
        SchoolClass.is_active.is_(True),
    ).first():
        raise AppError("Class is not valid for this school")
    _require_teacher_gallery_scope(db, current_user, school_id, class_id, student_ids)

    content_type = file.content_type or ""
    data = await file.read()
    # Reject oversized payloads before decoding them: an attacker should not
    # be able to spend CPU decompressing a multi-gigabyte raster to learn that
    # the upload was too large.
    if len(data) > settings.UPLOAD_MAX_BYTES:
        raise AppError("Media file must be 5 MB or smaller")
    try:
        validate_media_content(data, content_type)
    except ValueError as exc:
        raise AppError(str(exc)) from exc
    school_name = _get_school_name(db, school_id)

    # Validate every write target before a file exists: a missing album, an
    # unlinked teacher, or a foreign child must not leave an orphaned upload.
    album = repo.get_album_for_write(db, school_id, album_id) if album_id is not None else None
    if album is not None:
        _require_album_owner(album, current_user)
    student_ids = repo.validate_student_ids(db, school_id, student_ids)
    poster_name = repo.resolve_poster_name(db, current_user)

    try:
        filename = save_media(data, content_type, school_id=school_id, school_name=school_name)
    except ValueError as exc:
        raise AppError(str(exc)) from exc
    media_kind = _media_kind_for(content_type)
    thumbnail_url = (
        thumbnails.generate_thumbnail(data, filename, school_id, school_name)
        if media_kind == "image"
        else None
    )
    file_url = f"/api/v1/media/files/{filename}"

    try:
        media = repo.create_media_with_students(
            db,
            school_id,
            {
                "title": title,
                "description": description,
                "posted_by": poster_name,
                # Ownership is what later lets this uploader edit or remove the
                # row, so it comes from the session, never from the client.
                "uploader_user_id": current_user.user_id,
                "class_id": class_id,
                "album_id": album_id,
                "file_url": file_url,
                "media_kind": media_kind,
                "thumbnail_url": thumbnail_url,
                "visibility": "parents",
                "publication_status": "published",
                "allow_download": True,
            },
            student_ids,
        )
    except Exception:
        # The repository only stages the row and links, so a failure here means
        # nothing was committed. Removing the files is therefore safe.
        db.rollback()
        _delete_media_key(file_url, school_id, media_kind, school_name=school_name)
        if thumbnail_url:
            _delete_media_key(thumbnail_url, school_id, "image", school_name=school_name)
        raise
    db.commit()

    # Draft/private albums stay valid upload targets, but their titles and
    # links must not be pushed to parents while gallery reads hide the item.
    if album is not None and not repo.album_is_parent_visible(album):
        return media

    if student_ids:
        recipients = []
        for student_id in student_ids:
            recipients.extend(parents_for_student(db, student_id))
    else:
        recipients = (
            parents_for_class(db, school_id, class_id)
            if class_id is not None
            else parents_for_school(db, school_id)
        )
    created = notify_parents_for_parent_ids(
        db,
        school_id,
        [parent.parent_id for parent, _ in recipients],
        category="gallery",
        title=f"New gallery item: {media.title}",
        message=(
            f"A new {media.media_kind} was added to the school gallery: "
            f"{media.title}."
        ),
        source_module="media",
        source_type="gallery_media",
        source_event_key=f"media:{media.media_id}:published",
        priority="normal",
        deep_link=f"/parent/gallery?albumId={album_id or ''}&mediaId={media.media_id}",
    )
    if created:
        db.commit()
        schedule_deliveries(background_tasks, created)
    return media


@router.post("/gallery/uploads", response_model=list[MediaRead], status_code=201)
async def upload_gallery_batch(
    files: list[UploadFile] = File(...),
    title: str = Form(...),
    class_id: int | None = Form(default=None),
    album_id: int | None = Form(default=None),
    student_ids: list[int] = Form(default=[]),
    description: str | None = Form(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "staff")),
):
    """Upload several gallery files as drafts awaiting admin approval.

    The single-file upload above keeps its legacy immediate-publish behavior
    for existing clients. This teacher-portal path never exposes a new upload
    to parents until an authorized admin approves it.
    """
    description = _plain(description)
    album_id = _plain(album_id)
    class_id = _plain(class_id)
    student_ids = _plain(student_ids, [])
    files = _plain(files, [])
    _validate_multipart_text(title, description)
    if not files:
        raise AppError("At least one file is required")

    prepared = []
    for file in files:
        content_type = file.content_type or ""
        data = await file.read()
        if len(data) > settings.UPLOAD_MAX_BYTES:
            raise AppError("Media file must be 5 MB or smaller")
        try:
            validate_media_content(data, content_type)
        except ValueError as exc:
            raise AppError(str(exc)) from exc
        prepared.append((data, content_type))

    album = repo.get_album_for_write(db, school_id, album_id) if album_id is not None else None
    if album is not None:
        _require_album_owner(album, current_user)
    student_ids = repo.validate_student_ids(db, school_id, student_ids)
    class_id = int(class_id) if class_id is not None else None
    student_ids = [int(value) for value in (student_ids or [])]
    if class_id is not None and not db.query(SchoolClass.class_id).filter(
        SchoolClass.class_id == class_id, SchoolClass.school_id == school_id,
        SchoolClass.is_active.is_(True),
    ).first():
        raise AppError("Class is not valid for this school")
    _require_teacher_gallery_scope(db, current_user, school_id, class_id, student_ids)
    poster_name = repo.resolve_poster_name(db, current_user)
    school_name = _get_school_name(db, school_id)

    saved: list[tuple[str, str | None, str]] = []
    created: list = []
    try:
        for index, (data, content_type) in enumerate(prepared, start=1):
            filename = save_media(
                data, content_type, school_id=school_id, school_name=school_name
            )
            file_url = f"/api/v1/media/files/{filename}"
            media_kind = _media_kind_for(content_type)
            thumbnail_url = (
                thumbnails.generate_thumbnail(data, filename, school_id, school_name)
                if media_kind == "image"
                else None
            )
            saved.append((file_url, thumbnail_url, media_kind))
            batch_title = _batch_gallery_title(title, index, len(prepared))
            created.append(
                repo.create_media_with_students(
                    db,
                    school_id,
                    {
                        "title": batch_title,
                        "description": description,
                        "posted_by": poster_name,
                        "uploader_user_id": current_user.user_id,
                        "class_id": class_id,
                        "album_id": album_id,
                        "file_url": file_url,
                        "media_kind": media_kind,
                        "thumbnail_url": thumbnail_url,
                        "visibility": "parents",
                        "publication_status": "draft",
                        "allow_download": True,
                    },
                    student_ids,
                )
            )
        if current_user.role == "teacher" and created:
            notify_teacher(
                db,
                school_id=school_id,
                recipient_user_id=current_user.user_id,
                category="gallery",
                title="Gallery upload submitted",
                message=(
                    f"{len(created)} gallery item(s) were submitted for approval."
                ),
                source_module="media",
                source_type="gallery_upload_batch",
                source_event_key=f"media:upload-batch:{created[0].media_id}:submitted",
                deep_link="/teacher/gallery",
            )
        # One commit for the whole batch (and its notification). Nothing here
        # is durable yet, so a rollback cannot leave a draft without a file.
        db.commit()
    except Exception:
        db.rollback()
        for file_url, thumbnail_url, media_kind in saved:
            _delete_media_key(file_url, school_id, media_kind, school_name=school_name)
            if thumbnail_url:
                _delete_media_key(thumbnail_url, school_id, "image", school_name=school_name)
        raise
    return created


@router.get("", response_model=list[MediaRead])
def list_media(
    class_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin", "staff")),
):
    rows = repo.list_media(
        db,
        school_id,
        class_id,
        parent_visible_only=current_user.role == "parent",
    )
    if current_user.role == "parent":
        return rows
    if current_user.role == "staff":
        rows = [row for row in rows if row.uploader_user_id == current_user.user_id]
    elif not is_school_admin(current_user.role):
        actor = teacher_scope.require_teacher_actor(current_user)
        album_ids = {row.album_id for row in rows if row.album_id is not None}
        visible_album_ids = {
            row[0] for row in db.query(GalleryAlbum.album_id).filter(
                GalleryAlbum.school_id == school_id,
                GalleryAlbum.album_id.in_(album_ids) if album_ids else GalleryAlbum.album_id == -1,
                GalleryAlbum.is_active.is_(True), GalleryAlbum.visibility == "parents",
                GalleryAlbum.publication_status == "published",
            ).all()
        }
        rows = [
            row for row in rows
            if row.uploader_user_id == current_user.user_id
            or (
                row.visibility == "parents" and row.publication_status == "published"
                and (row.album_id is None or row.album_id in visible_album_ids)
                and (row.class_id is None or teacher_scope.can_monitor_class(
                    db, actor, row.class_id, school_id=school_id
                ))
            )
        ]
    result = []
    for row in rows:
        item = MediaRead.model_validate(row).model_dump()
        item["preview_url"] = storage.signed_media_url(
            row.media_id, row.school_id, row.file_url,
            audience=f"{current_user.role}:{current_user.user_id}",
        )
        result.append(MediaRead.model_validate(item))
    return result


@router.get("/files/{filename}")
def serve_media_file(
    filename: str,
    expires: str | None = Query(default=None),
    token: str | None = Query(default=None),
    audience: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    return _serve_media_file(filename, expires, token, db, _plain(audience))


@router.get("/files/{file_path:path}")
def serve_nested_media_file(
    file_path: str,
    expires: str | None = Query(default=None),
    token: str | None = Query(default=None),
    audience: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """Serve legacy storage keys such as ``<school>/images/photo.png``."""
    return _serve_media_file(file_path, expires, token, db, _plain(audience))


def _storage_location(
    file_url: str,
    media_kind: str | None = None,
    thumbnail: bool = False,
    school_id: int | None = None,
):
    """Validate a stored key and resolve its category directory.

    Preview, download, thumbnails and cleanup all go through here so a nested
    legacy image key cannot resolve to the videos directory (or vice versa),
    and a key cannot claim another school's directory segment.
    """
    if not file_url:
        raise NotFoundError("File not found")
    prefix = "/api/v1/media/files/"
    key = file_url[len(prefix):] if file_url.startswith(prefix) else file_url
    basename = _safe_media_basename(key)
    if "?" in basename or "#" in basename:
        raise NotFoundError("File not found")
    parts = Path(key).parts
    if school_id is not None and len(parts) == 3 and not _is_school_directory(parts[0], school_id):
        raise NotFoundError("File not found")
    nested_category = parts[-2] if len(parts) > 1 else None
    expected_category = (
        "images"
        if thumbnail or media_kind == "image"
        else "videos"
        if media_kind == "video"
        else None
    )
    if expected_category and nested_category and nested_category != expected_category:
        raise NotFoundError("File not found")
    return basename, expected_category or nested_category or "images", parts


def _resolve_media_path(
    basename: str,
    school_id: int,
    category: str,
    school_name: str | None = None,
    nested_school_dir: str | None = None,
    nested: bool = False,
) -> Path:
    """Find a file without depending on the school's *current* name.

    The school id is the stable owner. New files live under ``<id>-<slug>``,
    but a master can rename a school without moving bytes; older keys must stay
    reachable. Only directories with this school's id prefix are considered, so
    a crafted key can never cross into another school's storage.
    """
    candidates = []
    if nested_school_dir:
        if not _is_school_directory(nested_school_dir, school_id):
            raise NotFoundError("File not found")
        candidates.append(storage.get_upload_dir() / nested_school_dir / category / basename)
    if school_name is not None:
        candidates.append(
            storage.get_upload_dir()
            / _current_school_directory(school_id, school_name)
            / category
            / basename
        )
    root = storage.get_upload_dir()
    try:
        directories = sorted(
            (entry for entry in root.iterdir() if entry.is_dir()),
            key=lambda entry: entry.name,
        )
    except OSError:
        directories = []
    candidates.extend(
        directory / category / basename
        for directory in directories
        if _is_school_directory(directory.name, school_id)
    )
    for candidate in dict.fromkeys(candidates):
        if candidate.is_file():
            return candidate
    if nested:
        # A nested key names a school-scoped path. Falling back to the shared
        # flat directory would let it resolve a same-basename file owned by
        # another school.
        raise NotFoundError("File not found")
    # Old flat uploads live outside the per-school tree. resolve_upload_path
    # keeps that legacy lookup in one place and validates the basename again.
    try:
        return resolve_upload_path(
            basename,
            school_id=school_id,
            school_name=school_name,
            category=category,
        )
    except FileNotFoundError:
        raise NotFoundError("File not found") from None


def _delete_media_key(
    file_url: str | None,
    school_id: int,
    category: str | None,
    school_name: str | None = None,
) -> bool:
    """Unlink a stored gallery key, including nested legacy school keys."""
    if not file_url:
        return False
    try:
        # Best-effort cleanup must never turn a committed replacement into a
        # 404: an old key can name another school's directory, and validation
        # belongs inside the same boundary as path resolution.
        basename, resolved_category, parts = _storage_location(
            file_url, media_kind=category, school_id=school_id
        )
        path = _resolve_media_path(
            basename,
            school_id,
            resolved_category,
            school_name=school_name,
            nested_school_dir=parts[0] if len(parts) == 3 else None,
            nested=len(parts) > 1,
        )
    except (NotFoundError, FileNotFoundError):
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return True


def _serve_media_file(file_path, expires, token, db, audience=None):
    expires = _plain(expires)
    token = _plain(token)
    file_url = f"/api/v1/media/files/{file_path}"

    # Every byte served here needs a visible owning row. That row supplies the
    # school context and the same album-aware predicate gallery reads use, so
    # hiding a draft/private album immediately invalidates an issued link.
    media = repo.visible_media_for_file(db, file_url)
    publicly_visible = media is not None
    if media is None and audience:
        media = db.query(Media).filter(
            Media.is_active.is_(True),
            or_(Media.file_url == file_url, Media.thumbnail_url == file_url),
        ).first()
    if not media:
        raise NotFoundError("File not found")
    # A stored key is not a capability on its own: every preview needs a
    # complete, unexpired signature bound to the owning row. Missing either
    # parameter is indistinguishable from a forged one.
    if (
        not token
        or not expires
        or not verify_media_signature(token, expires, media.media_id, media.school_id, audience)
    ):
        raise NotFoundError("File not found")
    if not publicly_visible:
        # Scoped previews support teacher/staff browser tags for private or
        # draft uploads. Re-check ownership/role on every delivery; admins may
        # preview any item in their school. No audience claim means no access.
        try:
            role, user_id_text = audience.split(":", 1)
            audience_user_id = int(user_id_text)
        except (AttributeError, ValueError):
            raise NotFoundError("File not found") from None
        owner_preview = role in {"teacher", "staff"} and media.uploader_user_id == audience_user_id
        # The audience role string comes from the signed URL we issued, so it
        # must be validated against the same predicate that defines admin
        # access everywhere else — this keeps Sub-Admin previews working
        # (the literal "school_admin" string matches no defined role).
        admin_preview = is_school_admin(role)
        if not media.is_active or not (owner_preview or admin_preview):
            raise NotFoundError("File not found")

    basename, category, parts = _storage_location(
        file_url,
        media_kind=media.media_kind,
        thumbnail=media.thumbnail_url == file_url,
        school_id=media.school_id,
    )
    school = db.query(School).filter(School.school_id == media.school_id).first()
    path = _resolve_media_path(
        basename,
        media.school_id,
        category,
        school_name=school.name if school else None,
        nested_school_dir=parts[0] if len(parts) == 3 else None,
        nested=len(parts) > 1,
    )
    return _file_response(path, basename)


@router.get("/{media_id}", response_model=MediaRead)
def media_details(
    media_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "staff", "admin")),
):
    media = db.query(Media).filter(Media.media_id == media_id, Media.school_id == school_id, Media.is_active.is_(True)).first()
    if not media:
        raise NotFoundError("Media not found")
    if not _can_user_view_media(db, media, current_user, school_id):
        raise ForbiddenError("You cannot access this media")
    result = MediaRead.model_validate(media).model_dump()
    result["preview_url"] = storage.signed_media_url(
        media.media_id, media.school_id, media.file_url,
        audience=f"{current_user.role}:{current_user.user_id}",
    )
    return result


def _can_user_view_media(db: Session, media, current_user: CurrentUser, school_id: int) -> bool:
    if is_school_admin(current_user.role) or media.uploader_user_id == current_user.user_id:
        return True
    if current_user.role != "teacher" or media.visibility != "parents" or media.publication_status != "published":
        return False
    if media.album_id is not None:
        album = db.query(GalleryAlbum).filter(
            GalleryAlbum.album_id == media.album_id, GalleryAlbum.school_id == school_id,
            GalleryAlbum.is_active.is_(True), GalleryAlbum.visibility == "parents",
            GalleryAlbum.publication_status == "published",
        ).first()
        if not album:
            return False
    return media.class_id is None or teacher_scope.can_monitor_class(
        db, teacher_scope.require_teacher_actor(current_user), media.class_id,
        school_id=school_id,
    )


@router.get("/{media_id}/file")
def authenticated_media_file(
    media_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "staff", "admin")),
):
    media = db.query(Media).filter(
        Media.media_id == media_id, Media.school_id == school_id,
        Media.is_active.is_(True),
    ).first()
    if not media:
        raise NotFoundError("Media not found")
    if not _can_user_view_media(db, media, current_user, school_id):
        raise ForbiddenError("You cannot access this media")
    basename, category, parts = _storage_location(
        media.file_url, media_kind=media.media_kind, school_id=school_id
    )
    path = _resolve_media_path(
        basename, school_id, category, school_name=_get_school_name(db, school_id),
        nested_school_dir=parts[0] if len(parts) == 3 else None,
        nested=len(parts) > 1,
    )
    return _file_response(path, basename)


@router.patch("/{media_id}", response_model=MediaRead)
async def update_media(
    media_id: int,
    title: str | None = Form(default=None),
    class_id: int | None = Form(default=None),
    set_class_id: bool = Form(default=False),
    file: UploadFile | None = File(default=None),
    description: str | None = Form(default=None),
    album_id: int | None = Form(default=None),
    set_album_id: bool = Form(default=False),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "staff")),
):
    """Edit gallery metadata, optionally replacing the file.

    Role gates which endpoints exist; the ownership check inside
    get_media_for_write is what stops a teacher reaching a colleague's row, so
    it stays there rather than being duplicated per handler.
    """
    media = repo.get_media_for_write(db, school_id, media_id, current_user)

    description = _plain(description)
    album_id = _plain(album_id)
    set_album_id = _plain(set_album_id, False)
    file = _plain(file)

    _validate_multipart_text(title, description)
    if set_album_id and album_id is not None:
        repo.get_album_for_write(db, school_id, album_id)
    if not (
        title is not None
        or set_class_id
        or set_album_id
        or description is not None
        or file is not None
    ):
        raise AppError("Nothing to update")

    new_file_url = None
    media_kind = None
    thumbnail_url = None
    if file is not None and file.filename:
        content_type = file.content_type or ""
        data = await file.read()
        # Match upload: reject oversized bytes before decoding or storing them.
        if len(data) > settings.UPLOAD_MAX_BYTES:
            raise AppError("Media file must be 5 MB or smaller")
        school_name = _get_school_name(db, school_id)
        try:
            validate_media_content(data, content_type)
            filename = save_media(data, content_type, school_id=school_id, school_name=school_name)
        except ValueError as exc:
            raise AppError(str(exc)) from exc
        new_file_url = f"/api/v1/media/files/{filename}"
        media_kind = _media_kind_for(content_type)
        if media_kind == "image":
            thumbnail_url = thumbnails.generate_thumbnail(
                data, filename, school_id, school_name
            )

    previous_file_url = media.file_url
    previous_thumbnail_url = media.thumbnail_url
    original_media_kind = media.media_kind  # Capture before update_media changes it
    try:
        updated = repo.update_media(
            db,
            media_id,
            media,
            title=title,
            class_id=class_id,
            set_class_id=set_class_id,
            file_url=new_file_url,
            media_kind=media_kind,
            description=description,
            album_id=album_id,
            set_album_id=set_album_id,
            thumbnail_url=thumbnail_url,
        )
    except Exception:
        # A failed commit leaves the row pointing at the old file, so only the
        # newly written files may be removed. A post-commit read failure is not
        # in this path: update_media commits and returns without reading again.
        db.rollback()
        if new_file_url is not None:
            school_name = _get_school_name(db, school_id)
            _delete_media_key(new_file_url, school_id, media_kind, school_name=school_name)
            if thumbnail_url:
                _delete_media_key(thumbnail_url, school_id, "image", school_name=school_name)
        raise
    # Only unlink after the row is committed and no longer points at the old
    # file, so a failure here can never leave a dangling reference.
    if new_file_url is not None:
        school_name = _get_school_name(db, school_id)
        _delete_media_key(
            previous_file_url, school_id, original_media_kind, school_name=school_name
        )
        if previous_thumbnail_url and previous_thumbnail_url != new_file_url:
            _delete_media_key(
                previous_thumbnail_url, school_id, "image", school_name=school_name
            )
    return updated


@router.delete("/{media_id}", response_model=MediaRead)
def delete_media(
    media_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "staff")),
):
    # Soft delete, so the file is intentionally left on disk: an admin can still
    # restore or inspect the entry, and unreferenced files are a storage-cleanup
    # concern rather than a correctness one.
    return repo.delete_media(db, school_id, media_id, current_user)


# ---------------------------------------------------------------------------
# Teacher gallery upload approval (admin-only)
# ---------------------------------------------------------------------------


@router.get("/gallery/pending", response_model=list[MediaRead])
def pending_gallery_uploads(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.list_pending_gallery_uploads(db, school_id)


@router.post("/gallery/{media_id}/approve", response_model=MediaRead)
def approve_gallery_upload(
    media_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
    background_tasks: BackgroundTasks = None,
):
    media = repo.decide_gallery_upload(
        db, school_id, media_id, approve=True, decided_by=current_user.user_id
    )
    album = None
    if media.album_id is not None:
        try:
            album = repo.get_album_for_write(db, school_id, media.album_id)
        except NotFoundError:
            album = None
    _notify_parents_about_media(
        db,
        school_id,
        media,
        album,
        media.class_id,
        repo.gallery_student_ids(db, media.media_id),
        background_tasks,
    )
    if media.uploader_user_id and media.uploader_user_id != current_user.user_id:
        notify_teacher(
            db,
            school_id=school_id,
            recipient_user_id=media.uploader_user_id,
            category="gallery",
            title="Gallery upload approved",
            message=f"Your gallery item “{media.title}” is now visible to parents.",
            source_module="media",
            source_type="gallery_upload",
            source_event_key=f"media:{media.media_id}:approved",
            deep_link="/teacher/gallery",
        )
        db.commit()
    return media


@router.post("/gallery/{media_id}/reject", response_model=MediaRead)
def reject_gallery_upload(
    media_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    media = repo.decide_gallery_upload(
        db, school_id, media_id, approve=False, decided_by=current_user.user_id
    )
    if media.uploader_user_id and media.uploader_user_id != current_user.user_id:
        notify_teacher(
            db,
            school_id=school_id,
            recipient_user_id=media.uploader_user_id,
            category="gallery",
            title="Gallery upload not published",
            message=f"Your gallery item “{media.title}” was not approved for parents.",
            source_module="media",
            source_type="gallery_upload",
            source_event_key=f"media:{media.media_id}:rejected",
            deep_link="/teacher/gallery",
        )
        db.commit()
    return media


# ---------------------------------------------------------------------------
# Parent gallery (read-only, school-scoped)
# ---------------------------------------------------------------------------


def _parent_query_filters(
    search: str | None,
    media_type: str | None,
    album_id: int | None,
    class_id: int | None,
    category_id: int | None,
    academic_year_id: int | None,
    date_from: date | None,
    date_to: date | None,
    child_id: int | None,
    sort: str,
    page: int,
    page_size: int,
) -> dict:
    # A single place to normalise query parameters keeps every list view on the
    # same pagination/filter contract. Bounds are applied here as well as by
    # FastAPI so direct handler calls in tests cannot request unbounded pages.
    return {
        "search": _plain(search),
        "media_type": _plain(media_type),
        "album_id": _plain(album_id),
        "class_id": _plain(class_id),
        "category_id": _plain(category_id),
        "academic_year_id": _plain(academic_year_id),
        "date_from": _plain(date_from),
        "date_to": _plain(date_to),
        "child_id": _plain(child_id),
        "sort": _plain(sort, "newest"),
        "page": max(_plain(page, 1), 1),
        "page_size": min(max(_plain(page_size, 12), 1), 60),
    }


@router.get("/parent/gallery/summary", response_model=ParentGallerySummaryRead)
def parent_gallery_summary(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return ParentGallerySummaryRead.model_validate(
        repo.parent_gallery_summary(db, school_id)
    )


@router.get("/parent/gallery/categories", response_model=list[GalleryCategoryRead])
def parent_gallery_categories(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return [
        GalleryCategoryRead.model_validate(item)
        for item in repo.list_parent_categories(db, school_id)
    ]


@router.get("/parent/gallery/academic-years", response_model=list[GalleryAcademicYearRead])
def parent_gallery_academic_years(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return [
        GalleryAcademicYearRead.model_validate(item)
        for item in repo.list_parent_academic_years(db, school_id)
    ]


@router.get("/parent/gallery", response_model=ParentGalleryPage)
def parent_gallery_media(
    search: str | None = Query(default=None),
    media_type: str | None = Query(default=None),
    album_id: int | None = Query(default=None),
    class_id: int | None = Query(default=None),
    category_id: int | None = Query(default=None),
    academic_year_id: int | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    child_id: int | None = Query(default=None),
    sort: str = Query(default="newest"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=12, ge=1, le=60),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    child_id = _plain(child_id)
    if child_id is not None:
        repo.require_child(db, school_id, current_user, child_id)
    return ParentGalleryPage.model_validate(
        repo.list_parent_media(
            db,
            school_id,
            **_parent_query_filters(
                search,
                media_type,
                album_id,
                class_id,
                category_id,
                academic_year_id,
                date_from,
                date_to,
                child_id,
                sort,
                page,
                page_size,
            ),
        )
    )


@router.get("/parent/gallery/albums", response_model=ParentAlbumPage)
def parent_gallery_albums(
    search: str | None = Query(default=None),
    category_id: int | None = Query(default=None),
    academic_year_id: int | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    has_event: bool | None = Query(default=None),
    sort: str = Query(default="newest"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=12, ge=1, le=60),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return ParentAlbumPage.model_validate(
        repo.list_parent_albums(
            db,
            school_id,
            search=_plain(search),
            category_id=_plain(category_id),
            academic_year_id=_plain(academic_year_id),
            date_from=_plain(date_from),
            date_to=_plain(date_to),
            has_event=has_event,
            sort=_plain(sort, "newest"),
            page=max(_plain(page, 1), 1),
            page_size=min(max(_plain(page_size, 12), 1), 60),
        )
    )


@router.get("/parent/gallery/albums/{album_id}", response_model=ParentAlbumRead)
def parent_gallery_album(
    album_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return ParentAlbumRead.model_validate(
        repo.parent_album_view(db, school_id, album_id)
    )


@router.get("/parent/gallery/children/{student_id}/activities", response_model=ParentActivityPage)
def parent_child_activities(
    student_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=12, ge=1, le=60),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    # The child id from the URL is never trusted until this check passes.
    repo.require_child(db, school_id, current_user, student_id)
    return ParentActivityPage.model_validate(
        repo.list_parent_activities(
            db,
            school_id,
            student_id,
            max(_plain(page, 1), 1),
            min(max(_plain(page_size, 12), 1), 60),
        )
    )


@router.get("/parent/gallery/media/{media_id}", response_model=ParentGalleryMediaRead)
def parent_gallery_media_detail(
    media_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return ParentGalleryMediaRead.model_validate(
        repo.parent_media_view(db, school_id, media_id)
    )


@router.get("/parent/gallery/media/{media_id}/download")
def parent_gallery_media_download(
    media_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    media = repo.parent_media_row(db, school_id, media_id)
    if not media.allow_download or not media.file_url:
        raise ForbiddenError("Download is not permitted for this media")
    basename, category, parts = _storage_location(
        media.file_url, media_kind=media.media_kind, school_id=school_id
    )
    school = db.query(School).filter(School.school_id == school_id).first()
    try:
        path = _resolve_media_path(
            basename,
            school_id,
            category,
            school_name=school.name if school else None,
            nested_school_dir=parts[0] if len(parts) == 3 else None,
            nested=len(parts) > 1,
        )
    except NotFoundError:
        raise NotFoundError("Media file is unavailable") from None
    # Audit the sensitive operation without logging a storage path or token.
    logger.info(
        "gallery_download media_id=%s school_id=%s user_id=%s",
        media.media_id,
        school_id,
        current_user.user_id,
    )
    suffix = Path(basename).suffix or ".bin"
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if media_type_for_filename(basename) == "image/svg+xml":
        headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return FileResponse(
        path,
        media_type=media_type_for_filename(basename),
        filename=f"gallery-media-{media.media_id}{suffix}",
        headers=headers,
    )


@router.post(
    "/parent/gallery/media/{media_id}/reports",
    response_model=GalleryReportRead,
    status_code=201,
)
def parent_gallery_media_report(
    media_id: int,
    payload: GalleryReportCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    reason = (payload.reason or "").strip()
    if reason not in REPORT_REASONS:
        raise AppError("Invalid report reason")
    description = (payload.description or "").strip() or None
    if description and len(description) > 1000:
        raise AppError("Explanation must be 1000 characters or fewer")
    report, created = repo.create_gallery_report(
        db, school_id, media_id, current_user.user_id, reason, description
    )
    logger.info(
        "gallery_report media_id=%s school_id=%s user_id=%s reason=%s created=%s",
        media_id,
        school_id,
        current_user.user_id,
        reason,
        created,
    )
    response = GalleryReportRead.model_validate(report)
    response.duplicate = not created
    return response


# ---------------------------------------------------------------------------
# Staff gallery management (parents never reach these routes)
# ---------------------------------------------------------------------------


def _notify_gallery(
    db: Session,
    background_tasks: BackgroundTasks,
    school_id: int,
    *,
    title: str,
    message: str,
    event_key: str,
    album_id: int | None,
    parent_ids: list[int] | None = None,
    student_id: int | None = None,
) -> None:
    from common.parent_notifications import parents_for_student  # local to keep imports tidy

    recipients = parent_ids
    if recipients is None:
        if student_id is not None:
            recipients = [
                parent.parent_id for parent, _ in parents_for_student(db, student_id)
            ]
        else:
            recipients = [
                parent.parent_id for parent, _ in parents_for_school(db, school_id)
            ]
    created = notify_parents_for_parent_ids(
        db,
        school_id,
        recipients,
        category="gallery",
        title=title,
        message=message,
        source_module="media",
        source_type="gallery_album",
        source_event_key=event_key,
        priority="normal",
        student_id=student_id,
        deep_link=f"/parent/gallery?albumId={album_id or ''}",
    )
    if created:
        db.commit()
        schedule_deliveries(background_tasks, created)


@router.post("/gallery/albums", response_model=TeacherAlbumRead, status_code=201)
def create_gallery_album(
    payload: GalleryAlbumCreate,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "staff")),
):
    if not payload.title.strip():
        raise AppError("Album title cannot be empty")
    if payload.visibility not in ("parents", "private", "staff"):
        raise AppError("Invalid album visibility")
    if payload.publication_status not in ("published", "draft", "archived"):
        raise AppError("Invalid publication status")
    album = repo.create_gallery_album(
        db, school_id, payload.model_dump(), current_user
    )
    if repo.album_is_parent_visible(album):
        _notify_gallery(
            db,
            background_tasks,
            school_id,
            title=f"New album: {album.title}",
            message=f"A new photo album is ready to view: {album.title}.",
            event_key=f"album:{album.album_id}:published",
            album_id=album.album_id,
        )
    return TeacherAlbumRead.model_validate(
        repo.album_view_for_write(db, school_id, album.album_id)
    )


@router.get("/gallery/teacher")
def teacher_gallery_page(
    q: str | None = Query(default=None, max_length=150),
    media_kind: str | None = Query(default=None, pattern="^(image|video)$"),
    album_id: int | None = None,
    status: str | None = Query(default=None, pattern="^(published|draft|archived)$"),
    mine: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "staff", "admin")),
):
    query = db.query(Media).filter(Media.school_id == school_id, Media.is_active.is_(True))
    assigned = []
    if current_user.role == "teacher":
        actor = teacher_scope.require_teacher_actor(current_user)
        assigned = [row.class_id for row in db.query(SchoolClass.class_id).filter(
            SchoolClass.school_id == school_id, SchoolClass.is_active.is_(True)
        ).all() if teacher_scope.can_monitor_class(db, actor, row.class_id, school_id=school_id)]
        if not mine:
            query = query.outerjoin(GalleryAlbum, Media.album_id == GalleryAlbum.album_id).filter(or_(
                Media.uploader_user_id == current_user.user_id,
                ((Media.visibility == "parents") & (Media.publication_status == "published") & (
                    Media.class_id.is_(None) | Media.class_id.in_(assigned)
                ) & (Media.album_id.is_(None) | ((GalleryAlbum.is_active.is_(True)) & (GalleryAlbum.visibility == "parents") & (GalleryAlbum.publication_status == "published")))),
            ))
    elif not is_school_admin(current_user.role):
        query = query.filter(Media.uploader_user_id == current_user.user_id)
    if mine:
        query = query.filter(Media.uploader_user_id == current_user.user_id)
    if media_kind:
        query = query.filter(Media.media_kind == media_kind)
    if album_id is not None:
        query = query.filter(Media.album_id == album_id)
    if status:
        query = query.filter(Media.publication_status == status)
    if q:
        pattern = f"%{q.strip()}%"
        query = query.filter(or_(Media.title.ilike(pattern), Media.description.ilike(pattern)))
    total = query.count()
    rows = query.order_by(Media.created_at.desc(), Media.media_id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    summary_query = db.query(Media).filter(Media.school_id == school_id, Media.is_active.is_(True))
    if mine:
        summary_query = summary_query.filter(Media.uploader_user_id == current_user.user_id)
    elif not is_school_admin(current_user.role):
        if current_user.role == "teacher":
            summary_query = summary_query.outerjoin(GalleryAlbum, Media.album_id == GalleryAlbum.album_id).filter(or_(
                Media.uploader_user_id == current_user.user_id,
                (Media.visibility == "parents") & (Media.publication_status == "published") & (
                    Media.class_id.is_(None) | Media.class_id.in_(assigned)
                ) & (Media.album_id.is_(None) | ((GalleryAlbum.is_active.is_(True)) & (GalleryAlbum.visibility == "parents") & (GalleryAlbum.publication_status == "published"))),
            ))
        else:
            summary_query = summary_query.filter(Media.uploader_user_id == current_user.user_id)
    album_summary = db.query(GalleryAlbum.album_id).filter(
        GalleryAlbum.school_id == school_id, GalleryAlbum.is_active.is_(True)
    )
    if not is_school_admin(current_user.role):
        if current_user.role == "teacher":
            album_summary = album_summary.filter(or_(
                GalleryAlbum.created_by == current_user.user_id,
                (GalleryAlbum.visibility == "parents") & (GalleryAlbum.publication_status == "published") & (
                    GalleryAlbum.album_id.in_(db.query(Media.album_id).filter(
                        Media.school_id == school_id, Media.is_active.is_(True),
                        or_(Media.class_id.is_(None), Media.class_id.in_(assigned)),
                    ))
                ),
            ))
        else:
            album_summary = album_summary.filter(GalleryAlbum.created_by == current_user.user_id)
    return {
        "items": [
            {**MediaRead.model_validate(row).model_dump(), "preview_url": storage.signed_media_url(
                row.media_id, row.school_id, row.file_url,
                audience=f"{current_user.role}:{current_user.user_id}",
            )}
            for row in rows
        ],
        "total": total, "page": page, "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
        "summary": {
            "photos": summary_query.filter(Media.media_kind == "image").count(),
            "videos": summary_query.filter(Media.media_kind == "video").count(),
            "drafts": summary_query.filter(Media.publication_status == "draft").count(),
            "albums": album_summary.count(),
        },
    }


@router.get("/gallery/categories/managed", response_model=list[GalleryCategoryRead])
def managed_gallery_categories(
    db: Session = Depends(get_db), school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "staff", "admin")),
):
    return [
        GalleryCategoryRead(category_id=row.category_id, name=row.name)
        for row in db.query(GalleryCategory).filter(
            GalleryCategory.school_id == school_id, GalleryCategory.is_active.is_(True)
        ).order_by(GalleryCategory.name.asc()).all()
    ]


@router.get("/gallery/academic-years/managed", response_model=list[GalleryAcademicYearRead])
def managed_gallery_academic_years(
    db: Session = Depends(get_db), school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "staff", "admin")),
):
    return [
        GalleryAcademicYearRead(year_id=row.year_id, name=row.name)
        for row in db.query(AcademicYear).filter(
            AcademicYear.school_id == school_id
        ).order_by(AcademicYear.start_date.desc()).all()
    ]


@router.get("/gallery/albums/managed")
def managed_gallery_albums(
    page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100),
    q: str | None = Query(default=None, max_length=150),
    db: Session = Depends(get_db), school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "staff", "admin")),
):
    query = db.query(GalleryAlbum).filter(GalleryAlbum.school_id == school_id, GalleryAlbum.is_active.is_(True))
    if not is_school_admin(current_user.role):
        if current_user.role == "teacher":
            actor = teacher_scope.require_teacher_actor(current_user)
            allowed_classes = [row.class_id for row in db.query(SchoolClass.class_id).filter(SchoolClass.school_id == school_id, SchoolClass.is_active.is_(True)).all() if teacher_scope.can_monitor_class(db, actor, row.class_id, school_id=school_id)]
            query = query.filter(or_(
                GalleryAlbum.created_by == current_user.user_id,
                (GalleryAlbum.visibility == "parents") & (GalleryAlbum.publication_status == "published") &
                GalleryAlbum.album_id.in_(db.query(Media.album_id).filter(
                    Media.school_id == school_id, Media.is_active.is_(True),
                    or_(Media.class_id.is_(None), Media.class_id.in_(allowed_classes)),
                )),
            ))
        else:
            query = query.filter(GalleryAlbum.created_by == current_user.user_id)
    if q:
        query = query.filter(GalleryAlbum.title.ilike(f"%{q.strip()}%"))
    total = query.count()
    albums = query.order_by(GalleryAlbum.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return {"items": [repo.album_view_for_write(db, school_id, a.album_id) for a in albums], "total": total, "page": page, "page_size": page_size, "total_pages": (total + page_size - 1) // page_size}


@router.patch("/gallery/albums/{album_id}", response_model=TeacherAlbumRead)
def update_gallery_album(
    album_id: int,
    payload: GalleryAlbumUpdate,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "staff")),
):
    existing_album = repo.get_album_for_write(db, school_id, album_id)
    _require_album_owner(existing_album, current_user)
    data = payload.model_dump(exclude_unset=True)
    if "title" in data and (not data["title"] or not data["title"].strip()):
        raise AppError("Album title cannot be empty")
    if "visibility" in data and data["visibility"] not in ("parents", "private", "staff"):
        raise AppError("Invalid album visibility")
    if "publication_status" in data and data["publication_status"] not in (
        "published", "draft", "archived"
    ):
        raise AppError("Invalid publication status")
    album = repo.update_gallery_album(db, school_id, album_id, data)
    if repo.album_is_parent_visible(album):
        _notify_gallery(
            db,
            background_tasks,
            school_id,
            title=f"Album updated: {album.title}",
            message=f"The gallery album {album.title} has been updated.",
            event_key=f"album:{album.album_id}:updated",
            album_id=album.album_id,
        )
    return TeacherAlbumRead.model_validate(
        repo.album_view_for_write(db, school_id, album_id)
    )


@router.delete("/gallery/albums/{album_id}", status_code=204)
def delete_gallery_album(
    album_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "staff")),
):
    album = repo.get_album_for_write(db, school_id, album_id)
    _require_album_owner(album, current_user)
    album.is_active = False
    album.modified_by = current_user.user_id
    db.commit()
    return Response(status_code=204)


@router.post("/gallery/categories", response_model=GalleryCategoryRead, status_code=201)
def create_gallery_category(
    payload: GalleryCategoryCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "staff")),
):
    name = (payload.name or "").strip()
    if not name:
        raise AppError("Category name cannot be empty")
    category = repo.create_gallery_category(db, school_id, name)
    return {"category_id": category.category_id, "name": category.name}
