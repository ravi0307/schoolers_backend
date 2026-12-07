from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from common.audit import bulk_modified_columns
from common.models import LeaveRequest, Parent, ParentStudent, Staff, Student, User
from common.exceptions import ConflictError


_REVIEW_TRANSITIONS = {
    "Pending": {"Approved", "Rejected"},
    "Approved": set(),
    "Rejected": set(),
}


def _reviewer_names(db: Session, user_ids: set[int]) -> dict[int, str]:
    """Resolve a display name for each audit actor id.

    The users table stores no name of its own, so prefer the linked staff or
    parent row and fall back to the username. Accounts with no linked person
    (for example the school's own admin login) legitimately resolve to their
    username.
    """
    if not user_ids:
        return {}
    names: dict[int, str] = {}
    for user in db.query(User).filter(User.user_id.in_(user_ids)).all():
        name = None
        if user.linked_person_id is not None:
            if user.role == "parent":
                row = db.query(Parent.name).filter(Parent.parent_id == user.linked_person_id).first()
            else:
                row = db.query(Staff.name).filter(Staff.staff_id == user.linked_person_id).first()
            if row:
                name = row[0]
        if name:
            names[user.user_id] = name
        elif user.role == "admin":
            # The school's own admin login has no linked person row, so its
            # username ("blue.horizon") is not a useful approver name.
            names[user.user_id] = "School Admin"
        else:
            names[user.user_id] = user.username
    return names


def _attach_reviewer_info(db: Session, leaves: list[LeaveRequest]) -> list[LeaveRequest]:
    """Add response-only reviewer fields from the audit columns.

    ``modified_by`` / ``modified_at`` are stamped by the audit layer on the
    approve/reject update. While a request is Pending these columns hold the
    creator and creation time, so we leave reviewer fields NULL until a
    decision exists. Historical rows written directly by the seed have no
    actor, so they stay NULL instead of inventing a reviewer.
    """
    actor_ids = {leave.modified_by for leave in leaves if leave.modified_by is not None}
    names = _reviewer_names(db, actor_ids)
    for leave in leaves:
        name = names.get(leave.modified_by) if leave.modified_by is not None else None
        decided = leave.status != "Pending"
        leave.reviewed_by = name if decided else None
        leave.reviewed_at = leave.modified_at if name and decided else None
    return leaves


def create(
    db: Session, school_id: int, data: dict, *, commit: bool = True
) -> LeaveRequest:
    """Create a leave request.

    Callers that also write parent notifications pass ``commit=False`` so the
    leave and those notifications commit as one unit. ``flush`` still assigns
    the id needed by notification event keys.
    """
    leave = LeaveRequest(school_id=school_id, **data)
    db.add(leave)
    if commit:
        db.commit()
        db.refresh(leave)
    else:
        db.flush()
    return leave


def list_for_school(db: Session, school_id: int, status: str | None = None) -> list[LeaveRequest]:
    q = db.query(LeaveRequest).filter(LeaveRequest.school_id == school_id, LeaveRequest.is_active.is_(True))
    if status:
        q = q.filter(LeaveRequest.status == status)
    rows = q.order_by(LeaveRequest.created_at.desc()).all()
    return _attach_reviewer_info(db, rows)


def list_for_requester_names(
    db: Session,
    school_id: int,
    names: list[str],
    requester_types: list[str] | None = None,
    student_ids: list[int] | None = None,
    staff_id: int | None = None,
) -> list[LeaveRequest]:
    """Active requests in this school filed under any of *names*.

    ``requester_types`` matters because display names are not unique: the same
    school can have a student and a staff member with the same name, and a
    parent's child list must never surface the staff member's requests.

    New student leaves carry a verified ``student_id``, so those rows are
    selected by identity. Legacy name-only rows remain visible as a fallback
    until they are retired; they must not shadow identity-based rows.

    Staff leaves (teacher/staff/pilot) are bound to a stable ``staff_id`` at
    creation time. When ``staff_id`` is provided, it takes precedence over
    name matching so renaming the staff member does not break ownership.
    """
    if not names and not student_ids and staff_id is None:
        return []
    
    # Build the filter conditions
    conditions = [
        LeaveRequest.school_id == school_id,
        LeaveRequest.is_active.is_(True),
    ]
    
    if requester_types:
        conditions.append(LeaveRequest.requester_type.in_(requester_types))
    
    # Student leaves: filter by verified student_id (new) or name-only legacy
    if student_ids is not None:
        identity_match = LeaveRequest.student_id.in_(student_ids or [])
        name_match = LeaveRequest.requester_name.in_(names or [])
        name_only_legacy = and_(
            LeaveRequest.student_id.is_(None),
            name_match,
        )
        conditions.append(or_(identity_match, name_only_legacy))
    # Staff leaves: filter ONLY by stable staff_id when provided.
    # Legacy rows without staff_id are NOT accessible via /mine — they
    # require verified ownership evidence (populated by backfill) before
    # they can be reconciled. Name-based fallback is intentionally removed
    # because an attacker could rename to another staff member's name and
    # steal their unlinked leave history.
    elif staff_id is not None:
        conditions.append(LeaveRequest.staff_id == staff_id)
    # Legacy name-only filter (for parents or old data)
    elif names:
        conditions.append(LeaveRequest.requester_name.in_(names))
    
    q = db.query(LeaveRequest).filter(*conditions)
    rows = q.order_by(LeaveRequest.created_at.desc()).all()
    # The requester's own history shows approval details too, so resolve the
    # reviewer from the audit columns exactly like the admin view does.
    return _attach_reviewer_info(db, rows)


def child_student_ids_of_parent(db: Session, school_id: int, parent_id: int | None) -> list[int]:
    """Active child ids linked to one parent in this school."""
    if parent_id is None:
        return []
    rows = (
        db.query(Student.student_id)
        .join(ParentStudent, ParentStudent.student_id == Student.student_id)
        .filter(
            ParentStudent.parent_id == parent_id,
            Student.school_id == school_id,
            Student.is_active.is_(True),
        )
        .all()
    )
    return [row[0] for row in rows]


def resolve_student_id(
    db: Session,
    school_id: int,
    *,
    requester_name: str,
    student_id: int | None = None,
    parent_id: int | None = None,
) -> int | None:
    """Resolve the one verified child a student leave belongs to.

    An explicit id wins, but only when it belongs to this school and, for a
    parent filing, to that parent's own child list. Without an id, a parent is
    matched only against their own children; other roles need a unique active
    student in the school. Ambiguous names require an explicit id.
    """
    query = db.query(Student).filter(
        Student.school_id == school_id,
        Student.is_active.is_(True),
    )
    if student_id is not None:
        student = query.filter(Student.student_id == student_id).first()
        if not student:
            return None
        if parent_id is not None and student_id not in child_student_ids_of_parent(
            db, school_id, parent_id
        ):
            return None
        return student_id
    if parent_id is not None:
        matches = [
            row.student_id
            for row in query.filter(
                Student.student_id.in_(child_student_ids_of_parent(db, school_id, parent_id)),
                Student.name == requester_name,
            ).all()
        ]
    else:
        matches = [
            row.student_id for row in query.filter(Student.name == requester_name).all()
        ]
    return matches[0] if len(matches) == 1 else None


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
    *,
    commit: bool = True,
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

    if commit:
        db.commit()
    db.refresh(leave)
    return _attach_reviewer_info(db, [leave])[0]
