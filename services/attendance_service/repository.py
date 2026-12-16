from collections import defaultdict
from datetime import date, time

from sqlalchemy.orm import Session
from sqlalchemy import and_, func, inspect, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert

from common import teacher_scope
from common.models import (
    AcademicYear, Attendance, AttendanceSession, AttendanceHistory,
    AttendanceCorrectionRequest, ParentStudent, SchoolClass, Staff,
    StaffAttendance, Student, TeacherClassSubject,
)
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError

MARKABLE_STATUSES = ("Present", "Absent")
FINAL_STATUSES = ("Present", "Absent", "Unmarked")
# Sentinel for "years are configured, but none covers this date". It keeps
# yearless/legacy responsibility eligible without matching a real year row.
UNRESOLVED_ACADEMIC_YEAR_ID = 0


def validate_entries(entries: list[dict], *, allow_unmarked: bool) -> None:
    """Reject malformed, duplicate or unsupported bulk rows before any write."""
    if not entries:
        raise AppError("At least one student is required")
    student_ids = [entry.get("student_id") for entry in entries]
    if any(not isinstance(student_id, int) or student_id <= 0 for student_id in student_ids):
        raise AppError("Invalid student id in attendance sheet")
    if len(set(student_ids)) != len(student_ids):
        raise ConflictError("A student appears more than once in this sheet")
    allowed = FINAL_STATUSES if allow_unmarked else MARKABLE_STATUSES
    for entry in entries:
        if entry.get("status") not in allowed:
            raise AppError(f"Unsupported attendance status: {entry.get('status')}")


def validate_attendance_date(the_date: date) -> None:
    """Attendance is a record of what happened, never a future promise."""
    if the_date > date.today():
        raise AppError("Attendance date cannot be in the future")


def academic_year_for_date(db: Session, school_id: int, on_date: date) -> int | None:
    """Resolve the school year covering an attendance date.

    Assignments without a year remain eligible under the existing rules. A
    database created before academic years existed simply has no year to bind.
    When years exist but none covers the date, the sentinel keeps year-specific
    assignments from matching while yearless/legacy responsibility still works.
    """
    if not inspect(db.connection()).has_table(AcademicYear.__tablename__):
        return None
    row = (
        db.query(AcademicYear.year_id)
        .filter(
            AcademicYear.school_id == school_id,
            AcademicYear.start_date <= on_date,
            AcademicYear.end_date >= on_date,
        )
        .order_by(AcademicYear.start_date.desc(), AcademicYear.year_id.desc())
        .first()
    )
    if row is not None:
        return row[0]
    configured = db.query(AcademicYear.year_id).filter(
        AcademicYear.school_id == school_id
    ).first()
    return UNRESOLVED_ACADEMIC_YEAR_ID if configured is not None else None


def mark_bulk(db: Session, class_id: int, the_date: date, entries: list[dict], marked_by: int | None) -> list[Attendance]:
    """Upsert attendance for a class/date.

    Legacy rows stay editable. A row already submitted or locked through the
    Teacher Portal workflow is immutable here: use the correction request flow
    instead. Enrollment, duplicate ids and cross-class rows are checked inside
    the repository as well as at the HTTP boundary.
    """
    validate_attendance_date(the_date)
    validate_entries(entries, allow_unmarked=False)
    student_ids = [entry["student_id"] for entry in entries]
    for student_id in student_ids:
        if not student_in_active_class(db, student_id, class_id):
            raise NotFoundError(f"Student {student_id} is not in this class")

    existing = {
        row.student_id: row
        for row in db.query(Attendance).filter(
            Attendance.student_id.in_(student_ids),
            Attendance.date == the_date,
        ).with_for_update().all()
    }
    for student_id, row in existing.items():
        if row.class_id != class_id:
            raise ForbiddenError("This attendance row belongs to another class")
        if row.workflow_status in ("submitted", "locked"):
            raise ForbiddenError("Submitted attendance is locked; use a correction request")

    try:
        for entry in entries:
            stmt = pg_insert(Attendance).values(
                student_id=entry["student_id"], class_id=class_id, date=the_date,
                status=entry["status"], marked_by=marked_by,
            ).on_conflict_do_update(
                index_elements=["student_id", "date"],
                set_={"status": entry["status"], "class_id": class_id, "marked_by": marked_by},
                where=and_(
                    Attendance.class_id == class_id,
                    Attendance.workflow_status.notin_(["submitted", "locked"]),
                ),
            )
            result = db.execute(stmt)
            if result.rowcount == 0:
                raise ConflictError("Attendance changed during save; retry")
        # Stage the bulk write so the route can commit it together with the
        # parent notifications it creates. No row becomes durable without its
        # notification records.
        db.flush()
        result = db.query(Attendance).populate_existing().filter(
            Attendance.class_id == class_id, Attendance.date == the_date
        ).all()
    except Exception:
        db.rollback()
        raise
    return result


def get_for_student(db: Session, student_id: int, date_from: date | None, date_to: date | None) -> list[Attendance]:
    q = db.query(Attendance).populate_existing().filter(Attendance.student_id == student_id)
    if date_from:
        q = q.filter(Attendance.date >= date_from)
    if date_to:
        q = q.filter(Attendance.date <= date_to)
    return q.order_by(Attendance.date.desc()).all()


def is_parent_of(db: Session, parent_id: int, student_id: int) -> bool:
    """True when the parent record owns this student (parent_student link)."""
    exists = db.query(ParentStudent).filter(
        ParentStudent.parent_id == parent_id,
        ParentStudent.student_id == student_id,
    ).first()
    return exists is not None


def student_exists(db: Session, student_id: int) -> bool:
    return db.query(Student.student_id).filter(Student.student_id == student_id).first() is not None


def student_in_school(db: Session, student_id: int, school_id: int) -> bool:
    return db.query(Student.student_id).filter(
        Student.student_id == student_id, Student.school_id == school_id
    ).first() is not None


def class_in_school(db: Session, class_id: int, school_id: int) -> bool:
    return db.query(SchoolClass.class_id).filter(
        SchoolClass.class_id == class_id, SchoolClass.school_id == school_id
    ).first() is not None


def student_in_class(db: Session, student_id: int, class_id: int) -> bool:
    return db.query(Student.student_id).filter(
        Student.student_id == student_id, Student.class_id == class_id
    ).first() is not None


def student_in_active_class(db: Session, student_id: int, class_id: int) -> bool:
    """Only the current, active roster may be marked."""
    return db.query(Student.student_id).filter(
        Student.student_id == student_id,
        Student.class_id == class_id,
        Student.is_active.is_(True),
    ).first() is not None


def _staff_school_id(db: Session, staff_id: int) -> int | None:
    if inspect(db.connection()).has_table(Staff.__tablename__):
        row = db.query(Staff.school_id).filter(Staff.staff_id == staff_id).first()
        return row[0] if row else None
    return None


def teacher_teaches_class(db: Session, teacher_id: int, class_id: int) -> bool:
    """Current subject assignment or class-teacher responsibility only.

    Both grants are active/effective-dated through ``common.teacher_scope``.
    A legacy class pointer is used only when no explicit responsibility record
    exists for this teacher/class, so deactivating an assignment really removes
    access instead of silently restoring the old pointer.
    """
    school_class = None
    if inspect(db.connection()).has_table(SchoolClass.__tablename__):
        school_class = db.query(SchoolClass).filter(
            SchoolClass.class_id == class_id
        ).first()
        if school_class is None:
            return False
        staff_school = _staff_school_id(db, teacher_id)
        if staff_school is not None and staff_school != school_class.school_id:
            return False

    if teacher_scope.teaching_assignments(db, teacher_id, class_id=class_id):
        return True
    if school_class is not None and teacher_scope.has_class_teacher_responsibility(
        db, teacher_id, class_id, school_class.school_id
    ):
        return True
    return False


def teacher_read_class_ids(db: Session, staff_id: int | None, school_id: int) -> list[int]:
    """Classes whose attendance records this teacher is allowed to read."""
    if not staff_id:
        return []
    return [
        row.class_id
        for row in db.query(SchoolClass.class_id).filter(
            SchoolClass.school_id == school_id
        ).all()
        if teacher_scope.can_monitor_class(db, staff_id, row.class_id)
    ]


def teacher_teaches_student(db: Session, teacher_id: int, student_id: int) -> bool:
    """A teacher may read attendance for a student in a class they currently
    teach or coordinate, in the school that owns both records."""
    student = db.query(Student).filter(Student.student_id == student_id).first()
    if not student:
        return False
    if inspect(db.connection()).has_table(SchoolClass.__tablename__):
        school_class = db.query(SchoolClass).filter(
            SchoolClass.class_id == student.class_id
        ).first()
        if school_class is None or school_class.school_id != student.school_id:
            return False
    return teacher_teaches_class(db, teacher_id, student.class_id)


def class_summary(db: Session, class_id: int, the_date: date) -> dict:
    rows = db.query(Attendance.status, func.count()).filter(
        Attendance.class_id == class_id, Attendance.date == the_date
    ).group_by(Attendance.status).all()
    counts = {status: count for status, count in rows}
    present = counts.get("Present", 0)
    absent = counts.get("Absent", 0)
    return {"class_id": class_id, "date": the_date, "present": present, "absent": absent, "total": present + absent}


# ---- Teacher Portal attendance workflow -------------------------------------
def _scope_key(subject_id: int | None) -> str:
    return "class" if subject_id is None else f"subject:{subject_id}"


def get_or_create_session(
    db: Session,
    *,
    school_id: int,
    class_id: int,
    subject_id: int | None,
    attendance_date: date,
    staff_id: int,
) -> AttendanceSession:
    scope_key = _scope_key(subject_id)
    session = db.query(AttendanceSession).filter(
        AttendanceSession.school_id == school_id,
        AttendanceSession.class_id == class_id,
        AttendanceSession.attendance_date == attendance_date,
        AttendanceSession.scope_key == scope_key,
    ).first()
    if session is not None:
        if session.responsible_staff_id not in (None, staff_id):
            raise ForbiddenError("This attendance sheet belongs to another teacher")
        if session.workflow_status != "draft":
            raise ConflictError("This attendance sheet is already submitted")
        return session
    session = AttendanceSession(
        school_id=school_id,
        class_id=class_id,
        subject_id=subject_id,
        attendance_date=attendance_date,
        scope_key=scope_key,
        responsible_staff_id=staff_id,
        workflow_status="draft",
    )
    db.add(session)
    db.flush()
    return session


def _record_change(
    db: Session,
    attendance: Attendance,
    school_id: int,
    old_status: str | None,
    new_status: str,
    user_id: int | None,
    reason: str | None,
) -> None:
    if old_status == new_status:
        return
    db.add(
        AttendanceHistory(
            attendance_id=attendance.attendance_id,
            student_id=attendance.student_id,
            school_id=school_id,
            old_status=old_status,
            new_status=new_status,
            changed_by=user_id,
            reason=reason,
        )
    )


def save_session_draft(
    db: Session,
    session: AttendanceSession,
    entries: list[dict],
    staff_id: int,
    user_id: int,
) -> list[Attendance]:
    # Serialize saves and submissions of the same sheet. A concurrent submit
    # cannot flip the session after we decide it is still editable.
    validate_attendance_date(session.attendance_date)
    validate_entries(entries, allow_unmarked=True)
    locked_session = (
        db.query(AttendanceSession)
        .filter(AttendanceSession.session_id == session.session_id)
        .with_for_update()
        .first()
    )
    if locked_session is None:
        raise NotFoundError("Attendance session not found")
    if locked_session.workflow_status != "draft":
        raise ConflictError("This attendance sheet is already submitted")
    session = locked_session
    if session.scope_key != "class":
        raise ForbiddenError("Only class-owned attendance sheets are editable")

    try:
        existing_rows = _save_draft_rows(db, session, entries, staff_id, user_id)
    except Exception:
        db.rollback()
        raise
    db.commit()
    return existing_rows


def _save_draft_rows(
    db: Session,
    session: AttendanceSession,
    entries: list[dict],
    staff_id: int,
    user_id: int,
) -> list[Attendance]:
    roster_ids = {student.student_id for student in students_for_class(db, session.class_id)}
    for entry in entries:
        if entry["student_id"] not in roster_ids:
            raise NotFoundError(
                f"Student {entry['student_id']} is not in this class"
            )
        existing = db.query(Attendance).filter(
            Attendance.student_id == entry["student_id"],
            Attendance.date == session.attendance_date,
        ).with_for_update().populate_existing().first()
        if existing is not None:
            if existing.class_id != session.class_id:
                raise ForbiddenError("This attendance row belongs to another class")
            if existing.workflow_status in ("submitted", "locked"):
                raise ConflictError("Submitted attendance is locked; use a correction request")
            if existing.workflow_status == "draft" and existing.session_id not in (None, session.session_id):
                raise ForbiddenError("This attendance row belongs to another draft sheet")
            if existing.marked_by not in (None, staff_id):
                raise ForbiddenError("This attendance row belongs to another teacher")

        old_status = existing.status if existing is not None else None
        # The protected-state/ownership check is repeated inside ON CONFLICT,
        # so a submit that commits after the check above cannot be rewritten
        # back to draft. A skipped write is surfaced instead of being ignored.
        write_guard = and_(
            Attendance.class_id == session.class_id,
            Attendance.workflow_status.notin_(["submitted", "locked"]),
            or_(
                Attendance.session_id.is_(None),
                Attendance.session_id == session.session_id,
            ),
            or_(Attendance.marked_by.is_(None), Attendance.marked_by == staff_id),
        )
        stmt = pg_insert(Attendance).values(
            student_id=entry["student_id"],
            class_id=session.class_id,
            date=session.attendance_date,
            status=entry["status"],
            marked_by=staff_id,
            workflow_status="draft",
            session_id=session.session_id,
            updated_by_user=user_id,
        ).on_conflict_do_update(
            index_elements=["student_id", "date"],
            set_={
                "status": entry["status"],
                "class_id": session.class_id,
                "marked_by": staff_id,
                "workflow_status": "draft",
                "session_id": session.session_id,
                "updated_by_user": user_id,
            },
            where=write_guard,
        )
        result = db.execute(stmt)
        if result.rowcount == 0:
            current = db.query(Attendance).filter(
                Attendance.student_id == entry["student_id"],
                Attendance.date == session.attendance_date,
            ).populate_existing().first()
            if current is not None and current.class_id != session.class_id:
                raise ForbiddenError("This attendance row changed class during save")
            if current is not None and current.workflow_status in ("submitted", "locked"):
                raise ConflictError("Submitted attendance is locked; use a correction request")
            if current is not None and (
                (current.workflow_status == "draft" and current.session_id != session.session_id)
                or current.marked_by not in (None, staff_id)
            ):
                raise ForbiddenError("This attendance row changed owner during save")
            raise ConflictError("Attendance row changed during save; retry")
        db.flush()
        row = db.query(Attendance).filter(
            Attendance.student_id == entry["student_id"],
            Attendance.date == session.attendance_date,
        ).populate_existing().first()
        _record_change(db, row, session.school_id, old_status, entry["status"], user_id, "draft saved")
    return session_rows(db, session.session_id)


def submit_session(db: Session, session: AttendanceSession, user_id: int) -> dict:
    locked = (
        db.query(AttendanceSession)
        .filter(AttendanceSession.session_id == session.session_id)
        .with_for_update()
        .first()
    )
    if locked is None:
        raise NotFoundError("Attendance session not found")
    if locked.workflow_status != "draft":
        raise ConflictError("This attendance sheet is already submitted")
    if locked.scope_key != "class":
        raise ForbiddenError("Only class-owned attendance sheets can be submitted")
    session = locked

    try:
        rows = session_rows(db, session.session_id)
        for row in rows:
            if row.status == "Unmarked":
                raise ConflictError("Every student must be marked before submission")

        # A submitted sheet must resolve the whole active class roster. Saving
        # one row cannot leave the remaining students permanently Unmarked.
        roster_ids = {student.student_id for student in students_for_class(db, session.class_id)}
        saved_ids = {row.student_id for row in rows}
        if roster_ids - saved_ids:
            raise ConflictError("Every student in the class must be marked before submission")

        session.workflow_status = "submitted"
        session.submitted_at = func.now()
        session.submitted_by = user_id
        db.query(Attendance).filter(Attendance.session_id == session.session_id).update(
            {"workflow_status": "submitted", "updated_by_user": user_id},
            synchronize_session=False,
        )
        db.flush()
        result = {
            "session_id": session.session_id,
            "workflow_status": session.workflow_status,
            "submitted_at": session.submitted_at,
            "submitted_rows": len(rows),
        }
    except Exception:
        db.rollback()
        raise
    # The route commits after creating the teacher inbox notification.
    return result


def session_rows(db: Session, session_id: int) -> list[Attendance]:
    return (
        db.query(Attendance)
        .populate_existing()
        .filter(Attendance.session_id == session_id)
        .order_by(Attendance.student_id)
        .all()
    )


def students_for_class(db: Session, class_id: int) -> list[Student]:
    return (
        db.query(Student)
        .filter(Student.class_id == class_id, Student.is_active.is_(True))
        .order_by(Student.roll_number, Student.name)
        .all()
    )


def class_date_sheet(db: Session, class_id: int, the_date: date) -> list[dict]:
    rows = {
        row.student_id: row
        for row in db.query(Attendance).populate_existing().filter(
            Attendance.class_id == class_id, Attendance.date == the_date
        ).all()
    }
    result = []
    for student in students_for_class(db, class_id):
        row = rows.get(student.student_id)
        result.append(
            {
                "student_id": student.student_id,
                "student_name": student.name,
                "roll_number": student.roll_number,
                "admission_no": student.admission_no,
                "status": row.status if row else "Unmarked",
                "workflow_status": row.workflow_status if row else "unmarked",
                "marked_by": row.marked_by if row else None,
                "session_id": row.session_id if row else None,
                "date": the_date,
            }
        )
    return result


def attendance_history(
    db: Session,
    school_id: int,
    *,
    student_id: int | None = None,
    class_id: int | None = None,
    class_ids: list[int] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[dict]:
    """Append-only status transitions, joined back to the owning class/date."""
    q = (
        db.query(AttendanceHistory, Attendance.class_id, Attendance.date)
        .join(Attendance, Attendance.attendance_id == AttendanceHistory.attendance_id)
        .filter(AttendanceHistory.school_id == school_id)
    )
    if student_id is not None:
        q = q.filter(AttendanceHistory.student_id == student_id)
    if class_id is not None:
        q = q.filter(Attendance.class_id == class_id)
    if class_ids is not None:
        q = q.filter(Attendance.class_id.in_(class_ids))
    if date_from is not None:
        q = q.filter(Attendance.date >= date_from)
    if date_to is not None:
        q = q.filter(Attendance.date <= date_to)
    rows = q.order_by(
        Attendance.date.desc(), AttendanceHistory.history_id.desc()
    ).all()
    return [
        {
            "history_id": history.history_id,
            "attendance_id": history.attendance_id,
            "student_id": history.student_id,
            "class_id": owning_class_id,
            "date": attendance_date,
            "old_status": history.old_status,
            "new_status": history.new_status,
            "changed_by": history.changed_by,
            "reason": history.reason,
            "created_at": history.created_at,
        }
        for history, owning_class_id, attendance_date in rows
    ]


def class_attendance_range(
    db: Session, class_id: int, date_from: date, date_to: date
) -> dict:
    """Monthly-style per-student attendance roll-up for the active roster."""
    students = students_for_class(db, class_id)
    by_student = defaultdict(list)
    for row in db.query(Attendance).filter(
        Attendance.class_id == class_id,
        Attendance.date >= date_from,
        Attendance.date <= date_to,
    ).all():
        by_student[row.student_id].append(row)

    day_count = (date_to - date_from).days + 1
    student_rows = []
    for student in students:
        rows = by_student.get(student.student_id, [])
        marked = [row for row in rows if row.status in ("Present", "Absent")]
        present = sum(row.status == "Present" for row in marked)
        absent = sum(row.status == "Absent" for row in marked)
        marked_days = len(marked)
        student_rows.append(
            {
                "student_id": student.student_id,
                "student_name": student.name,
                "roll_number": student.roll_number,
                "admission_no": student.admission_no,
                "photo_url": student.photo_url,
                "present": present,
                "absent": absent,
                "unmarked_days": max(0, day_count - marked_days),
                "marked_days": marked_days,
                "percentage": round(100 * present / marked_days) if marked_days else 0,
            }
        )

    return {
        "class_id": class_id,
        "date_from": date_from,
        "date_to": date_to,
        "present": sum(row["present"] for row in student_rows),
        "absent": sum(row["absent"] for row in student_rows),
        "marked_days": sum(row["marked_days"] for row in student_rows),
        "students": student_rows,
    }


def create_attendance_correction_request(
    db: Session,
    *,
    school_id: int,
    attendance: Attendance,
    requested_status: str,
    reason: str,
    user_id: int,
    staff_id: int | None,
) -> AttendanceCorrectionRequest:
    """Stage a correction request without changing the attendance row.

    The row is locked so two concurrent requests for the same attendance cannot
    both pass the pending check. The route commits this together with the admin
    notification; a notification failure must never leave an invisible request.
    """
    cleaned_reason = reason.strip() if reason else ""
    if len(cleaned_reason) < 3:
        raise AppError("Give a reason for the correction")
    if len(cleaned_reason) > 500:
        raise AppError("Correction reason is too long")
    if requested_status not in MARKABLE_STATUSES:
        raise AppError("A correction must resolve to Present or Absent")
    if not student_in_school(db, attendance.student_id, school_id):
        raise NotFoundError("Attendance record not found")

    locked = (
        db.query(Attendance)
        .filter(Attendance.attendance_id == attendance.attendance_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if locked is None:
        raise NotFoundError("Attendance record not found")
    if locked.workflow_status not in ("submitted", "locked"):
        raise ConflictError("Only submitted attendance can be corrected")
    if locked.status == requested_status:
        raise ConflictError("Attendance is already marked as requested")

    pending = db.query(AttendanceCorrectionRequest).filter(
        AttendanceCorrectionRequest.school_id == school_id,
        AttendanceCorrectionRequest.attendance_id == locked.attendance_id,
        AttendanceCorrectionRequest.status == "pending",
    ).first()
    if pending is not None:
        raise ConflictError("A correction request is already pending for this row")

    row = AttendanceCorrectionRequest(
        school_id=school_id,
        attendance_id=locked.attendance_id,
        student_id=locked.student_id,
        requested_status=requested_status,
        reason=cleaned_reason,
        requested_by=user_id,
        requested_by_staff=staff_id,
    )
    db.add(row)
    try:
        db.flush()
    except Exception:
        db.rollback()
        raise
    db.refresh(row)
    return row


def list_attendance_correction_requests(
    db: Session,
    school_id: int,
    status: str | None = None,
    requested_by: int | None = None,
) -> list[AttendanceCorrectionRequest]:
    q = db.query(AttendanceCorrectionRequest).filter(
        AttendanceCorrectionRequest.school_id == school_id
    )
    if status:
        q = q.filter(AttendanceCorrectionRequest.status == status)
    if requested_by is not None:
        q = q.filter(AttendanceCorrectionRequest.requested_by == requested_by)
    return q.order_by(AttendanceCorrectionRequest.created_at.desc()).all()


def attendance_dates_by_id(db: Session, attendance_ids: list[int]) -> dict[int, date]:
    """Resolve correction target dates in one query for the response payload."""
    if not attendance_ids:
        return {}
    return {
        attendance_id: on_date
        for attendance_id, on_date in db.query(
            Attendance.attendance_id, Attendance.date
        ).filter(Attendance.attendance_id.in_(attendance_ids)).all()
    }


def decide_attendance_correction_request(
    db: Session,
    school_id: int,
    request_id: int,
    approve: bool,
    user_id: int,
    decision_note: str | None,
) -> AttendanceCorrectionRequest:
    row = (
        db.query(AttendanceCorrectionRequest)
        .filter(
            AttendanceCorrectionRequest.request_id == request_id,
            AttendanceCorrectionRequest.school_id == school_id,
        )
        .with_for_update()
        .first()
    )
    if row is None:
        raise NotFoundError("Attendance correction request not found")
    if row.status != "pending":
        raise ConflictError("This correction request was already decided")

    try:
        if approve:
            # School ownership is re-checked on the target row: a tampered or
            # cross-school request id can never approve another school's mark.
            attendance = (
                db.query(Attendance)
                .join(Student, Student.student_id == Attendance.student_id)
                .filter(
                    Attendance.attendance_id == row.attendance_id,
                    Student.school_id == school_id,
                )
                .with_for_update()
                .first()
            )
            if attendance is None:
                raise NotFoundError("Attendance row not found")
            if attendance.workflow_status not in ("submitted", "locked"):
                raise ConflictError("Only submitted attendance can be corrected")
            if row.requested_status not in MARKABLE_STATUSES:
                raise AppError("A correction must resolve to Present or Absent")

            old_status = attendance.status
            attendance.status = row.requested_status
            attendance.workflow_status = "locked"
            attendance.updated_by_user = user_id
            _record_change(
                db, attendance, school_id, old_status, row.requested_status,
                user_id, f"correction approved: {row.reason}",
            )

        row.status = "approved" if approve else "rejected"
        row.decided_by = user_id
        row.decided_at = func.now()
        row.decision_note = decision_note
        # Stage the decision so the route can commit it with the recipient's
        # notification; a notification failure must not leave a decided request.
        db.flush()
        db.refresh(row)
    except Exception:
        db.rollback()
        raise
    return row


# ---- Staff attendance -------------------------------------------------------
def _parse_time(value) -> time | None:
    """Accept 'HH:MM' or 'HH:MM:SS' (or a time already) into a datetime.time."""
    if value is None or isinstance(value, time):
        return value
    text_value = str(value).strip()
    if not text_value:
        return None
    parts = text_value.split(":")
    hour, minute = int(parts[0]), int(parts[1])
    second = int(parts[2]) if len(parts) > 2 else 0
    return time(hour=hour, minute=minute, second=second)


def staff_in_school(db: Session, staff_id: int, school_id: int) -> bool:
    return (
        db.query(Staff.staff_id)
        .filter(Staff.staff_id == staff_id, Staff.school_id == school_id)
        .first()
        is not None
    )


def mark_staff_bulk(
    db: Session, school_id: int, the_date: date, entries: list[dict], marked_by: int | None
) -> list[dict]:
    """Upsert staff attendance for a date — re-marking overwrites the row.

    Keeps staff.name alongside each row so callers get a display-ready sheet
    without a second query.
    """
    results = []
    for e in entries:
        stmt = (
            pg_insert(StaffAttendance)
            .values(
                school_id=school_id,
                staff_id=e["staff_id"],
                date=the_date,
                status=e["status"],
                check_in=_parse_time(e.get("check_in")),
                check_out=_parse_time(e.get("check_out")),
                remarks=e.get("remarks"),
                marked_by=marked_by,
            )
            .on_conflict_do_update(
                index_elements=["staff_id", "date"],
                set_={
                    "status": e["status"],
                    "check_in": _parse_time(e.get("check_in")),
                    "check_out": _parse_time(e.get("check_out")),
                    "remarks": e.get("remarks"),
                    "marked_by": marked_by,
                },
            )
        )
        db.execute(stmt)
    db.commit()
    return staff_attendance_rows(
        db, school_id, the_date, the_date, [e["staff_id"] for e in entries] or None
    )


def staff_attendance_rows(
    db: Session,
    school_id: int,
    date_from: date | None,
    date_to: date | None,
    staff_ids: list[int] | None = None,
) -> list[dict]:
    q = db.query(
        StaffAttendance, Staff.name, Staff.person_type
    ).join(Staff, Staff.staff_id == StaffAttendance.staff_id).filter(
        StaffAttendance.school_id == school_id
    )
    if staff_ids is not None:
        if not staff_ids:
            return []
        q = q.filter(StaffAttendance.staff_id.in_(staff_ids))
    if date_from:
        q = q.filter(StaffAttendance.date >= date_from)
    if date_to:
        q = q.filter(StaffAttendance.date <= date_to)
    rows = q.order_by(StaffAttendance.date.desc(), Staff.name).all()
    return [
        {
            "attendance_id": row.attendance_id,
            "school_id": row.school_id,
            "staff_id": row.staff_id,
            "staff_name": name,
            "person_type": person_type,
            "date": row.date,
            "status": row.status,
            "check_in": row.check_in,
            "check_out": row.check_out,
            "remarks": row.remarks,
        }
        for row, name, person_type in rows
    ]


def latest_staff_attendance(db: Session, school_id: int) -> list[dict]:
    """The most recent attendance row per staff member, for a status overview."""
    subq = (
        db.query(StaffAttendance.staff_id, func.max(StaffAttendance.date).label("last_date"))
        .filter(StaffAttendance.school_id == school_id)
        .group_by(StaffAttendance.staff_id)
        .subquery()
    )
    q = (
        db.query(StaffAttendance, Staff.name, Staff.person_type)
        .join(Staff, Staff.staff_id == StaffAttendance.staff_id)
        .join(
            subq,
            (subq.c.staff_id == StaffAttendance.staff_id)
            & (subq.c.last_date == StaffAttendance.date),
        )
        .filter(StaffAttendance.school_id == school_id)
    )
    return [
        {
            "attendance_id": row.attendance_id,
            "school_id": row.school_id,
            "staff_id": row.staff_id,
            "staff_name": name,
            "person_type": person_type,
            "date": row.date,
            "status": row.status,
            "check_in": row.check_in,
            "check_out": row.check_out,
            "remarks": row.remarks,
        }
        for row, name, person_type in q.order_by(Staff.name).all()
    ]
