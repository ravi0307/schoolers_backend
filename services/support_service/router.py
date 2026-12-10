from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from common.authz import SUBMASTER_ROLE, is_master_like
from common.database import get_db
from common.dependencies import CurrentUser, require_role
from common.exceptions import ForbiddenError, NotFoundError
from common.storage import media_type_for_filename, trusted_api_origins
import repository as repo
from schemas import (
    SupportMessageCreate,
    SupportMessageRead,
    SupportStatusUpdate,
    SupportTicketCreate,
    SupportTicketDetail,
    SupportTicketEventRead,
    SupportTicketRead,
)

router = APIRouter(prefix="/support", tags=["support"])


def _trusted_origins(request: Request) -> tuple[str, ...]:
    """The public origin(s) this service is reached on, for absolute-URL matching."""
    return trusted_api_origins(str(request.base_url))


@router.post("/tickets", response_model=SupportTicketDetail, status_code=201)
def create_ticket(
    payload: SupportTicketCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """A school admin raises an issue about the portal.

    Only an admin opens a ticket, and it is pinned to their own school from
    the session rather than any request field, so a ticket cannot be filed
    against another school. Master-like accounts work the queue; they do not
    open tickets on a school's behalf.
    """
    if current_user.school_id is None:
        raise ForbiddenError("This account is not linked to a school")
    ticket = repo.create_ticket(db, current_user, payload.model_dump())
    return repo.ticket_detail(db, ticket, _trusted_origins(request))


@router.get("/tickets", response_model=list[SupportTicketRead])
def list_tickets(
    status: str | None = Query(default=None),
    school_id: int | None = Query(
        default=None,
        description="Master-only: narrow the inbox to one school.",
    ),
    category: str | None = Query(default=None, description="Filter by ticket category."),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin", "master")),
):
    """The caller's queue: an admin's own school, or every school for master-like.

    A Sub-Master is scoped to schools they created, exactly like the schools
    and notifications services, so their inbox cannot span another operator's
    schools.
    """
    if is_master_like(current_user.role):
        owner_user_id = (
            current_user.user_id if current_user.role == SUBMASTER_ROLE else None
        )
        return repo.list_tickets(
            db,
            status=status,
            school_id=school_id,
            category=category,
            owner_user_id=owner_user_id,
        )
    if current_user.school_id is None:
        return []
    return repo.list_tickets(db, status=status, school_id=current_user.school_id, category=category)


@router.get("/tickets/{ticket_id}", response_model=SupportTicketDetail)
def get_ticket(
    ticket_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin", "master")),
):
    """One ticket and its whole message trail.

    Another school's ticket is a 404, not a 403: an admin must not be able to
    learn that a guessed ticket id exists, matching the rest of the platform.
    """
    ticket = repo.get_ticket(db, ticket_id)
    if ticket is None or not repo.can_view(current_user, ticket, db):
        raise NotFoundError("Ticket not found")
    return repo.ticket_detail(db, ticket, _trusted_origins(request))


@router.get("/tickets/{ticket_id}/events", response_model=list[SupportTicketEventRead])
def get_ticket_events(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin", "master")),
):
    """Chronological activity trail for one ticket."""
    ticket = repo.get_ticket(db, ticket_id)
    if ticket is None or not repo.can_view(current_user, ticket, db):
        raise NotFoundError("Ticket not found")
    return repo.list_events(db, ticket_id)


@router.get("/tickets/{ticket_id}/attachments/{filename}")
def download_attachment(
    ticket_id: int,
    filename: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin", "master")),
):
    """Serve one attachment only to someone who can see its ticket.

    The file must be referenced by a message on this ticket; the generic
    school-document route is readable by URL, so support hands out this
    authenticated path instead.
    """
    ticket = repo.get_ticket(db, ticket_id)
    if ticket is None or not repo.can_view(current_user, ticket, db):
        raise NotFoundError("Ticket not found")
    path = repo.attachment_path(
        db, ticket, filename, _trusted_origins(request)
    )
    if path is None:
        raise NotFoundError("Attachment not found")
    return FileResponse(path, media_type=media_type_for_filename(filename))


@router.post(
    "/tickets/{ticket_id}/messages",
    response_model=SupportMessageRead,
    status_code=201,
)
def add_message(
    ticket_id: int,
    payload: SupportMessageCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin", "master")),
):
    """Add a turn to the ticket's conversation, from either party."""
    ticket = repo.get_ticket(db, ticket_id)
    if ticket is None or not repo.can_view(current_user, ticket, db):
        raise NotFoundError("Ticket not found")
    return repo.add_message(
        db, ticket, current_user, payload.model_dump(), _trusted_origins(request)
    )


@router.patch("/tickets/{ticket_id}/status", response_model=SupportTicketRead)
def set_status(
    ticket_id: int,
    payload: SupportStatusUpdate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("master")),
):
    """Move a ticket between Open / In progress / Assigned / Completed / Cancelled.

    Only an allowed transition is accepted, and the change is recorded on the
    ticket's activity trail. A Sub-Master may only move tickets in scope.
    """
    ticket = repo.get_ticket(db, ticket_id)
    if ticket is None or not repo.can_view(current_user, ticket, db):
        raise NotFoundError("Ticket not found")
    repo.set_status(
        db,
        ticket,
        payload.status.value,
        current_user=current_user,
        note=payload.note,
    )
    return repo.ticket_summary(db, ticket)
