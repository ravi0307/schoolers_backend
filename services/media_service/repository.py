"""Persistence for the school media gallery — a dedicated microservice so
gallery uploads and browsing are owned by one team/contract instead of living
inside the communication service alongside broadcasts."""
from datetime import datetime

from sqlalchemy.orm import Session

from common.dependencies import CurrentUser
from common.authz import is_school_admin
from common.exceptions import ForbiddenError, NotFoundError
from common.models import Media, Staff


def resolve_poster_name(db: Session, current_user: CurrentUser) -> str:
    """Derive the gallery poster's display name from the authenticated user
    rather than trusting client-supplied values."""
    # Teachers and staff post under their own name, so an account that isn't
    # linked to a live staff row must not be allowed to upload.
    if current_user.role in ("teacher", "staff"):
        if not current_user.linked_person_id:
            raise ForbiddenError(
                f"This {current_user.role} account isn't linked to a staff record"
            )
        person = (
            db.query(Staff)
            .filter(
                Staff.staff_id == current_user.linked_person_id,
                Staff.is_active.is_(True),
            )
            .first()
        )
        if not person:
            raise ForbiddenError("Staff record not found")
        return person.name

    if current_user.linked_person_id:
        staff = (
            db.query(Staff)
            .filter(
                Staff.staff_id == current_user.linked_person_id,
                Staff.is_active.is_(True),
            )
            .first()
        )
        if staff:
            return staff.name
    return "School Admin"


def create_media(db: Session, school_id: int, data: dict) -> Media:
    media = Media(school_id=school_id, **data)
    db.add(media)
    db.commit()
    db.refresh(media)
    return media


def validate_student_ids(db: Session, school_id: int, student_ids: list[int]) -> list[int]:
    """Verify explicit child links before any file is written or row committed."""
    unique_ids = sorted(set(student_ids or []))
    if not unique_ids:
        return unique_ids
    found = {
        row[0]
        for row in db.query(Student.student_id)
        .filter(
            Student.school_id == school_id,
            Student.is_active.is_(True),
            Student.student_id.in_(unique_ids),
        )
        .all()
    }
    if found != set(unique_ids):
        raise AppError("Student association is not valid for this school")
    return unique_ids


def create_media_with_students(
    db: Session, school_id: int, data: dict, student_ids: list[int]
) -> Media:
    """Stage the media row and its child links; the caller owns the commit.

    Batch uploads must be able to commit every row together, so no repository
    call may commit an individual item mid-batch.
    """
    media = Media(school_id=school_id, **data)
    db.add(media)
    db.flush()
    for student_id in validate_student_ids(db, school_id, student_ids):
        db.add(
            GalleryMediaStudent(
                media_id=media.media_id, student_id=student_id, school_id=school_id
            )
        )
    db.flush()
    return media


def gallery_student_ids(db: Session, media_id: int) -> list[int]:
    return [
        row[0]
        for row in db.query(GalleryMediaStudent.student_id).filter(
            GalleryMediaStudent.media_id == media_id
        ).all()
    ]


def list_pending_gallery_uploads(db: Session, school_id: int) -> list[Media]:
    """Teacher uploads awaiting an admin decision, newest first."""
    return (
        db.query(Media)
        .filter(
            Media.school_id == school_id,
            Media.is_active.is_(True),
            Media.publication_status == "draft",
        )
        .order_by(Media.created_at.desc(), Media.media_id.desc())
        .all()
    )


def decide_gallery_upload(
    db: Session,
    school_id: int,
    media_id: int,
    *,
    approve: bool,
    decided_by: int,
) -> Media:
    """Publish or reject one draft upload. Admin-only at the router boundary."""
    media = (
        db.query(Media)
        .filter(
            Media.media_id == media_id,
            Media.school_id == school_id,
            Media.is_active.is_(True),
        )
        .with_for_update()
        .first()
    )
    if media is None:
        raise NotFoundError("Media not found")
    if media.publication_status != "draft":
        raise ForbiddenError("Only pending gallery uploads can be reviewed")
    if approve:
        media.publication_status = "published"
        media.visibility = "parents"
        media.published_at = datetime.now()
    else:
        media.publication_status = "archived"
    media.modified_by = decided_by
    media.modified_at = datetime.now()
    db.commit()
    db.refresh(media)
    return media


def list_media(
    db: Session,
    school_id: int,
    class_id: int | None = None,
    parent_visible_only: bool = False,
) -> list[Media]:
    q = db.query(Media).filter(Media.school_id == school_id, Media.is_active.is_(True))
    if parent_visible_only:
        # Parents must not discover draft/staff media, including standalone
        # rows with no album (the album predicate only covers album members).
        q = q.outerjoin(
            GalleryAlbum, Media.album_id == GalleryAlbum.album_id
        ).filter(
            Media.visibility == "parents",
            Media.publication_status == "published",
            _parent_visible_album_filter(),
        )
    if class_id:
        q = q.filter(Media.class_id == class_id)
    return q.order_by(Media.created_at.desc()).all()


def get_media_for_write(db: Session, school_id: int, media_id: int, current_user: CurrentUser) -> Media:
    """Load an active gallery row the caller is allowed to change.

    A school admin may manage anything in their own school (correcting a
    colleague's caption is real work). Staff may only manage media they
    uploaded themselves. Rows with no recorded uploader predate authorship and
    stay admin-only rather than being attributed by name.
    """
    media = (
        db.query(Media)
        .filter(
            Media.media_id == media_id,
            Media.school_id == school_id,
            Media.is_active.is_(True),
        )
        .first()
    )
    # Cross-school and missing rows are both "not found": a teacher who guesses
    # another school's id must not learn that the row exists.
    if not media:
        raise NotFoundError("Media not found")
    if not is_school_admin(current_user.role) and media.uploader_user_id != current_user.user_id:
        raise ForbiddenError("You can only edit or remove media you uploaded")
    return media


def update_media(
    db: Session,
    media_id: int,
    media: Media,
    title: str | None = None,
    class_id: int | None = None,
    set_class_id: bool = False,
    file_url: str | None = None,
    media_kind: str | None = None,
    description: str | None = None,
    album_id: int | None = None,
    set_album_id: bool = False,
    thumbnail_url: str | None = None,
) -> Media:
    """Apply an approved edit to a gallery row.

    class_id needs an explicit set_class_id flag because None is a meaningful
    value here (clearing the class), not "leave it alone". Ownership and school
    scope are settled by get_media_for_write before this is called.
    """
    if title is not None:
        media.title = title
    if description is not None:
        media.description = description
    if set_class_id:
        media.class_id = class_id
    if set_album_id:
        media.album_id = album_id
    if file_url is not None:
        media.file_url = file_url
        media.media_kind = media_kind
        media.thumbnail_url = thumbnail_url
    # The commit is the write boundary. Any post-commit read (including
    # SQLAlchemy's lazy refresh) belongs to the caller, outside file-cleanup
    # paths; a failed read must not delete files behind a committed row.
    db.commit()
    return media


def delete_media(db: Session, school_id: int, media_id: int, current_user: CurrentUser) -> Media:
    media = get_media_for_write(db, school_id, media_id, current_user)
    media.is_active = False
    db.commit()
    db.refresh(media)
    return media


# ---------------------------------------------------------------------------
# Parent gallery
#
# Every query below starts from the school id resolved by require_school_scope
# (never a client parameter) and only returns rows published for parents.
# ---------------------------------------------------------------------------

from datetime import date, datetime, time, timedelta  # noqa: E402

from sqlalchemy import and_, case, func, or_  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from common.models import (  # noqa: E402
    AcademicYear,
    GalleryAlbum,
    GalleryCategory,
    GalleryMediaReport,
    GalleryMediaStudent,
    Parent,
    ParentStudent,
    Student,
)
from common.exceptions import AppError  # noqa: E402
from common.storage import signed_media_url  # noqa: E402


def authorized_student_ids(db: Session, school_id: int, current_user: CurrentUser) -> list[int]:
    """Student ids this parent is explicitly linked to in their own school."""
    if current_user.role != "parent" or not current_user.linked_person_id:
        return []
    rows = (
        db.query(ParentStudent.student_id)
        .join(Parent, Parent.parent_id == ParentStudent.parent_id)
        .join(Student, Student.student_id == ParentStudent.student_id)
        .filter(
            Parent.school_id == school_id,
            Parent.parent_id == current_user.linked_person_id,
            Student.school_id == school_id,
            Student.is_active.is_(True),
        )
        .all()
    )
    return [row[0] for row in rows]


def require_child(db: Session, school_id: int, current_user: CurrentUser, student_id: int) -> int:
    """Verify a child before using student_id as a filter, never trust it."""
    if student_id not in authorized_student_ids(db, school_id, current_user):
        raise NotFoundError("Student not found")
    return student_id


PARENT_VISIBLE_ALBUM_VISIBILITY = "parents"
PARENT_VISIBLE_ALBUM_STATUS = "published"


def album_is_parent_visible(album: GalleryAlbum | None) -> bool:
    """Python mirror of the SQL album predicate used by gallery reads."""
    return bool(
        album is not None
        and album.is_active
        and album.visibility == PARENT_VISIBLE_ALBUM_VISIBILITY
        and album.publication_status == PARENT_VISIBLE_ALBUM_STATUS
    )


def _parent_visible_album_filter():
    """SQL mirror of ``album_is_parent_visible`` for gallery list queries."""
    return or_(
        Media.album_id.is_(None),
        and_(
            GalleryAlbum.is_active.is_(True),
            GalleryAlbum.publication_status == PARENT_VISIBLE_ALBUM_STATUS,
            GalleryAlbum.visibility == PARENT_VISIBLE_ALBUM_VISIBILITY,
        ),
    )


def _visible_media_query(db: Session, school_id: int | None = None):
    query = db.query(
        Media,
        GalleryAlbum.title.label("album_title"),
        GalleryAlbum.event_date.label("album_event_date"),
        GalleryCategory.name.label("category_name"),
    ).filter(
        Media.is_active.is_(True),
        Media.publication_status == "published",
        Media.visibility == "parents",
    )
    if school_id is not None:
        query = query.filter(Media.school_id == school_id)
    return (
        query.outerjoin(GalleryAlbum, Media.album_id == GalleryAlbum.album_id)
        .outerjoin(GalleryCategory, GalleryAlbum.category_id == GalleryCategory.category_id)
        .filter(_parent_visible_album_filter())
    )


def visible_media_for_file(db: Session, file_url: str) -> Media | None:
    """Find the owning row for a stored preview/thumbnail URL.

    Serving bytes must use the same visibility rule as gallery reads, including
    the album's current state, so a signed URL cannot outlive an album hiding.
    """
    return (
        _visible_media_query(db)
        .with_entities(Media)
        .filter(or_(Media.file_url == file_url, Media.thumbnail_url == file_url))
        .first()
    )


def parent_media_row(db: Session, school_id: int, media_id: int) -> Media:
    row = _visible_media_query(db, school_id).filter(Media.media_id == media_id).first()
    if not row:
        raise NotFoundError("Media not found")
    return row.Media


def _media_view(row, child_activity_count: int = 0) -> dict:
    media = row.Media
    return {
        "media_id": media.media_id,
        "title": media.title,
        "description": media.description,
        "media_kind": media.media_kind,
        "preview_url": signed_media_url(media.media_id, media.school_id, media.file_url),
        "thumbnail_url": signed_media_url(media.media_id, media.school_id, media.thumbnail_url),
        "album_id": media.album_id,
        "album_title": row.album_title,
        "category_name": row.category_name,
        "event_date": row.album_event_date,
        "published_at": media.published_at or media.created_at,
        "duration_seconds": media.duration_seconds,
        # A legacy text-only row has no bytes to download, regardless of the
        # stored flag.
        "allow_download": bool(media.allow_download and media.file_url),
        "child_activity_count": child_activity_count,
    }


def list_parent_media(
    db: Session,
    school_id: int,
    *,
    search: str | None = None,
    media_type: str | None = None,
    album_id: int | None = None,
    class_id: int | None = None,
    category_id: int | None = None,
    academic_year_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    child_id: int | None = None,
    sort: str = "newest",
    page: int = 1,
    page_size: int = 12,
) -> dict:
    query = _visible_media_query(db, school_id)
    if search:
        needle = f"%{search.strip().lower()}%"
        query = query.filter(
            or_(func.lower(Media.title).like(needle), func.lower(Media.description).like(needle))
        )
    if media_type in ("image", "video"):
        query = query.filter(Media.media_kind == media_type)
    if album_id is not None:
        query = query.filter(Media.album_id == album_id)
    if class_id is not None:
        query = query.filter(Media.class_id == class_id)
    if category_id is not None:
        query = query.filter(GalleryAlbum.category_id == category_id)
    if academic_year_id is not None:
        query = query.filter(GalleryAlbum.academic_year_id == academic_year_id)
    if date_from:
        query = query.filter(Media.created_at >= datetime.combine(date_from, time.min))
    if date_to:
        query = query.filter(Media.created_at <= datetime.combine(date_to, time.max))
    if child_id is not None:
        query = query.join(
            GalleryMediaStudent, GalleryMediaStudent.media_id == Media.media_id
        ).filter(GalleryMediaStudent.student_id == child_id)

    total = query.count()
    order = {
        "newest": func.coalesce(Media.published_at, Media.created_at).desc(),
        "oldest": func.coalesce(Media.published_at, Media.created_at).asc(),
        "updated": Media.modified_at.desc(),
    }[sort if sort in ("newest", "oldest", "updated") else "newest"]
    rows = query.order_by(order, Media.media_id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return {
        "items": [_media_view(row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


def parent_media_view(db: Session, school_id: int, media_id: int) -> dict:
    row = _visible_media_query(db, school_id).filter(Media.media_id == media_id).first()
    if not row:
        raise NotFoundError("Media not found")
    return _media_view(row)


def get_album_for_write(db: Session, school_id: int, album_id: int) -> GalleryAlbum:
    album = (
        db.query(GalleryAlbum)
        .filter(GalleryAlbum.album_id == album_id, GalleryAlbum.school_id == school_id, GalleryAlbum.is_active.is_(True))
        .first()
    )
    if not album:
        raise NotFoundError("Album not found")
    return album


def album_view_for_write(db: Session, school_id: int, album_id: int) -> dict:
    album = get_album_for_write(db, school_id, album_id)
    category_name = None
    if album.category_id:
        category_name = (
            db.query(GalleryCategory.name)
            .filter(
                GalleryCategory.category_id == album.category_id,
                GalleryCategory.school_id == school_id,
            )
            .scalar()
        )
    row = type("AlbumRow", (), {"GalleryAlbum": album, "category_name": category_name})()
    return _album_view(db, row)


def parent_album_row(db: Session, school_id: int, album_id: int) -> GalleryAlbum:
    album = (
        db.query(GalleryAlbum)
        .filter(
            GalleryAlbum.album_id == album_id,
            GalleryAlbum.school_id == school_id,
            GalleryAlbum.is_active.is_(True),
            GalleryAlbum.publication_status == "published",
            GalleryAlbum.visibility == "parents",
        )
        .first()
    )
    if not album:
        raise NotFoundError("Album not found")
    return album


def parent_album_view(db: Session, school_id: int, album_id: int) -> dict:
    row = (
        db.query(GalleryAlbum, GalleryCategory.name.label("category_name"))
        .outerjoin(GalleryCategory, GalleryAlbum.category_id == GalleryCategory.category_id)
        .filter(
            GalleryAlbum.album_id == album_id,
            GalleryAlbum.school_id == school_id,
            GalleryAlbum.is_active.is_(True),
            GalleryAlbum.publication_status == "published",
            GalleryAlbum.visibility == "parents",
        )
        .first()
    )
    if not row:
        raise NotFoundError("Album not found")
    return _album_view(db, row)


def _album_view(db: Session, row) -> dict:
    album = row.GalleryAlbum
    counts = (
        db.query(
            func.count(Media.media_id).label("total"),
            func.sum(case((Media.media_kind == "image", 1), else_=0)).label("photos"),
            func.sum(case((Media.media_kind == "video", 1), else_=0)).label("videos"),
        )
        .filter(
            Media.album_id == album.album_id,
            Media.is_active.is_(True),
            Media.publication_status == "published",
            Media.visibility == "parents",
        )
        .one()
    )
    cover = None
    if album.cover_media_id:
        # A cover must clear the same parent-visibility gates as gallery media;
        # a stale or private cover id must never mint a preview token.
        cover_row = (
            db.query(Media)
            .filter(
                Media.media_id == album.cover_media_id,
                Media.school_id == album.school_id,
                Media.is_active.is_(True),
                Media.publication_status == "published",
                Media.visibility == "parents",
            )
            .first()
        )
        if cover_row:
            cover = signed_media_url(cover_row.media_id, cover_row.school_id, cover_row.file_url)
    return {
        "album_id": album.album_id,
        "title": album.title,
        "description": album.description,
        "category_id": album.category_id,
        "category_name": row.category_name,
        "cover_url": cover,
        "event_date": album.event_date,
        "published_at": album.published_at or album.created_at,
        "photo_count": int(counts.photos or 0),
        "video_count": int(counts.videos or 0),
        "media_count": int(counts.total or 0),
        # Management metadata. Teachers need to know whether an album is
        # parent-visible and who owns it before the UI offers edit/delete.
        # The teacher write endpoints re-serialize this dict through
        # TeacherAlbumRead; the parent read model drops these keys.
        "visibility": album.visibility,
        "publication_status": album.publication_status,
        "created_by": album.created_by,
        "created_at": album.created_at,
        "academic_year_id": album.academic_year_id,
    }


def list_parent_albums(
    db: Session,
    school_id: int,
    *,
    search: str | None = None,
    category_id: int | None = None,
    academic_year_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    has_event: bool | None = None,
    sort: str = "newest",
    page: int = 1,
    page_size: int = 12,
) -> dict:
    query = (
        db.query(GalleryAlbum, GalleryCategory.name.label("category_name"))
        .outerjoin(GalleryCategory, GalleryAlbum.category_id == GalleryCategory.category_id)
        .filter(
            GalleryAlbum.school_id == school_id,
            GalleryAlbum.is_active.is_(True),
            GalleryAlbum.publication_status == "published",
            GalleryAlbum.visibility == "parents",
        )
    )
    if search:
        needle = f"%{search.strip().lower()}%"
        query = query.filter(
            or_(func.lower(GalleryAlbum.title).like(needle), func.lower(GalleryAlbum.description).like(needle))
        )
    if category_id is not None:
        query = query.filter(GalleryAlbum.category_id == category_id)
    if academic_year_id is not None:
        query = query.filter(GalleryAlbum.academic_year_id == academic_year_id)
    if date_from:
        query = query.filter(GalleryAlbum.event_date >= date_from)
    if date_to:
        query = query.filter(GalleryAlbum.event_date <= date_to)
    if has_event is True:
        query = query.filter(GalleryAlbum.event_date.isnot(None))
    elif has_event is False:
        query = query.filter(GalleryAlbum.event_date.is_(None))

    total = query.count()
    published = func.coalesce(GalleryAlbum.published_at, GalleryAlbum.created_at)
    order = {
        "newest": published.desc(),
        "oldest": published.asc(),
        "updated": GalleryAlbum.modified_at.desc(),
    }[sort if sort in ("newest", "oldest", "updated") else "newest"]
    tiebreaker = (
        GalleryAlbum.album_id.asc()
        if sort == "oldest"
        else GalleryAlbum.album_id.desc()
    )
    rows = (
        query.order_by(order, tiebreaker)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "items": [_album_view(db, row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


def parent_gallery_summary(db: Session, school_id: int) -> dict:
    week_ago = datetime.utcnow() - timedelta(days=7)
    counts = (
        _visible_media_query(db, school_id)
        .with_entities(
            func.count(Media.media_id).label("total"),
            func.sum(case((Media.media_kind == "image", 1), else_=0)).label("photos"),
            func.sum(case((Media.media_kind == "video", 1), else_=0)).label("videos"),
            func.sum(
                case(
                    (
                        func.coalesce(Media.published_at, Media.created_at) >= week_ago,
                        1,
                    ),
                    else_=0,
                )
            ).label("recent"),
        )
        .one()
    )
    total_albums = (
        db.query(func.count(GalleryAlbum.album_id))
        .filter(
            GalleryAlbum.school_id == school_id,
            GalleryAlbum.is_active.is_(True),
            GalleryAlbum.publication_status == "published",
            GalleryAlbum.visibility == "parents",
        )
        .scalar()
        or 0
    )
    return {
        "total_photos": int(counts.photos or 0),
        "total_videos": int(counts.videos or 0),
        "total_albums": int(total_albums),
        "recently_added": int(counts.recent or 0),
    }


def list_parent_academic_years(db: Session, school_id: int) -> list[dict]:
    """Years that actually have something published for parents.

    The generic academics endpoint is feature-gated and can be disabled for a
    school; a gallery filter should still work whenever the gallery does.
    """
    album_years = db.query(GalleryAlbum.academic_year_id).filter(
        GalleryAlbum.school_id == school_id,
        GalleryAlbum.is_active.is_(True),
        GalleryAlbum.publication_status == "published",
        GalleryAlbum.visibility == "parents",
        GalleryAlbum.academic_year_id.isnot(None),
    )
    rows = (
        db.query(AcademicYear)
        .filter(
            AcademicYear.school_id == school_id,
            AcademicYear.is_active.is_(True),
            or_(AcademicYear.year_id.in_(album_years), AcademicYear.is_founding.is_(True)),
        )
        .order_by(AcademicYear.start_date.desc())
        .all()
    )
    return [{"year_id": row.year_id, "name": row.name} for row in rows]


def list_parent_categories(db: Session, school_id: int) -> list[dict]:
    rows = (
        db.query(GalleryCategory)
        .filter(GalleryCategory.school_id == school_id, GalleryCategory.is_active.is_(True))
        .order_by(GalleryCategory.name.asc())
        .all()
    )
    return [{"category_id": row.category_id, "name": row.name} for row in rows]


def list_parent_activities(db: Session, school_id: int, student_id: int, page: int, page_size: int) -> dict:
    result = list_parent_media(db, school_id, child_id=student_id, page=page, page_size=page_size)
    # The child banner reports the child's full footprint. Deriving it from the
    # current page would shrink the totals as the parent pages through.
    totals = (
        _visible_media_query(db, school_id)
        .with_entities(
            func.sum(case((Media.media_kind == "image", 1), else_=0)).label("photos"),
            func.sum(case((Media.media_kind == "video", 1), else_=0)).label("videos"),
            func.count(func.distinct(Media.album_id)).label("albums"),
        )
        .join(GalleryMediaStudent, GalleryMediaStudent.media_id == Media.media_id)
        .filter(GalleryMediaStudent.student_id == student_id)
        .one()
    )
    items = []
    for view in result["items"]:
        album = None
        if view["album_id"]:
            try:
                album_row = parent_album_row(db, school_id, view["album_id"])
                album = _album_view(
                    db,
                    type(
                        "AlbumRow",
                        (),
                        {
                            "GalleryAlbum": album_row,
                            "category_name": view.get("category_name"),
                        },
                    )(),
                )
            except NotFoundError:
                # The album can be hidden after the media page was read (Read
                # Committed); omit just its details, not the whole activity page.
                album = None
        items.append(
            {
                "media": view,
                "album": album,
                "student_id": student_id,
                "event_date": view.get("event_date"),
            }
        )
    return {
        **result,
        "items": items,
        "album_count": int(totals.albums or 0),
        "photo_count": int(totals.photos or 0),
        "video_count": int(totals.videos or 0),
    }


def _active_gallery_report(db: Session, school_id: int, media_id: int, user_id: int):
    return (
        db.query(GalleryMediaReport)
        .filter(
            GalleryMediaReport.school_id == school_id,
            GalleryMediaReport.media_id == media_id,
            GalleryMediaReport.reported_by == user_id,
            GalleryMediaReport.status.in_(("open", "in_review")),
        )
        .first()
    )


def create_gallery_report(
    db: Session,
    school_id: int,
    media_id: int,
    user_id: int,
    reason: str,
    description: str | None,
) -> tuple[GalleryMediaReport, bool]:
    parent_media_row(db, school_id, media_id)
    existing = _active_gallery_report(db, school_id, media_id, user_id)
    if existing:
        return existing, False
    report = GalleryMediaReport(
        school_id=school_id,
        media_id=media_id,
        reported_by=user_id,
        reason=reason,
        description=description,
    )
    db.add(report)
    try:
        db.commit()
    except IntegrityError:
        # Two submissions raced. The partial unique index is the final guard;
        # return the row that won instead of reporting a second active report.
        db.rollback()
        winner = _active_gallery_report(db, school_id, media_id, user_id)
        if winner:
            return winner, False
        raise
    db.refresh(report)
    return report, True


def _validate_school_category(db: Session, school_id: int, category_id: int | None) -> None:
    if category_id is None:
        return
    exists = (
        db.query(GalleryCategory.category_id)
        .filter(GalleryCategory.category_id == category_id, GalleryCategory.school_id == school_id)
        .first()
    )
    if not exists:
        raise AppError("Category not found")


def _validate_school_academic_year(db: Session, school_id: int, year_id: int | None) -> None:
    if year_id is None:
        return
    exists = (
        db.query(AcademicYear.year_id)
        .filter(
            AcademicYear.year_id == year_id,
            AcademicYear.school_id == school_id,
            AcademicYear.is_active.is_(True),
        )
        .first()
    )
    if not exists:
        raise AppError("Academic year not found")


def create_gallery_album(db: Session, school_id: int, data: dict, current_user: CurrentUser) -> GalleryAlbum:
    _validate_school_category(db, school_id, data.get("category_id"))
    _validate_school_academic_year(db, school_id, data.get("academic_year_id"))
    album = GalleryAlbum(school_id=school_id, created_by=current_user.user_id, **data)
    if album.publication_status == "published":
        album.published_at = datetime.utcnow()
    db.add(album)
    db.commit()
    db.refresh(album)
    return album


def update_gallery_album(db: Session, school_id: int, album_id: int, data: dict) -> GalleryAlbum:
    # Draft/private albums are valid write targets; parent_album_row would hide
    # them and make it impossible to publish a draft through the API.
    album = get_album_for_write(db, school_id, album_id)
    _validate_school_category(db, school_id, data.get("category_id"))
    if "academic_year_id" in data:
        _validate_school_academic_year(db, school_id, data["academic_year_id"])
    was_published = album.publication_status == "published"
    for key, value in data.items():
        setattr(album, key, value)
    if album.publication_status == "published" and not was_published:
        album.published_at = datetime.utcnow()
    db.commit()
    db.refresh(album)
    return album


def create_gallery_category(db: Session, school_id: int, name: str) -> GalleryCategory:
    category = GalleryCategory(school_id=school_id, name=name.strip())
    db.add(category)
    db.commit()
    db.refresh(category)
    return category


def set_media_students(db: Session, school_id: int, media_id: int, student_ids: list[int]) -> None:
    """Store only explicit, school-verified student associations."""
    media = db.query(Media).filter(Media.media_id == media_id, Media.school_id == school_id).first()
    if not media:
        raise NotFoundError("Media not found")
    unique_ids = validate_student_ids(db, school_id, student_ids)
    db.query(GalleryMediaStudent).filter(GalleryMediaStudent.media_id == media_id).delete(
        synchronize_session=False
    )
    for student_id in unique_ids:
        db.add(
            GalleryMediaStudent(media_id=media_id, student_id=student_id, school_id=school_id)
        )
    db.commit()