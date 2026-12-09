from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import Text, func
from sqlalchemy.orm import Session

from common.database import get_db
from common.authz import SUBMASTER_ROLE
from common.authz import is_school_admin
from common.dependencies import (
    require_role,
    require_examinations_enabled,
    get_optional_current_user,
    CurrentUser,
)
from common.exceptions import (
    NotFoundError,
    ForbiddenError,
    AppError,
    UnauthorizedError,
)
from common.support_access import can_view_support_ticket
from common.storage import (
    ALLOWED_IMAGE_TYPES,
    CATEGORY_DOCUMENTS,
    CATEGORY_IMAGES,
    CATEGORY_VIDEOS,
    media_type_for_filename,
    resolve_upload_path,
    save_document,
    save_image,
    extract_upload_filename,
    trusted_api_origins,
)
import repository as repo
from common.models import School
from schemas import (
    SchoolCreate, SchoolUpdate, SchoolRead, FeatureFlags, SchoolStatusUpdate, SchoolStats,
    MarkingSystemUpdate, SchoolFeatures, SchoolAuditRead,
)

router = APIRouter(prefix="/schools", tags=["schools"])


def _guard_school_access(actor: CurrentUser, school_id: int) -> None:
    """Guard school access based on role.

    Master and Sub-Master: allowed to access any school (including deleted).
    Admin and Sub-Admin: allowed only their own school.
    Other roles: denied (should not reach this guard).

    Raises ForbiddenError if the actor cannot access the school.
    """
    if is_school_admin(actor.role):
        if actor.school_id != school_id:
            raise ForbiddenError("Not allowed to access this school")
    # Master and Sub-Master have full access; other roles are not admitted
    # to this guard at all (they don't need it for their own school-scoped data).


def _get_or_404(db: Session, school_id: int):
    school = repo.get_school(db, school_id)
    if not school:
        raise NotFoundError(f"School {school_id} not found")
    return school


def _require_school(db: Session, school_id: int, current_user: CurrentUser) -> School:
    """Resolve a school the caller is actually allowed to touch.

    Master: any active school. Sub-Master: only schools they created — a
    school owned by anyone else is reported as not found, so scope misses
    cannot be used to probe which ids exist. School Admin: own school only,
    keeping the historical 403 for another school.
    """
    school = repo.get_school(db, school_id)
    if not school:
        raise NotFoundError(f"School {school_id} not found")
    if current_user.role == SUBMASTER_ROLE and school.created_by_user_id != current_user.user_id:
        raise NotFoundError(f"School {school_id} not found")
    if is_school_admin(current_user.role) and current_user.school_id != school_id:
        raise ForbiddenError("Not allowed to access this school")
    return school


async def _save_school_logo(
    school_id: int,
    file: UploadFile,
    db: Session,
    current_user: CurrentUser,
):
    school = _require_school(db, school_id, current_user)

    content_type = file.content_type or ""
    if content_type not in ALLOWED_IMAGE_TYPES:
        raise AppError("Only JPEG, PNG, GIF, WebP, and SVG images are allowed")
    data = await file.read()
    try:
        filename = save_image(data, content_type, school_id=school.school_id, school_name=school.name)
    except ValueError as exc:
        raise AppError(str(exc)) from exc

    school.logo_url = f"/api/v1/schools/uploads/{filename}"
    db.commit()
    db.refresh(school)
    return {"url": school.logo_url, "filename": filename, "school_id": school_id}


@router.api_route("/{school_id}/upload", methods=["POST", "PUT", "PATCH"])
async def upload_school_logo(
    school_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master", "admin")),
):
    return await _save_school_logo(school_id, file, db, current_user)


@router.api_route("/upload", methods=["POST", "PUT", "PATCH"])
async def upload_school_logo_legacy(
    school_id: int | None = Form(default=None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master", "admin")),
):
    if school_id is None:
        school_id = current_user.school_id
    if school_id is None:
        raise ForbiddenError("school_id is required for users without a school")
    return await _save_school_logo(school_id, file, db, current_user)


@router.api_route("/{school_id}/documents/upload", methods=["POST", "PUT", "PATCH"])
async def upload_student_document(
    school_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master", "admin")),
):
    """Upload a student document (PDF, DOC/DOCX, or JPEG/PNG) to file storage."""
    school = _require_school(db, school_id, current_user)

    content_type = file.content_type or ""
    data = await file.read()
    try:
        filename = save_document(data, content_type, school_id=school.school_id, school_name=school.name)
    except ValueError as exc:
        raise AppError(str(exc)) from exc

    return {"url": f"/api/v1/schools/{school_id}/uploads/{filename}", "filename": filename}


@router.get("/{school_id}/uploads/{filename}")
def serve_school_upload(
    school_id: int,
    filename: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: CurrentUser | None = Depends(get_optional_current_user),
):
    """Serve any file uploaded for one school.

    The legacy /uploads/{filename} route resolves the school from the logo_url
    column, which only works for logos. Documents are not referenced there,
    so their URLs carry the school id and are resolved directly.

    The route stays public for ordinary school files (logos must render in
    <img> tags without a token). But when a support ticket references the
    file, it is served only to callers who could read that ticket — the same
    scope rule the support API applies, enforced here too so a shared URL
    cannot leak a ticket's attachment to whoever guesses it.
    """
    school = _get_or_404(db, school_id)
    _guard_support_referenced_file(
        db,
        current_user,
        filename,
        school.school_id,
        trusted_origins=_request_origins(request),
        public_logo_url=school.logo_url,
    )
    for category in (CATEGORY_DOCUMENTS, CATEGORY_IMAGES, CATEGORY_VIDEOS):
        try:
            path = resolve_upload_path(
                filename,
                school_id=school.school_id,
                school_name=school.name,
                category=category,
            )
        except FileNotFoundError:
            continue
        return FileResponse(path, media_type=media_type_for_filename(filename))
    raise NotFoundError("File not found")


def _request_origins(request: Request) -> tuple[str, ...]:
    """The public origin(s) this upload route is reached on."""
    return trusted_api_origins(str(request.base_url))


def _guard_support_referenced_file(
    db: Session,
    current_user: CurrentUser | None,
    filename: str,
    school_id: int,
    trusted_origins: tuple[str, ...] = (),
    public_logo_url: str | None = None,
) -> None:
    """Require ticket-level access when a support ticket references a file.

    Matches only references that name this school's canonical upload path
    (relative, or absolute on a trusted origin), then confirms in Python so a
    lookalike string cannot authorize a read. If any ticket references the
    file and the caller cannot see at least one of those tickets, the file is
    not served: anonymous callers get a 401, out-of-scope callers a 404 (same
    shape the support API uses to avoid confirming a file's existence).

    A school's current logo is public by design, so it skips the lookup.
    """
    if public_logo_url and public_logo_url.rsplit("/", 1)[-1] == filename:
        return

    from common.models import SupportTicket, SupportTicketMessage

    # Narrow in SQL (text match on the small attachments column) before the
    # exact Python check, so an ordinary public file load does not pull every
    # support message body for the school. Only two columns are selected.
    candidates = (
        db.query(SupportTicketMessage.ticket_id, SupportTicketMessage.attachments)
        .join(SupportTicket, SupportTicket.ticket_id == SupportTicketMessage.ticket_id)
        .filter(SupportTicket.school_id == school_id)
        .filter(func.cast(SupportTicketMessage.attachments, Text).like(f"%{filename}%"))
        .all()
    )
    referencing_ids = {
        ticket_id
        for ticket_id, attachments in candidates
        if any(
            extract_upload_filename(url, school_id, trusted_origins) == filename
            for url in (attachments or [])
        )
    }
    if not referencing_ids:
        return
    if current_user is None:
        raise UnauthorizedError("Authentication required to read this attachment")
    referencing = (
        db.query(SupportTicket)
        .filter(SupportTicket.ticket_id.in_(referencing_ids))
        .all()
    )
    if not any(can_view_support_ticket(current_user, t, db) for t in referencing):
        raise NotFoundError("File not found")


@router.get("/uploads/{filename}")
def serve_upload(filename: str, db: Session = Depends(get_db)):
    # Look up the school that owns this file so we can resolve the
    # school-scoped storage path. Falls back to the legacy flat directory
    # for files uploaded before this refactoring.
    school = (
        db.query(School)
        .filter(School.logo_url == f"/api/v1/schools/uploads/{filename}")
        .first()
    )
    try:
        path = resolve_upload_path(
            filename,
            school_id=school.school_id if school else None,
            school_name=school.name if school else None,
            category="images",
        )
    except FileNotFoundError:
        raise NotFoundError("File not found") from None
    return FileResponse(path, media_type=media_type_for_filename(filename))


@router.get("", response_model=list[SchoolRead])
def list_schools(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master")),
):
    # A Sub-Master's list is their own onboarding only; Master sees everything.
    owner_id = current_user.user_id if current_user.role == SUBMASTER_ROLE else None
    return repo.list_schools(db, created_by_user_id=owner_id)


@router.post("", response_model=SchoolRead, status_code=201)
def create_school(
    payload: SchoolCreate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master")),
):
    return repo.create_school(
        db,
        payload.model_dump(),
        actor_user_id=current_user.user_id,
        actor_role=current_user.role,
    )


@router.get("/{school_id}", response_model=SchoolRead)
def get_school(
    school_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master", "admin")),
):
    return _require_school(db, school_id, current_user)


@router.patch("/{school_id}", response_model=SchoolRead)
def update_school(
    school_id: int,
    payload: SchoolUpdate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master")),
):
    school = _require_school(db, school_id, current_user)
    changes = payload.model_dump(exclude_unset=True)
    updated = repo.update_school(
        db, school, changes,
        actor_user_id=current_user.user_id,
        actor_role=current_user.role,
    )
    return updated


@router.patch("/{school_id}/marking-system", response_model=SchoolRead)
def update_marking_system(
    school_id: int,
    payload: MarkingSystemUpdate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master", "admin")),
):
    """Switch the school's marking system (marks/numbers vs grades).

    Master may change any school; an admin only their own (guarded below,
    so teachers, parents, and other schools' admins get 403). Switching
    with existing marks requires confirm=true (409 carries the impact
    counts); published history always keeps its captured format.
    """
    school = _require_school(db, school_id, current_user)
    require_examinations_enabled(db, school_id)
    return repo.set_marking_system(db, school, payload.marking_system, payload.confirm)


@router.delete("/{school_id}", status_code=204)
def delete_school(
    school_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master")),
):
    school = _require_school(db, school_id, current_user)
    repo.delete_school(
        db,
        school,
        actor_user_id=current_user.user_id,
        actor_role=current_user.role,
    )


@router.get("/{school_id}/features", response_model=SchoolFeatures)
def get_features(
    school_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master", "admin")),
):
    """Effective feature configuration for one school.

    Master Admin may read any school; a School Admin only their own
    (guard below, so another school's admin gets 403 and reads cannot
    cross schools). This is the config the School Admin UI loads to
    drive sidebar visibility and route guards.
    """
    school = _require_school(db, school_id, current_user)
    return SchoolFeatures(
        school_id=school.school_id,
        route_enabled=school.route_enabled,
        website_enabled=school.website_enabled,
        library_enabled=school.library_enabled,
        fees_enabled=school.fees_enabled,
        salary_enabled=school.salary_enabled,
        examinations_enabled=school.examinations_enabled,
    )


@router.patch("/{school_id}/features", response_model=SchoolRead)
def update_features(
    school_id: int,
    payload: FeatureFlags,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master")),
):
    school = _require_school(db, school_id, current_user)
    feature_values = {
        key: value
        for key, value in payload.model_dump(exclude_unset=True).items()
        if value is not None
    }
    changes = dict(feature_values)
    # Mark features as explicitly configured (blocks one-time backfill)
    changes["features_configured"] = True
    updated = repo.update_school(
        db, school, changes,
        actor_user_id=current_user.user_id,
        actor_role=current_user.role,
        audit_action="school.features_updated",
        audit_details={"features": feature_values},
    )
    return updated


@router.patch("/{school_id}/status", response_model=SchoolRead)
def update_status(
    school_id: int,
    payload: SchoolStatusUpdate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master")),
):
    # Lock the row before reading previous status to prevent concurrent changes
    school = (
        db.query(School)
        .filter(School.school_id == school_id, School.is_active.is_(True))
        .with_for_update()
        .first()
    )
    if not school:
        raise NotFoundError(f"School {school_id} not found")
    if current_user.role == SUBMASTER_ROLE and school.created_by_user_id != current_user.user_id:
        raise NotFoundError(f"School {school_id} not found")
    updated = repo.update_school_status(
        db, school, payload.status,
        actor_user_id=current_user.user_id,
        actor_role=current_user.role,
    )
    return updated


@router.get("/{school_id}/stats", response_model=SchoolStats)
def get_stats(
    school_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master", "admin")),
):
    _require_school(db, school_id, current_user)
    return repo.compute_stats(db, school_id)


@router.get("/{school_id}/audit", response_model=list[SchoolAuditRead])
def get_audit(
    school_id: int,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master")),
):
    """Recent sensitive operations on one school, newest first (scoped).
    
    Allows reading audit history for soft-deleted schools (deactivation is
    label-only, never blocks login/API access).
    """
    # Use audit-specific lookup that includes soft-deleted schools
    school = repo.get_school_for_audit(db, school_id)
    if not school:
        raise NotFoundError(f"School {school_id} not found")
    # Master sees all; Sub-Master only their own creations
    if current_user.role == SUBMASTER_ROLE and school.created_by_user_id != current_user.user_id:
        raise NotFoundError(f"School {school_id} not found")
    return repo.list_audit(db, school_id, limit=limit, offset=offset)
