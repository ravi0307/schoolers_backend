from sqlalchemy.orm import Session

from common.audit import bulk_modified_columns
from common.models import LeaveRequest, ParentStudent, Staff, Student
from common.exceptions import ConflictError


_REVIEW_TRANSITIONS = {
    "Pending": {"Approved", "Rejected"},
    "Approved": set(),
    "Rejected": set(),
}


def create(db: Session, school_id: int, data: dict) -> LeaveRequest:
    leave = LeaveRequest(school_id=school_id, **data)
    db.add(leave)
    db.commit()
    db.refresh(leave)
    return leave


def list_for_school(db: Session, school_id: int, status: str | None = None) -> list[LeaveRequest]:
    q = db.query(LeaveRequest).filter(LeaveRequest.school_id == school_id, LeaveRequest.is_active.is_(True))
    if status:
        q = q.filter(LeaveRequest.status == status)
    return q.order_by(LeaveRequest.created_at.desc()).all()


def list_for_requester_names(
    db: Session,
    school_id: int,
    names: list[str],
    requester_types: list[str] | None = None,
) -> list[LeaveRequest]:
    """Active requests in this school filed under any of *names*.

    ``requester_types`` matters because display names are not unique: the same
    school can have a student and a staff member with the same name, and a
    parent's child list must never surface the staff member's requests.
    """
    if not names:
        return []
    q = db.query(LeaveRequest).filter(
        LeaveRequest.school_id == school_id,
        LeaveRequest.requester_name.in_(names),
        LeaveRequest.is_active.is_(True),
    )
    if requester_types:
        q = q.filter(LeaveRequest.requester_type.in_(requester_types))
    return q.order_by(LeaveRequest.created_at.desc()).all()


def child_names_of_parent(db: Session, school_id: int, parent_id: int | None) -> list[str]:
    """Active children of one parent, limited to the caller's own school."""
    if parent_id is None:
        return []
    rows = (
        db.query(Student.name)
        .join(ParentStudent, ParentStudent.student_id == Student.student_id)
        .filter(
            ParentStudent.parent_id == parent_id,
            Student.school_id == school_id,
            Student.is_active.is_(True),
        )
        .all()
    )
    return [row[0] for row in rows if row[0]]


def staff_name(db: Session, school_id: int, staff_id: int | None) -> str | None:
    """Display name behind a teacher/staff/pilot login, used to scope /mine."""
    if staff_id is None:
        return None
    row = (
        db.query(Staff.name)
        .filter(
            Staff.staff_id == staff_id,
            Staff.school_id == school_id,
            Staff.is_active.is_(True),
        )
        .first()
    )
    return row[0] if row else None


def get(db: Session, school_id: int, leave_id: int) -> LeaveRequest | None:
    """Resolve an active request inside the caller's school only."""
    return (
        db.query(LeaveRequest)
        .filter(
            LeaveRequest.school_id == school_id,
            LeaveRequest.leave_id == leave_id,
            LeaveRequest.is_active.is_(True),
        )
        .first()
    )


def set_status(
    db: Session,
    leave: LeaveRequest,
    status: str,
    remark: str | None = None,
) -> LeaveRequest:
    allowed = _REVIEW_TRANSITIONS.get(leave.status, set())
    if status not in allowed:
        raise ConflictError(
            f"Leave request is already {leave.status.lower()} and cannot be reviewed again"
        )

    values = {LeaveRequest.status: status, **bulk_modified_columns()}
    if remark is not None:
        values[LeaveRequest.review_remark] = remark

    updated = (
        db.query(LeaveRequest)
        .filter(
            LeaveRequest.leave_id == leave.leave_id,
            LeaveRequest.school_id == leave.school_id,
            LeaveRequest.is_active.is_(True),
            LeaveRequest.status == leave.status,
        )
        .update(values, synchronize_session="fetch")
    )
    if updated != 1:
        db.rollback()
        raise ConflictError("Leave request was already reviewed")

    db.commit()
    db.refresh(leave)
    return leave
