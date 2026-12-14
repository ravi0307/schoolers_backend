from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from common.database import get_db
from common.authz import SUBMASTER_ROLE, is_school_admin
from common.dependencies import require_role, CurrentUser
from common.exceptions import NotFoundError
from common.models import School
import repository as repo
from schemas import NotificationCreate, NotificationRead

router = APIRouter(prefix="/notifications", tags=["notifications"])


def _submaster_owns(db: Session, current_user: CurrentUser, school_id: int) -> bool:
    """A Sub-Master may only see and notify schools they created.

    Master-created and other Sub-Masters' schools are reported as not found,
    matching the schools service so scope misses cannot be probed.
    """
    if current_user.role != SUBMASTER_ROLE:
        return True
    return (
        db.query(School.school_id)
        .filter(
            School.school_id == school_id,
            School.created_by_user_id == current_user.user_id,
            School.is_active.is_(True),
        )
        .first()
        is not None
    )


@router.get("/school/{school_id}", response_model=list[NotificationRead])
def list_for_school(
    school_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin", "master")),
):
    if not _submaster_owns(db, current_user, school_id):
        raise NotFoundError(f"School {school_id} not found")
    if is_school_admin(current_user.role) and current_user.school_id != school_id:
        return []
    return [NotificationRead.from_notification(n) for n in repo.list_for_school(db, school_id)]


@router.post("/school/{school_id}", response_model=NotificationRead, status_code=201)
def send_notification(
    school_id: int,
    payload: NotificationCreate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master")),
):
    if not _submaster_owns(db, current_user, school_id):
        raise NotFoundError(f"School {school_id} not found")
    notification = repo.create(db, school_id, payload.model_dump())
    return NotificationRead.from_notification(notification)


@router.patch("/{notification_id}/read", response_model=NotificationRead)
def mark_read(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    n = repo.mark_read(db, notification_id)
    if not n:
        raise NotFoundError("Notification not found")
    return NotificationRead.from_notification(n)
