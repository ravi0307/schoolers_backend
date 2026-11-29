from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from sqlalchemy.orm import Session

from common.database import get_db
from common.authz import is_school_admin
from common.dependencies import require_role, require_school_scope, CurrentUser
from common.exceptions import ConflictError, ForbiddenError, NotFoundError
from common.parent_notifications import notify_parents_for_student, schedule_deliveries
from common import teacher_scope
from common.teacher_notifications import notify_teacher
import repository as repo
from schemas import (
    AttendanceMarkBulk, AttendanceRead, ClassAttendanceSummary,
    AttendanceCorrectionCreate, AttendanceCorrectionDecision, AttendanceSessionCreate,
    AttendanceSheetRow,
    StaffAttendanceMarkBulk, StaffAttendanceRead,
)

router = APIRouter(prefix="/attendance", tags=["attendance"])


@router.post("/mark", response_model=list[AttendanceRead])
def mark_attendance(
    payload: AttendanceMarkBulk,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
    background_tasks: BackgroundTasks = None,
):
    # The class must belong to the caller's school; a teacher must additionally
    # be assigned to the class. Never trust the class/student ids in the body.
    if is_school_admin(current_user.role):
        if current_user.school_id is not None and not repo.class_in_school(
            db, payload.class_id, current_user.school_id
        ):
            raise ForbiddenError("This class is not in your school")
    else:
        if not current_user.linked_person_id:
            raise ForbiddenError("This teacher account isn't linked to a teacher record")
        if not repo.teacher_teaches_class(db, current_user.linked_person_id, payload.class_id):
            raise ForbiddenError("You can only mark attendance for classes you teach")

    # Every student on the sheet must actually be enrolled in that class.
    for entry in payload.entries:
        if not repo.student_in_class(db, entry.student_id, payload.class_id):
            raise NotFoundError(f"Student {entry.student_id} is not in this class")

    marked_by = current_user.linked_person_id if current_user.role == "teacher" else None
    result = repo.mark_bulk(
        db, payload.class_id, payload.date,
        [e.model_dump() for e in payload.entries], marked_by,
    )

    # One notification per student per status. Re-marking a row with the same
    # status is a no-op; changing Present -> Absent is a real correction and
    # produces a distinct, idempotent record.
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
    if created:
        db.commit()
        schedule_deliveries(background_tasks, created)
    return result


@router.get("", response_model=list[AttendanceRead])
def get_attendance(
    student_id: int = Query(...),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    if not repo.student_exists(db, student_id):
        raise NotFoundError("Student not found")

    if current_user.role == "parent":
        if not current_user.linked_person_id or not repo.is_parent_of(
            db, current_user.linked_person_id, student_id
        ):
            raise ForbiddenError("You can only view attendance for your own children")
    elif current_user.role == "teacher":
        if not current_user.linked_person_id or not repo.teacher_teaches_student(
            db, current_user.linked_person_id, student_id
        ):
            raise ForbiddenError("You can only view attendance for students you teach")
    elif current_user.school_id is not None and not repo.student_in_school(
        db, student_id, current_user.school_id
    ):
        raise ForbiddenError("This student is not in your school")

    return repo.get_for_student(db, student_id, date_from, date_to)


@router.get("/class/{class_id}/summary", response_model=ClassAttendanceSummary)
def class_summary(
    class_id: int,
    on_date: date = Query(..., alias="date"),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    if is_school_admin(current_user.role):
        if current_user.school_id is not None and not repo.class_in_school(
            db, class_id, current_user.school_id
        ):
            raise ForbiddenError("This class is not in your school")
    else:
        if not current_user.linked_person_id:
            raise ForbiddenError("This teacher account isn't linked to a teacher record")
        if not repo.teacher_teaches_class(db, current_user.linked_person_id, class_id):
            raise ForbiddenError("You can only view summaries for classes you teach")

    return repo.class_summary(db, class_id, on_date)


# ---- Teacher Portal attendance workflow ------------------------------------
def _teacher_write_scope(db: Session, current_user: CurrentUser, class_id: int, subject_id: int | None, school_id: int) -> int | None:
    if is_school_admin(current_user.role):
        if not repo.class_in_school(db, class_id, school_id):
            raise NotFoundError("Class not found")
        return None
    actor = teacher_scope.require_teacher_actor(current_user)
    if not repo.class_in_school(db, class_id, school_id):
        raise NotFoundError("Class not found")
    if not teacher_scope.can_mark_attendance(db, actor, class_id, subject_id):
        raise ForbiddenError("You are not assigned to mark attendance for this class")
    return actor


@router.post("/sessions", status_code=201)
def save_attendance_session(
    payload: AttendanceSessionCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    """Create or update a draft sheet. Unmarked is a real, distinct state."""
    actor = _teacher_write_scope(db, current_user, payload.class_id, payload.subject_id, school_id)
    for entry in payload.entries:
        if not repo.student_in_class(db, entry.student_id, payload.class_id):
            raise NotFoundError(f"Student {entry.student_id} is not in this class")

    session = repo.get_or_create_session(
        db,
        school_id=school_id,
        class_id=payload.class_id,
        subject_id=payload.subject_id,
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
    if not is_school_admin(current_user.role):
        actor = teacher_scope.require_teacher_actor(current_user)
        if session.responsible_staff_id != actor:
            raise ForbiddenError("You can only submit your own attendance sheet")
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
    if is_school_admin(current_user.role):
        if not repo.class_in_school(db, class_id, school_id):
            raise NotFoundError("Class not found")
    else:
        actor = teacher_scope.require_teacher_actor(current_user)
        if not repo.class_in_school(db, class_id, school_id):
            raise NotFoundError("Class not found")
        if not teacher_scope.can_monitor_class(db, actor, class_id):
            raise ForbiddenError("You can only monitor classes assigned to you")
    return repo.class_date_sheet(db, class_id, on_date)


@router.post("/corrections", status_code=201)
def create_attendance_correction(
    payload: AttendanceCorrectionCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    actor = teacher_scope.require_teacher_actor(current_user)
    attendance = db.query(repo.Attendance).filter(
        repo.Attendance.attendance_id == payload.attendance_id,
    ).first()
    if attendance is None or not repo.class_in_school(db, attendance.class_id, school_id):
        raise NotFoundError("Attendance record not found")
    if not teacher_scope.can_monitor_class(db, actor, attendance.class_id):
        raise ForbiddenError("You cannot request corrections for this class")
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
    db.commit()
    return {"request_id": row.request_id, "status": row.status}


@router.get("/corrections")
def list_attendance_corrections(
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    requested_by = None if is_school_admin(current_user.role) else current_user.user_id
    rows = repo.list_attendance_correction_requests(db, school_id, status, requested_by)
    return [
        {
            "request_id": row.request_id,
            "attendance_id": row.attendance_id,
            "student_id": row.student_id,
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
