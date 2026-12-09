from fastapi import APIRouter, BackgroundTasks, Depends, File, Query, Request, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from common.config import settings
from common.database import get_db
from common.dependencies import (
    require_role,
    require_school_scope,
    get_optional_current_user,
    CurrentUser,
)
from common.exceptions import AppError, ForbiddenError, NotFoundError
from common.models import School, Student
from common.parent_notifications import notify_parents_for_student, schedule_deliveries
from common.support_access import guard_support_referenced_file
from common.storage import (
    CATEGORY_DOCUMENTS,
    is_flat_upload_path,
    media_type_for_filename,
    resolve_upload_path,
    save_document,
    trusted_api_origins,
)
import repository as repo
from schemas import LeaveRequestCreate, LeaveRequestRead, LeaveRequestReview


router = APIRouter(prefix="/leave", tags=["leave"])


def _notify_leave(
    db: Session,
    background_tasks: BackgroundTasks,
    school_id: int,
    leave,
    *,
    title: str,
    source_type: str,
    priority: str = "normal",
):
    """Notify the verified child's parents and return the created notifications.

    Legacy rows without a student_id are deliberately silent: resolving those
    by display name would notify unrelated families with a namesake child.
    This helper does not commit; the route commits the leave and notifications
    together and schedules delivery only after that commit succeeds.
    """
    if leave.requester_type != "Student" or not leave.student_id:
        return []
    student = (
        db.query(Student)
        .filter(
            Student.student_id == leave.student_id,
            Student.school_id == school_id,
            Student.is_active.is_(True),
        )
        .first()
    )
    if not student:
        return []
    # The caller owns the transaction: the business write and these
    # notification rows commit together, then deliveries are scheduled.
    return notify_parents_for_student(
        db,
        student.student_id,
        category="leave",
        title=title,
        message=(
            f"Leave for {leave.requester_name} from {leave.from_date.isoformat()} "
            f"to {leave.to_date.isoformat()}: {title.lower()}."
        ),
        source_module="leave",
        source_type=source_type,
        source_event_key=f"leave:{leave.leave_id}:{source_type}",
        priority=priority,
        deep_link="/parent/leave",
    )


@router.post("", response_model=LeaveRequestRead, status_code=201)
def create_leave_request(
    payload: LeaveRequestCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "staff", "pilot", "admin")),
    background_tasks: BackgroundTasks = None,
):
    data = payload.model_dump()
    # Parents file for a named child, so their requester_name is meaningful.
    # Everyone else files for themselves: resolve the display name from the
    # linked staff row rather than trusting the client's free-text value, so
    # GET /leave/mine can reliably find the caller's own requests.
    if current_user.role != "parent" and data.get("requester_type") != "Student":
        own_name = repo.staff_name(db, school_id, current_user.linked_person_id)
        if own_name:
            data["requester_name"] = own_name
        # Bind the leave request to the caller's staff_id so ownership
        # survives name changes and cannot be redirected to another person.
        if current_user.linked_person_id is not None:
            data["staff_id"] = current_user.linked_person_id

    if data.get("requester_type") == "Student":
        # An unlinked parent must never reach the resolver with parent_id=None:
        # that would accept any student_id in the school (an IDOR).
        if current_user.role == "parent" and current_user.linked_person_id is None:
            raise ForbiddenError("Parent account is not linked to a student record")
        # Store the verified child id at creation time. Notifications and the
        # parent's own history must never depend on a non-unique name.
        student_id = repo.resolve_student_id(
            db,
            school_id,
            requester_name=data["requester_name"],
            student_id=data.get("student_id"),
            parent_id=(
                current_user.linked_person_id if current_user.role == "parent" else None
            ),
        )
        if student_id is None:
            raise NotFoundError("Child not found for this leave request")
        data["student_id"] = student_id
    else:
        data.pop("student_id", None)

    leave = repo.create(db, school_id, data, commit=False)
    created = _notify_leave(
        db, background_tasks, school_id, leave,
        title="Leave request submitted", source_type="submitted",
    )
    db.commit()
    schedule_deliveries(background_tasks, created)
    return leave


@router.get("", response_model=list[LeaveRequestRead])
def list_leave_requests(
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.list_for_school(db, school_id, status)


@router.get("/mine", response_model=list[LeaveRequestRead])
def list_my_leave_requests(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "staff", "pilot")),
):
    """Leave history the caller is allowed to see.

    Parents see requests filed for their own children; teachers, staff and
    pilots see the requests filed under their stable staff_id. Never cross-
    school and never another requester's rows.
    """
    if current_user.role == "parent":
        names = repo.child_names_of_parent(db, school_id, current_user.linked_person_id)
        student_ids = repo.child_student_ids_of_parent(
            db, school_id, current_user.linked_person_id
        )
        requester_types = ["Student"]
        staff_id = None
    else:
        # Use the stable staff_id instead of the editable name.
        # Legacy rows without staff_id are NOT accessible — they require
        # verified ownership evidence (backfilled) before reconciliation.
        # A removed pilot keeps a valid token until it expires, so only an
        # active staff row in this school may read history. staff_name()
        # enforces both; when it returns None we pass no staff_id and the
        # repository returns no rows.
        staff_id = (
            current_user.linked_person_id
            if repo.staff_name(db, school_id, current_user.linked_person_id)
            else None
        )
        names = []
        student_ids = None
        requester_types = [current_user.role.capitalize()]
    return repo.list_for_requester_names(
        db, school_id, names, requester_types, student_ids=student_ids, staff_id=staff_id
    )


@router.post("/attachments", status_code=201)
async def upload_leave_attachment(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "staff", "pilot", "admin")),
):
    """Store an optional supporting document for a leave request.

    Requesters upload here before creating the request, then send the returned
    URL as ``attachment_url``. The file is private-write but publicly readable
    by URL, the same pattern as school documents, so the drawer can link to it
    without an Authorization header.
    """
    school = db.query(School).filter(School.school_id == school_id).first()
    data = await file.read(settings.UPLOAD_MAX_BYTES + 1)
    try:
        filename = save_document(
            data,
            file.content_type or "",
            school_id=school_id,
            school_name=school.name if school else "",
        )
    except ValueError as exc:
        raise AppError(str(exc)) from exc
    return {
        "url": f"/api/v1/leave/attachments/{school_id}/{filename}",
        "filename": filename,
    }


@router.get("/attachments/{school_id}/{filename}")
def serve_leave_attachment(
    school_id: int,
    filename: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: CurrentUser | None = Depends(get_optional_current_user),
):
    school = db.query(School).filter(School.school_id == school_id).first()
    try:
        path = resolve_upload_path(
            filename,
            school_id=school_id,
            school_name=school.name if school else None,
            category=CATEGORY_DOCUMENTS,
        )
    except FileNotFoundError:
        raise NotFoundError("File not found") from None
    # The route stays public for ordinary leave documents, but it resolves from
    # the same upload storage the schools service writes to — including the
    # legacy flat directories shared by every school. A file a support ticket
    # references therefore needs the ticket-level visibility check before it
    # may be served here. Scoped files only need their own school's tickets
    # checked; the flat fallback is schoolless, so the check must span them all.
    guard_support_referenced_file(
        db,
        current_user,
        filename,
        None if is_flat_upload_path(path) else school_id,
        trusted_origins=trusted_api_origins(str(request.base_url)),
    )
    return FileResponse(path, media_type=media_type_for_filename(filename))


@router.patch("/{leave_id}/approve", response_model=LeaveRequestRead)
def approve(
    leave_id: int,
    payload: LeaveRequestReview | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
    background_tasks: BackgroundTasks = None,
):
    leave = repo.get(db, school_id, leave_id)
    if not leave:
        raise NotFoundError("Leave request not found")
    leave = repo.set_status(
        db, leave, "Approved", remark=payload.remark if payload else None, commit=False
    )
    created = _notify_leave(
        db, background_tasks, school_id, leave,
        title="Leave request approved", source_type="approved", priority="important",
    )
    db.commit()
    schedule_deliveries(background_tasks, created)
    return leave


@router.patch("/{leave_id}/reject", response_model=LeaveRequestRead)
def reject(
    leave_id: int,
    payload: LeaveRequestReview | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
    background_tasks: BackgroundTasks = None,
):
    leave = repo.get(db, school_id, leave_id)
    if not leave:
        raise NotFoundError("Leave request not found")
    leave = repo.set_status(
        db, leave, "Rejected", remark=payload.remark if payload else None, commit=False
    )
    created = _notify_leave(
        db, background_tasks, school_id, leave,
        title="Leave request rejected", source_type="rejected", priority="important",
    )
    db.commit()
    schedule_deliveries(background_tasks, created)
    return leave
