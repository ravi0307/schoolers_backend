from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from common.database import get_db
from common.dependencies import require_role, require_school_scope, CurrentUser
from common.exceptions import NotFoundError
import repository as repo
from schemas import LeaveRequestCreate, LeaveRequestRead, LeaveRequestReview

router = APIRouter(prefix="/leave", tags=["leave"])


@router.post("", response_model=LeaveRequestRead, status_code=201)
def create_leave_request(
    payload: LeaveRequestCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "staff", "pilot", "admin")),
):
    data = payload.model_dump()
    # Parents file for a named child, so their requester_name is meaningful.
    # Everyone else files for themselves: resolve the display name from the
    # linked staff row rather than trusting the client's free-text value, so
    # GET /leave/mine can reliably find the caller's own requests.
    if current_user.role != "parent":
        own_name = repo.staff_name(db, school_id, current_user.linked_person_id)
        if own_name:
            data["requester_name"] = own_name
    return repo.create(db, school_id, data)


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
    pilots see the requests filed in their own name. Never cross-school and
    never another requester's rows.
    """
    if current_user.role == "parent":
        names = repo.child_names_of_parent(db, school_id, current_user.linked_person_id)
        requester_types = ["Student"]
    else:
        name = repo.staff_name(db, school_id, current_user.linked_person_id)
        names = [name] if name else []
        requester_types = [current_user.role.capitalize()]
    return repo.list_for_requester_names(db, school_id, names, requester_types)


@router.patch("/{leave_id}/approve", response_model=LeaveRequestRead)
def approve(
    leave_id: int,
    payload: LeaveRequestReview | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    leave = repo.get(db, school_id, leave_id)
    if not leave:
        raise NotFoundError("Leave request not found")
    return repo.set_status(db, leave, "Approved", remark=payload.remark if payload else None)


@router.patch("/{leave_id}/reject", response_model=LeaveRequestRead)
def reject(
    leave_id: int,
    payload: LeaveRequestReview | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    leave = repo.get(db, school_id, leave_id)
    if not leave:
        raise NotFoundError("Leave request not found")
    return repo.set_status(db, leave, "Rejected", remark=payload.remark if payload else None)
