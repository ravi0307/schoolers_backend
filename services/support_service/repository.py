from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from common.authz import SUBMASTER_ROLE, is_master_like
from common.exceptions import AppError, NotFoundError
from common.models import (
    Media,
    Parent,
    School,
    Staff,
    SupportTicket,
    SupportTicketEvent,
    SupportTicketMessage,
    User,
)
from common.storage import is_school_upload_url, resolve_scoped_upload_path
from common.support_access import can_view_support_ticket

# Statuses a master-like account may set. "Open" is included because reopening
# is a real move: ALLOWED_TRANSITIONS governs it, and a PATCH that sets the
# status a ticket already has is an idempotent no-op rather than an event.
STATUSES = ("Open", "In progress", "Assigned", "Completed", "Cancelled")

# Allowed status moves. A reply never changes status; a status change is a
# deliberate transition. Completed/Cancelled may be reopened, but they do not
# move straight between each other — that would hide the reopen step from the
# activity trail.
ALLOWED_TRANSITIONS = {
    "Open": {"In progress", "Assigned", "Completed", "Cancelled"},
    "In progress": {"Open", "Assigned", "Completed", "Cancelled"},
    "Assigned": {"Open", "In progress", "Completed", "Cancelled"},
    "Completed": {"Open", "In progress"},
    "Cancelled": {"Open", "In progress"},
}

def author_name(db: Session, user) -> str:
    """The writer's display name, resolved from their linked person row.

    Mirrors auth_service.display_name_for without importing across services:
    a staff-linked account (admin/teacher/pilot/staff) reads Staff.name, a
    parent reads Parent.name, and anything else falls back to the username.
    """
    row = db.query(User).filter(User.user_id == user.user_id).first()
    if row is None:
        return "Unknown"
    if row.linked_person_id:
        if row.role == "parent":
            person = db.query(Parent).filter(Parent.parent_id == row.linked_person_id).first()
        else:
            person = db.query(Staff).filter(Staff.staff_id == row.linked_person_id).first()
        if person is not None and person.name:
            return person.name
    return row.username


def can_view(current_user, ticket: SupportTicket, db: Session | None = None) -> bool:
    """Who may read one ticket.

    Delegates to the shared rule in common.support_access so the schools
    upload route applies exactly the same scope check when a file turns out
    to be referenced by a ticket.
    """
    return can_view_support_ticket(current_user, ticket, db)


# Stored attachment URLs point at the shared school-document store, which is
# readable by URL. Support re-points them at its own authenticated route so a
# ticket's files are only reachable by someone who can see the ticket. Only an
# exact server-minted path for THIS ticket's school is rewritten: external
# links, other schools' uploads and legacy flat URLs are preserved untouched.


def attachment_url(
    ticket_id: int,
    url: str,
    school_id: int | None = None,
    trusted_origins: tuple[str, ...] = (),
) -> str:
    """Re-point a stored school-upload URL at the ticket's authenticated route.

    A referenced upload is ``/api/v1/schools/<school_id>/uploads/<filename>``;
    that route is readable by anyone holding the URL. The support API instead
    hands out ``/api/v1/support/tickets/<ticket>/attachments/<filename>``,
    which checks the caller can see the ticket and that the file is actually
    on it. Anything that is not an exact local school-upload path for this
    ticket's school — an external URL, another school's file, or a legacy
    flat URL — is left exactly as stored.
    """
    if not url:
        return url
    parsed = is_school_upload_url(url, trusted_origins)
    if parsed is None:
        return url  # external, other, legacy, or malformed: leave unchanged
    matched_school_id, filename = parsed
    if school_id is not None and matched_school_id != int(school_id):
        return url  # another school's upload
    if ".." in filename:
        return url
    return f"/api/v1/support/tickets/{ticket_id}/attachments/{filename}"


def _message_dict(
    message: SupportTicketMessage,
    school_id: int | None = None,
    trusted_origins: tuple[str, ...] = (),
) -> dict:
    return {
        "message_id": message.message_id,
        "author_user_id": message.author_user_id,
        "author_role": message.author_role,
        "author_name": message.author_name,
        "body": message.body,
        "attachments": [
            attachment_url(message.ticket_id, url, school_id, trusted_origins)
            for url in (message.attachments or [])
        ],
        "created_at": message.created_at,
    }


def _activity_timestamp(db: Session) -> Any:
    """Absolute timestamp evaluated when the event row is written.

    PostgreSQL's ``clock_timestamp()`` runs at INSERT time — after the ticket
    row lock is held — and is normalized to UTC before landing in the (offset
    free) column: a naive wall-clock value from a daylight-saving session
    timezone could order two committed transitions backwards across a
    fall-back hour, while UTC stays strictly increasing. Every event is
    written through this helper, so the trail is one consistent timeline.
    SQLite (tests) has no such function, so fall back to naive UTC there.
    """
    if db.get_bind().dialect.name == "postgresql":
        return text("clock_timestamp() AT TIME ZONE 'UTC'")
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _record_event(
    db: Session,
    ticket: SupportTicket,
    current_user,
    action: str,
    details: dict | None = None,
    created_at: Any = None,
) -> SupportTicketEvent:
    """Append one activity row. Caller owns the commit."""
    event = SupportTicketEvent(
        ticket_id=ticket.ticket_id,
        actor_user_id=getattr(current_user, "user_id", None),
        actor_role=getattr(current_user, "role", None),
        actor_name=author_name(db, current_user) if current_user is not None else None,
        action=action,
        details=details or {},
    )
    if created_at is not None:
        # Explicit timestamp for row-locked transitions: PostgreSQL now() is
        # transaction-start time, so a locked transition could otherwise be
        # ordered before the status it follows.
        event.created_at = created_at
    else:
        # Every event shares one absolute timeline (UTC, evaluated at INSERT)
        # rather than the column's session-timezone default, which could order
        # two committed events backwards across a daylight-saving fall-back.
        event.created_at = _activity_timestamp(db)
    db.add(event)
    db.flush()
    return event


def _summary_dict(ticket: SupportTicket, school_name: str | None, message_count: int) -> dict:
    return {
        "ticket_id": ticket.ticket_id,
        "school_id": ticket.school_id,
        "school_name": school_name,
        "created_by": ticket.created_by,
        "created_by_name": ticket.created_by_name,
        "subject": ticket.subject,
        "category": ticket.category,
        "status": ticket.status,
        "created_at": ticket.created_at,
        "updated_at": ticket.modified_at,
        "message_count": message_count,
    }


def create_ticket(
    db: Session,
    current_user,
    data: dict,
    trusted_origins: tuple[str, ...] = (),
) -> SupportTicket:
    """Open a ticket and record its description as the first message."""
    name = author_name(db, current_user)
    attachments = list(data.get("attachments") or [])
    ticket = SupportTicket(
        school_id=current_user.school_id,
        created_by=current_user.user_id,
        created_by_name=name,
        subject=data["subject"],
        category=data.get("category"),
        status="Open",
    )
    db.add(ticket)
    db.flush()

    db.add(
        SupportTicketMessage(
            ticket_id=ticket.ticket_id,
            author_user_id=current_user.user_id,
            author_role=current_user.role,
            author_name=name,
            body=data["body"],
            attachments=attachments,
        )
    )
    db.flush()
    _record_event(
        db,
        ticket,
        current_user,
        "ticket.created",
        {"subject": ticket.subject},
    )
    if attachments:
        # Files attached at open time are an activity too, same as on a reply.
        # The description itself is not a "reply", so no message.added here —
        # the backfill excludes first messages for the same reason.
        _record_event(
            db,
            ticket,
            current_user,
            "attachment.added",
            {"files": [url.rsplit("/", 1)[-1] for url in attachments]},
        )
    db.commit()
    db.refresh(ticket)
    return ticket


def list_tickets(
    db: Session,
    status: str | None = None,
    school_id: int | None = None,
    category: str | None = None,
    owner_user_id: int | None = None,
) -> list[dict]:
    """Newest-first tickets, optionally narrowed by status, school, or category.

    ``owner_user_id`` scopes the queue to schools one Sub-Master created; it is
    never derived from a request field, only from the authenticated session.
    """
    count_sq = (
        db.query(func.count(SupportTicketMessage.message_id))
        .filter(SupportTicketMessage.ticket_id == SupportTicket.ticket_id)
        .correlate(SupportTicket)
        .scalar_subquery()
    )
    q = (
        db.query(SupportTicket, School.name, count_sq.label("message_count"))
        .join(School, School.school_id == SupportTicket.school_id)
    )
    if status:
        q = q.filter(SupportTicket.status == status)
    if school_id is not None:
        q = q.filter(SupportTicket.school_id == school_id)
    if category:
        q = q.filter(SupportTicket.category == category)
    if owner_user_id is not None:
        q = q.filter(
            School.created_by_user_id == owner_user_id,
            School.is_active.is_(True),
        )
    rows = q.order_by(SupportTicket.created_at.desc(), SupportTicket.ticket_id.desc()).all()
    return [_summary_dict(ticket, name, count) for ticket, name, count in rows]


def get_ticket(db: Session, ticket_id: int) -> SupportTicket | None:
    return db.query(SupportTicket).filter(SupportTicket.ticket_id == ticket_id).first()


def ticket_summary(db: Session, ticket: SupportTicket) -> dict:
    name = (
        db.query(School.name).filter(School.school_id == ticket.school_id).scalar()
    )
    count = (
        db.query(func.count(SupportTicketMessage.message_id))
        .filter(SupportTicketMessage.ticket_id == ticket.ticket_id)
        .scalar()
    )
    return _summary_dict(ticket, name, count or 0)


def ticket_detail(
    db: Session,
    ticket: SupportTicket,
    trusted_origins: tuple[str, ...] = (),
) -> dict:
    data = ticket_summary(db, ticket)
    messages = (
        db.query(SupportTicketMessage)
        .filter(SupportTicketMessage.ticket_id == ticket.ticket_id)
        .order_by(SupportTicketMessage.created_at, SupportTicketMessage.message_id)
        .all()
    )
    data["messages"] = [
        _message_dict(m, ticket.school_id, trusted_origins) for m in messages
    ]
    return data


def add_message(
    db: Session,
    ticket: SupportTicket,
    current_user,
    data: dict,
    trusted_origins: tuple[str, ...] = (),
) -> dict:
    attachments = list(data.get("attachments") or [])
    message = SupportTicketMessage(
        ticket_id=ticket.ticket_id,
        author_user_id=current_user.user_id,
        author_role=current_user.role,
        author_name=author_name(db, current_user),
        body=data["body"],
        attachments=attachments,
    )
    db.add(message)
    # A reply is conversation only: the status is moved deliberately by the
    # master via PATCH, so replying never silently changes the ticket's state.
    db.flush()
    _record_event(
        db,
        ticket,
        current_user,
        "message.added",
        {"message_id": message.message_id},
    )
    if attachments:
        _record_event(
            db,
            ticket,
            current_user,
            "attachment.added",
            {"files": [url.rsplit("/", 1)[-1] for url in attachments]},
        )
    db.commit()
    db.refresh(message)
    return _message_dict(message, ticket.school_id, trusted_origins)


def set_status(
    db: Session,
    ticket: SupportTicket,
    status: str,
    current_user=None,
    note: str | None = None,
) -> SupportTicket:
    """Move a ticket through an allowed transition and record the activity."""
    if status not in STATUSES:
        raise ValueError(f"Unknown ticket status: {status}")
    # Re-read the ticket under a row lock to prevent concurrent patches
    # from validating against the same stale status value.
    ticket_id = ticket.ticket_id  # preserve before local reassignment
    ticket = (
        db.query(SupportTicket)
        .filter(SupportTicket.ticket_id == ticket_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if ticket is None:
        raise NotFoundError(f"Ticket {ticket_id} not found")
    previous = ticket.status
    if status == previous:
        # A no-op is idempotent: return the ticket unchanged, no event.
        db.refresh(ticket)
        return ticket
    if status not in ALLOWED_TRANSITIONS.get(previous, set()):
        raise AppError(
            f"Cannot move a ticket from {previous} to {status}",
            status_code=400,
        )
    ticket.status = status
    details = {"from": previous, "to": status}
    if note:
        details["note"] = note
    _record_event(
        db,
        ticket,
        current_user,
        "status.changed",
        details,
        created_at=_activity_timestamp(db),
    )
    db.commit()
    db.refresh(ticket)
    return ticket


def list_events(db: Session, ticket_id: int) -> list[dict]:
    """Oldest-first activity trail for one ticket."""
    rows = (
        db.query(SupportTicketEvent)
        .filter(SupportTicketEvent.ticket_id == ticket_id)
        .order_by(SupportTicketEvent.created_at, SupportTicketEvent.event_id)
        .all()
    )
    return [
        {
            "event_id": event.event_id,
            "actor_user_id": event.actor_user_id,
            "actor_role": event.actor_role,
            "actor_name": event.actor_name,
            "action": event.action,
            "details": event.details or {},
            "created_at": event.created_at,
        }
        for event in rows
    ]


def attachment_path(
    db: Session,
    ticket: SupportTicket,
    filename: str,
    trusted_origins: tuple[str, ...] = (),
) -> Path | None:
    """Resolve an attachment only if it is actually referenced by this ticket.

    A download is authorized only when a message stores the exact school-upload
    path for *this ticket's school* (relative, or absolute on this deployment's
    origin). A bare filename, an external URL, or another school's path never
    authorizes a read, so the endpoint cannot be repurposed to read an arbitrary
    file from the same school.

    Gallery media is rejected explicitly: those files share the images/videos
    directories but are served through their own visibility rules, so support
    must not become a bypass.
    """
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return None
    referencing_urls = []
    for message in db.query(SupportTicketMessage).filter(
        SupportTicketMessage.ticket_id == ticket.ticket_id
    ):
        for url in message.attachments or []:
            parsed = is_school_upload_url(url, trusted_origins)
            if parsed is None:
                continue
            school_id, referenced = parsed
            if school_id == ticket.school_id and referenced == filename:
                referencing_urls.append(url)
    if not referencing_urls:
        return None
    # A gallery asset is private even when a ticket happens to name its file.
    # Both the original and its separately stored thumbnail live in the shared
    # image directories, so either ownership claim blocks the support route.
    # Escape LIKE metacharacters: the filename is compared literally. The LIKE
    # only narrows candidates in SQL — ownership is confirmed in Python with
    # an exact filename comparison, so a thumbnail whose name merely *contains*
    # this file's name (e.g. "my-photo.pdf" for an attachment "photo.pdf")
    # cannot reject an unrelated attachment.
    escaped = (
        filename.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    pattern = f"%{escaped}%"
    gallery_rows = (
        db.query(Media.file_url, Media.thumbnail_url)
        .filter(
            or_(
                Media.file_url.like(pattern, escape="\\"),
                Media.thumbnail_url.like(pattern, escape="\\"),
            )
        )
        .all()
    )

    def _stored_basename(url: str | None) -> str:
        return url.rsplit("/", 1)[-1] if url else ""

    if any(
        filename in (_stored_basename(file_url), _stored_basename(thumbnail_url))
        for file_url, thumbnail_url in gallery_rows
    ):
        return None
    school = db.query(School).filter(School.school_id == ticket.school_id).first()
    try:
        return resolve_scoped_upload_path(
            filename,
            ticket.school_id,
            school.name if school else None,
        )
    except FileNotFoundError:
        return None
