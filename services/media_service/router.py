"""
Schoolers Media Service — the school photo/video gallery.

Admins and teachers upload photos and short videos; parents can browse the
gallery read-only. Files are stored through the shared storage helpers and
served back under /media/files/{filename} so <img>/<video> tags render them
without needing an Authorization header (mirrors the schools uploads route).
Legacy rows may store a nested key such as ``<school>/images/<filename>``;
those are served by the companion path route after strict validation.
"""
import logging
from datetime import date
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Query, Response, UploadFile
from fastapi.params import File as FileParam, Form as FormParam, Query as QueryParam
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from common.database import get_db
from common.dependencies import require_role, require_school_scope, CurrentUser
from common.exceptions import AppError, ForbiddenError, NotFoundError
from common.models import Media, School
from common.parent_notifications import (
    notify_parents_for_parent_ids,
    parents_for_class,
    parents_for_school,
    parents_for_student,
    schedule_deliveries,
)
from common.storage import (
    ALLOWED_VIDEO_TYPES,
    delete_stored_media,
    media_type_for_filename,
    resolve_upload_path,
    save_media,
    validate_media_content,
    verify_media_signature,
)
import repository as repo
import thumbnails
from schemas import (
    GalleryAcademicYearRead,
    GalleryAlbumCreate,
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
)

router = APIRouter(prefix="/media", tags=["media"])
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


# Path shapes minted by older seed/import scripts. New uploads only ever use
# the flat form; the nested form is kept readable for backward compatibility.
_STORAGE_CATEGORIES = {"images", "videos", "documents"}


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
    student_ids = _plain(student_ids, [])

    content_type = file.content_type or ""
    data = await file.read()
    try:
        validate_media_content(data, content_type)
    except ValueError as exc:
        raise AppError(str(exc)) from exc
    school_name = _get_school_name(db, school_id)
    try:
        filename = save_media(data, content_type, school_id=school_id, school_name=school_name)
    except ValueError as exc:
        raise AppError(str(exc)) from exc

    if album_id is not None:
        repo.get_album_for_write(db, school_id, album_id)
    media_kind = _media_kind_for(content_type)
    thumbnail_url = (
        thumbnails.generate_thumbnail(data, filename, school_id, school_name)
        if media_kind == "image"
        else None
    )

    media = repo.create_media(
        db,
        school_id,
        {
            "title": title,
            "description": description,
            "posted_by": repo.resolve_poster_name(db, current_user),
            # Ownership is what later lets this uploader edit or remove the row,
            # so it is recorded here from the session and never from the client.
            "uploader_user_id": current_user.user_id,
            "class_id": class_id,
            "album_id": album_id,
            "file_url": f"/api/v1/media/files/{filename}",
            "media_kind": media_kind,
            "thumbnail_url": thumbnail_url,
            "visibility": "parents",
            "publication_status": "published",
            "allow_download": True,
        },
    )
    if student_ids:
        repo.set_media_students(db, school_id, media.media_id, student_ids)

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


@router.get("", response_model=list[MediaRead])
def list_media(
    class_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin", "staff")),
):
    return repo.list_media(db, school_id, class_id)


@router.get("/files/{filename}")
def serve_media_file(
    filename: str,
    expires: str | None = Query(default=None),
    token: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    return _serve_media_file(filename, expires, token, db)


@router.get("/files/{file_path:path}")
def serve_nested_media_file(
    file_path: str,
    expires: str | None = Query(default=None),
    token: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """Serve legacy storage keys such as ``<school>/images/photo.png``."""
    return _serve_media_file(file_path, expires, token, db)


def _serve_media_file(file_path, expires, token, db):
    basename = _safe_media_basename(file_path)
    parts = Path(file_path).parts

    # Look up the media row to get school context for school-scoped path
    # resolution. Draft, archived, private and soft-deleted rows have no
    # browser route to their bytes, even if a filename is guessed.
    media = (
        db.query(Media)
        .filter(
            Media.file_url == f"/api/v1/media/files/{file_path}",
            Media.is_active.is_(True),
            Media.publication_status == "published",
            Media.visibility == "parents",
        )
        .first()
    )
    expires = _plain(expires)
    token = _plain(token)
    if media and token and not verify_media_signature(token, expires or "", media.media_id, media.school_id):
        raise NotFoundError("File not found")

    # A nested key only makes sense when the owning row is available: it is
    # what ties the path to a school id and prevents guessing files by path.
    if len(parts) > 1 and not media:
        raise NotFoundError("File not found")
    if len(parts) == 3 and media and not parts[0].startswith(f"{media.school_id}-"):
        raise NotFoundError("File not found")

    school_id = media.school_id if media else None
    school = (
        db.query(School).filter(School.school_id == school_id).first()
        if school_id
        else None
    )
    # Map media_kind ("image"/"video") to the category directory name
    # ("images"/"videos") used when storing files. Older rows may have only
    # the nested key's category, which is validated against the allowlist by
    # _safe_media_basename above.
    category_map = {"image": "images", "video": "videos"}
    expected_category = category_map.get(media.media_kind) if media else None
    nested_category = parts[-2] if len(parts) > 1 else None
    if expected_category and nested_category and nested_category != expected_category:
        raise NotFoundError("File not found")
    category = expected_category or nested_category
    try:
        path = resolve_upload_path(
            basename,
            school_id=school_id,
            school_name=school.name if school else None,
            category=category,
        )
    except FileNotFoundError:
        raise NotFoundError("File not found") from None
    return FileResponse(path, media_type=media_type_for_filename(basename))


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

    if title is not None and not title.strip():
        raise AppError("Title cannot be empty")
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
    original_media_kind = media.media_kind  # Capture before update_media changes it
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
    # Only unlink after the row is committed and no longer points at the old
    # file, so a failure here can never leave a dangling reference.
    if new_file_url is not None:
        school_name = _get_school_name(db, school_id)
        delete_stored_media(previous_file_url, school_id=school_id, school_name=school_name, category=original_media_kind)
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
    if not media.allow_download:
        raise ForbiddenError("Download is not permitted for this media")
    school = db.query(School).filter(School.school_id == school_id).first()
    category = "images" if media.media_kind == "image" else "videos"
    try:
        path = resolve_upload_path(
            Path(media.file_url).name,
            school_id=school_id,
            school_name=school.name if school else None,
            category=category,
        )
    except FileNotFoundError:
        raise NotFoundError("Media file is unavailable") from None
    # Audit the sensitive operation without logging a storage path or token.
    logger.info(
        "gallery_download media_id=%s school_id=%s user_id=%s",
        media.media_id,
        school_id,
        current_user.user_id,
    )
    suffix = Path(media.file_url).suffix or ".bin"
    return FileResponse(
        path,
        media_type=media_type_for_filename(Path(media.file_url).name),
        filename=f"gallery-media-{media.media_id}{suffix}",
        headers={"Cache-Control": "private, no-store"},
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


@router.post("/gallery/albums", response_model=ParentAlbumRead, status_code=201)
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
    if album.publication_status == "published":
        _notify_gallery(
            db,
            background_tasks,
            school_id,
            title=f"New album: {album.title}",
            message=f"A new photo album is ready to view: {album.title}.",
            event_key=f"album:{album.album_id}:published",
            album_id=album.album_id,
        )
    return ParentAlbumRead.model_validate(
        repo.album_view_for_write(db, school_id, album.album_id)
    )


@router.patch("/gallery/albums/{album_id}", response_model=ParentAlbumRead)
def update_gallery_album(
    album_id: int,
    payload: GalleryAlbumCreate,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "staff")),
):
    repo.get_album_for_write(db, school_id, album_id)
    if not payload.title.strip():
        raise AppError("Album title cannot be empty")
    if payload.visibility not in ("parents", "private", "staff"):
        raise AppError("Invalid album visibility")
    if payload.publication_status not in ("published", "draft", "archived"):
        raise AppError("Invalid publication status")
    album = repo.update_gallery_album(db, school_id, album_id, payload.model_dump())
    if album.publication_status == "published":
        _notify_gallery(
            db,
            background_tasks,
            school_id,
            title=f"Album updated: {album.title}",
            message=f"The gallery album {album.title} has been updated.",
            event_key=f"album:{album.album_id}:updated",
            album_id=album.album_id,
        )
    return ParentAlbumRead.model_validate(
        repo.album_view_for_write(db, school_id, album_id)
    )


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