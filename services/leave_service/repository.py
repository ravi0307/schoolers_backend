from sqlalchemy.orm import Session

from common.models import LeaveRequest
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
    leave.status = status
    if remark is not None:
        leave.review_remark = remark
    db.commit()
    db.refresh(leave)
    return leave
