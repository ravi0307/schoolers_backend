from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from sqlalchemy.orm import Session

from common.database import get_db
from common.authz import is_school_admin
from common.dependencies import require_role, require_school_scope, CurrentUser
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError
from common.models import SchoolNotification
from common.parent_notifications import notify_parents_for_student, schedule_deliveries
from common import teacher_scope
from common.teacher_notifications import notify_teacher
import repository as repo
from schemas import (
    AttendanceHistoryRead, AttendanceMarkBulk, AttendanceRangeRead, AttendanceRead,
    ClassAttendanceSummary,
    AttendanceCorrectionCreate, AttendanceCorrectionDecision, AttendanceSessionCreate,
    AttendanceSheetRow,
    StaffAttendanceMarkBulk, StaffAttendanceRead,
)

router = APIRouter(prefix="/attendance", tags=["attendance"])


@router.post("/mark", response_model=list[AttendanceRead])
def mark_attendance(
    payload: AttendanceMarkBulk,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
    background_tasks: BackgroundTasks = None,
):
    # Identity comes from the JWT; class/student ids in the body are only
    # targets. A subject assignment never grants an attendance write.
    if not repo.class_in_school(db, payload.class_id, school_id):
        raise ForbiddenError("This class is not in your school")

    actor = None
    if not is_school_admin(current_user.role):
        actor = teacher_scope.require_teacher_actor(current_user)
        academic_year_id = repo.academic_year_for_date(db, school_id, payload.date)
        if not teacher_scope.can_mark_attendance(
            db, actor, payload.class_id, school_id=school_id,
            on_date=payload.date, academic_year_id=academic_year_id,
        ):
            raise ForbiddenError("Only the class teacher can mark this attendance")

    # Enrollment, duplicate rows, protected states and dates are validated
    # inside the repository too, so a direct repository caller cannot bypass
    # the HTTP boundary.
    result = repo.mark_bulk(
        db, payload.class_id, payload.date,
        [e.model_dump() for e in payload.entries],
        actor if actor is not None else current_user.linked_person_id,
    )

    # One notification per student per status. Re-marking a row with the same
    # status is a no-op; changing Present -> Absent is a real correction and
    # produces a distinct, idempotent record. The bulk write is staged (not
    # committed) so notifications and marks become durable together.
    created = []
    for entry in payload.entries:
        created.extend(
            notify_parents_for_student(
                db,
                entry.student_id,
                category="attendance",
                title=f"Attendance marked {entry.status.lower()}",
                message=(
                    f"Attendance for {payload.date.isoformat()} was recorded as "
                    f"{entry.status}."
                ),
                source_module="attendance",
                source_type="attendance",
                source_event_key=(
                    f"attendance:{entry.student_id}:{payload.date.isoformat()}:{entry.status}"
                ),
                priority="normal",
                deep_link="/parent/attendance",
            )
        )
    db.commit()
    if created:
        schedule_deliveries(background_tasks, created)
    return result


@router.get("", response_model=list[AttendanceRead])
def get_attendance(
    student_id: int = Query(...),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    if not repo.student_exists(db, student_id):
        raise NotFoundError("Student not found")
    if not repo.student_in_school(db, student_id, school_id):
        raise ForbiddenError("This student is not in your school")

    if current_user.role == "parent":
        if not current_user.linked_person_id or not repo.is_parent_of(
            db, current_user.linked_person_id, student_id
        ):
            raise ForbiddenError("You can only view attendance for your own children")
    elif current_user.role == "teacher":
        actor = teacher_scope.require_teacher_actor(current_user)
        if not repo.teacher_teaches_student(db, actor, student_id):
            raise ForbiddenError("You can only view attendance for students you teach")

    return repo.get_for_student(db, student_id, date_from, date_to)


@router.get("/class/{class_id}/summary", response_model=ClassAttendanceSummary)
def class_summary(
    class_id: int,
    on_date: date = Query(..., alias="date"),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    if not is_school_admin(current_user.role):
        teacher_scope.require_teacher_actor(current_user)
    if not repo.class_in_school(db, class_id, school_id):
        raise ForbiddenError("This class is not in your school")
    _teacher_report_scope(db, current_user, class_id, school_id, on_date)

    return repo.class_summary(db, class_id, on_date)


# ---- Teacher Portal attendance workflow ------------------------------------
def _require_class(db: Session, class_id: int, school_id: int) -> None:
    if not repo.class_in_school(db, class_id, school_id):
        raise NotFoundError("Class not found")


def _teacher_write_scope(
    db: Session,
    current_user: CurrentUser,
    class_id: int,
    subject_id: int | None,
    school_id: int,
    on_date: date,
) -> int | None:
    """Resolve the authenticated writer. Subject-scoped sheets are not legal."""
    if subject_id is not None:
        raise ForbiddenError("Attendance sheets are class-scoped only")
    _require_class(db, class_id, school_id)
    if is_school_admin(current_user.role):
        return None
    actor = teacher_scope.require_teacher_actor(current_user)
    academic_year_id = repo.academic_year_for_date(db, school_id, on_date)
    if not teacher_scope.can_mark_attendance(
        db, actor, class_id, school_id=school_id,
        on_date=on_date, academic_year_id=academic_year_id,
    ):
        raise ForbiddenError("Only the class teacher can mark this attendance")
    return actor


def _teacher_read_scope(
    db: Session,
    current_user: CurrentUser,
    class_id: int,
    school_id: int,
    on_date: date | None = None,
) -> None:
    """Read-only class scope: Class Teacher or an assigned Subject Teacher."""
    _require_class(db, class_id, school_id)
    if not is_school_admin(current_user.role):
        actor = teacher_scope.require_teacher_actor(current_user)
        academic_year_id = repo.academic_year_for_date(db, school_id, on_date or date.today())
        if not teacher_scope.can_monitor_class(
            db, actor, class_id, school_id=school_id,
            academic_year_id=academic_year_id, on_date=on_date,
        ):
            raise ForbiddenError("You can only view attendance for classes assigned to you")


def _teacher_report_scope(
    db: Session, current_user: CurrentUser, class_id: int, school_id: int, on_date: date
) -> None:
    """Attendance reports are readable by anyone who can monitor the class.

    Subject Teachers need the same read-only roll-up the class teacher sees for
    classes they teach. Write and correction authority stays in
    ``_teacher_write_scope`` and is Class Teacher-only.
    """
    _require_class(db, class_id, school_id)
    if is_school_admin(current_user.role):
        return
    actor = teacher_scope.require_teacher_actor(current_user)
    academic_year_id = repo.academic_year_for_date(db, school_id, on_date)
    if not teacher_scope.can_monitor_class(
        db, actor, class_id, school_id=school_id,
        on_date=on_date, academic_year_id=academic_year_id,
    ):
        raise ForbiddenError("You can only view attendance for classes assigned to you")


def _validate_range(date_from: date, date_to: date) -> None:
    if date_to < date_from:
        raise AppError("date_to must not be before date_from")
    if date_to > date.today():
        raise AppError("Attendance date cannot be in the future")
    if (date_to - date_from).days > 366:
        raise AppError("Date range is too long")


@router.post("/sessions", status_code=201)
def save_attendance_session(
    payload: AttendanceSessionCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    """Create or update a class-owned draft sheet. Unmarked is a real state."""
    repo.validate_attendance_date(payload.date)
    actor = _teacher_write_scope(
        db, current_user, payload.class_id, payload.subject_id,
        school_id, payload.date,
    )
    session = repo.get_or_create_session(
        db,
        school_id=school_id,
        class_id=payload.class_id,
        subject_id=None,
        attendance_date=payload.date,
        staff_id=actor or current_user.linked_person_id,
    )
    rows = repo.save_session_draft(
        db, session, [e.model_dump() for e in payload.entries],
        actor or session.responsible_staff_id, current_user.user_id,
    )
    return {"session_id": session.session_id, "workflow_status": session.workflow_status, "rows": rows}


@router.post("/sessions/{session_id}/submit")
def submit_attendance_session(
    session_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    session = db.query(repo.AttendanceSession).filter(
        repo.AttendanceSession.session_id == session_id,
        repo.AttendanceSession.school_id == school_id,
    ).first()
    if session is None:
        raise NotFoundError("Attendance session not found")
    _require_class(db, session.class_id, school_id)
    if not is_school_admin(current_user.role):
        actor = teacher_scope.require_teacher_actor(current_user)
        academic_year_id = repo.academic_year_for_date(db, school_id, session.attendance_date)
        if not teacher_scope.can_mark_attendance(
            db, actor, session.class_id, school_id=school_id,
            on_date=session.attendance_date, academic_year_id=academic_year_id,
        ):
            raise ForbiddenError("Only the class teacher can submit this attendance sheet")
    result = repo.submit_session(db, session, current_user.user_id)
    notify_teacher(
        db,
        school_id=school_id,
        recipient_user_id=current_user.user_id,
        category="attendance",
        title="Attendance submitted",
        message=f"Attendance for {session.attendance_date.isoformat()} was submitted.",
        source_module="attendance",
        source_type="attendance_session",
        source_event_key=f"attendance:session:{session_id}:submitted",
        deep_link="/teacher/academics/attendance",
    )
    db.commit()
    return result


@router.get("/classes/{class_id}/sheet", response_model=list[AttendanceSheetRow])
def class_attendance_sheet(
    class_id: int,
    on_date: date = Query(..., alias="date"),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    _teacher_read_scope(db, current_user, class_id, school_id, on_date)
    return repo.class_date_sheet(db, class_id, on_date)


@router.get("/classes/{class_id}/range", response_model=AttendanceRangeRead)
def class_attendance_range(
    class_id: int,
    date_from: date = Query(...),
    date_to: date = Query(...),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    _validate_range(date_from, date_to)
    _teacher_report_scope(db, current_user, class_id, school_id, date_to)
    return repo.class_attendance_range(db, class_id, date_from, date_to)


@router.get("/history", response_model=list[AttendanceHistoryRead])
def attendance_history(
    student_id: int = Query(...),
    class_id: int | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    if date_from is not None and date_to is not None:
        _validate_range(date_from, date_to)
    if not repo.student_exists(db, student_id) or not repo.student_in_school(
        db, student_id, school_id
    ):
        raise NotFoundError("Student not found")
    class_ids = None
    if not is_school_admin(current_user.role):
        actor = teacher_scope.require_teacher_actor(current_user)
        if not repo.teacher_teaches_student(db, actor, student_id):
            raise ForbiddenError("You can only view history for students you teach")
        class_ids = repo.teacher_read_class_ids(db, actor, school_id)
    if class_id is not None:
        _teacher_read_scope(
            db, current_user, class_id, school_id, date_to or date_from
        )
    return repo.attendance_history(
        db, school_id, student_id=student_id, class_id=class_id,
        class_ids=class_ids, date_from=date_from, date_to=date_to,
    )


@router.post("/corrections", status_code=201)
def create_attendance_correction(
    payload: AttendanceCorrectionCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    # Only the class teacher owns the attendance workflow. A Subject Teacher
    # with a roster assignment cannot request a correction on a direct call.
    actor = teacher_scope.require_teacher_actor(current_user)
    attendance = db.query(repo.Attendance).filter(
        repo.Attendance.attendance_id == payload.attendance_id,
    ).first()
    if (
        attendance is None
        or not repo.class_in_school(db, attendance.class_id, school_id)
        or not repo.student_in_school(db, attendance.student_id, school_id)
    ):
        raise NotFoundError("Attendance record not found")
    academic_year_id = repo.academic_year_for_date(db, school_id, attendance.date)
    if not teacher_scope.can_mark_attendance(
        db, actor, attendance.class_id, school_id=school_id,
        on_date=attendance.date, academic_year_id=academic_year_id,
    ):
        raise ForbiddenError("Only the class teacher can request an attendance correction")
    row = repo.create_attendance_correction_request(
        db,
        school_id=school_id,
        attendance=attendance,
        requested_status=payload.requested_status,
        reason=payload.reason,
        user_id=current_user.user_id,
        staff_id=actor,
    )
    notify_teacher(
        db,
        school_id=school_id,
        recipient_user_id=current_user.user_id,
        category="attendance",
        title="Correction request submitted",
        message=f"Your attendance correction request #{row.request_id} is awaiting approval.",
        source_module="attendance",
        source_type="attendance_correction",
        source_event_key=f"attendance:correction:{row.request_id}:requested",
        deep_link="/teacher/academics/attendance",
    )
    # The school-wide inbox is the admin's queue. It shares the request's
    # transaction so a failed notification never hides a staged correction.
    db.add(SchoolNotification(
        school_id=school_id,
        type="Attendance",
        message=(
            f"Attendance correction request #{row.request_id} for student "
            f"{attendance.student_id} is awaiting approval."
        ),
    ))
    db.commit()
    return {"request_id": row.request_id, "status": row.status}


@router.get("/corrections")
def list_attendance_corrections(
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    requested_by = None
    if not is_school_admin(current_user.role):
        # Teachers see only requests raised by their own user account; a
        # Subject Teacher can never create one in the first place.
        teacher_scope.require_teacher_actor(current_user)
        requested_by = current_user.user_id
    rows = repo.list_attendance_correction_requests(db, school_id, status, requested_by)
    dates = repo.attendance_dates_by_id(db, [row.attendance_id for row in rows])
    return [
        {
            "request_id": row.request_id,
            "attendance_id": row.attendance_id,
            "student_id": row.student_id,
            # The mark's date, not the request timestamp. Admins must see which
            # day a pending decision will change before they approve or reject.
            "date": dates[row.attendance_id].isoformat() if row.attendance_id in dates else None,
            "requested_status": row.requested_status,
            "reason": row.reason,
            "status": row.status,
            "requested_by": row.requested_by,
            "decided_by": row.decided_by,
            "decision_note": row.decision_note,
            "created_at": row.created_at,
        }
        for row in rows
    ]


@router.post("/corrections/{request_id}/decide")
def decide_attendance_correction(
    request_id: int,
    payload: AttendanceCorrectionDecision,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    row = repo.decide_attendance_correction_request(
        db, school_id, request_id, payload.approve, current_user.user_id, payload.decision_note
    )
    if row.requested_by is not None:
        notify_teacher(
            db,
            school_id=school_id,
            recipient_user_id=row.requested_by,
            category="attendance",
            title=f"Correction request {row.status}",
            message=f"Your attendance correction request #{row.request_id} was {row.status}.",
            source_module="attendance",
            source_type="attendance_correction",
            source_event_key=f"attendance:correction:{row.request_id}:{row.status}",
            deep_link="/teacher/academics/attendance",
        )
    # The repository deliberately stages its decision so this commit keeps the
    # mark change, request status and requester notification atomic.
    db.commit()
    return {"request_id": row.request_id, "status": row.status}


# ---- Staff attendance -------------------------------------------------------
# An admin accounts for staff attendance. Teachers may read it for themselves
# but never mark it, mirroring how student attendance is admin/teacher-only.
@router.post("/staff/mark", response_model=list[StaffAttendanceRead])
def mark_staff_attendance(
    payload: StaffAttendanceMarkBulk,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    school_id = current_user.school_id
    if school_id is None:
        raise ForbiddenError("Only a school admin can mark staff attendance")

    # Never trust staff ids in the body: every entry must belong to this school.
    for entry in payload.entries:
        if not repo.staff_in_school(db, entry.staff_id, school_id):
            raise NotFoundError(f"Staff member {entry.staff_id} is not in your school")

    return repo.mark_staff_bulk(
        db, school_id, payload.date,
        [e.model_dump() for e in payload.entries], current_user.user_id,
    )


@router.get("/staff", response_model=list[StaffAttendanceRead])
def get_staff_attendance(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    staff_id: int | None = Query(default=None),
    latest_only: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin", "teacher", "staff", "pilot")),
):
    school_id = current_user.school_id
    if school_id is None:
        raise ForbiddenError("No school is associated with this account")

    # A non-school-admin may only ever read their own row.
    if not is_school_admin(current_user.role):
        if not current_user.linked_person_id:
            raise ForbiddenError("This account isn't linked to a staff record")
        if staff_id is not None and staff_id != current_user.linked_person_id:
            raise ForbiddenError("You can only view your own attendance")
        staff_id = current_user.linked_person_id

    if latest_only:
        rows = repo.latest_staff_attendance(db, school_id)
        return [r for r in rows if staff_id is None or r["staff_id"] == staff_id]

    wanted = [staff_id] if staff_id is not None else None
    return repo.staff_attendance_rows(db, school_id, date_from, date_to, wanted)
