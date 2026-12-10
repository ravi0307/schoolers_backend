"""Shared visibility rule for support tickets.

Lives in common (not in support_service) so the schools_service upload route
can apply exactly the same scope check as the support API when a file turns
out to be referenced by a ticket, without importing another service's package.

The rule mirrors the schools and notifications services: a Master sees every
ticket, a Sub-Master only tickets for schools they created and still active,
and a school admin only their own school's.
"""
from sqlalchemy import Text, func
from sqlalchemy.orm import Session

from common.authz import SUBMASTER_ROLE, is_master_like, is_school_admin


def can_view_support_ticket(current_user, ticket, db: Session | None = None) -> bool:
    """Who may read one ticket.

    ``current_user`` may be None (an anonymous caller on a public route); a
    ticket is never visible anonymously. A guessed ticket id cannot cross a
    Sub-Master's scope: only schools they created count, and a soft-deleted
    school stops exposing its tickets too.
    """
    if current_user is None:
        return False
    if current_user.role == SUBMASTER_ROLE:
        if db is None:
            return False
        from common.models import School

        return (
            db.query(School.school_id)
            .filter(
                School.school_id == ticket.school_id,
                School.created_by_user_id == current_user.user_id,
                School.is_active.is_(True),
            )
            .first()
            is not None
        )
    if is_master_like(current_user.role):
        return True
    if not is_school_admin(current_user.role):
        return False
    return ticket.school_id == current_user.school_id


def _is_own_school_logo(
    school_id: int | None,
    public_logo_url: str | None,
    filename: str,
    trusted_origins: tuple[str, ...],
) -> bool:
    """Check if a file is the current public logo of the given school.

    The logo URL stored in ``school.logo_url`` is the legacy form
    (/api/v1/schools/uploads/{filename}) even though the file is stored in
    the school's scoped directory. The exemption must allow both the scoped
    (/api/v1/schools/{school_id}/uploads/{filename}) and legacy
    (/api/v1/schools/uploads/{filename}) forms, but only for this exact school —
    an external logo URL or another school's logo must not bypass the ticket
    check. A flat file (school_id=None) never gets the exemption: it is shared
    by every school, so the cross-school ticket check always decides.
    """
    if school_id is None or not public_logo_url:
        return False
    if public_logo_url.rsplit("/", 1)[-1] != filename:
        return False
    from common.storage import is_school_upload_url

    parsed = is_school_upload_url(public_logo_url, trusted_origins)
    if parsed == (school_id, filename):
        return True
    # Legacy format: /api/v1/schools/uploads/{filename} (no school id).
    # Accept it as our logo since it matches the basename we already checked.
    if public_logo_url.startswith("/api/v1/schools/uploads/"):
        return True
    return False


def guard_support_referenced_file(
    db: Session,
    current_user,
    filename: str,
    school_id: int | None = None,
    trusted_origins: tuple[str, ...] = (),
    public_logo_url: str | None = None,
) -> None:
    """Require ticket-level access when a support ticket references a file.

    Shared by every public route that can resolve a school upload file
    (schools and leave services): when any support ticket's message names the
    file, it is served only to callers who could read at least one of those
    tickets — the same scope rule the support API applies.

    ``school_id`` narrows the ticket search to one school's canonical upload
    paths. Pass ``None`` for files resolved from the legacy flat directories:
    a flat file carries no school in its URL, so a ticket from *any* school
    may reference it and every referencing ticket must be checked.

    Matches only references that name a school upload path (relative, or
    absolute on a trusted origin), then confirms in Python so a lookalike
    string cannot authorize a read. If any ticket references the file and the
    caller cannot see one, the file is not served: anonymous callers get a
    401, out-of-scope callers a 404 (same shape the support API uses to avoid
    confirming a file's existence). Files no ticket references stay public.

    A school's current logo is public by design, so it skips the lookup — but
    only when the logo URL actually points at this school's own upload route.
    A flat file (``school_id=None``) never gets the exemption: it is shared by
    every school, so the cross-school ticket check below always decides. An
    external or unrelated logo URL does not exempt either — a lookalike
    basename must not bypass the check.
    """
    # Check if this file is the school's own logo URL
    if _is_own_school_logo(school_id, public_logo_url, filename, trusted_origins):
        return

    from common.exceptions import NotFoundError, UnauthorizedError
    from common.models import SupportTicket, SupportTicketMessage

    query = (
        db.query(SupportTicketMessage.ticket_id, SupportTicketMessage.attachments)
        .join(SupportTicket, SupportTicket.ticket_id == SupportTicketMessage.ticket_id)
    )
    if school_id is not None:
        query = query.filter(SupportTicket.school_id == school_id)
    # Narrow in SQL (text match on the small attachments column) before the
    # exact Python check, so an ordinary public file load does not pull every
    # support message body. Only two columns are selected.
    candidates = (
        query.filter(func.cast(SupportTicketMessage.attachments, Text).like(f"%{filename}%"))
        .all()
    )
    referencing_ids = {
        ticket_id
        for ticket_id, attachments in candidates
        if any(
            _referenced_filename(url, school_id, trusted_origins) == filename
            for url in (attachments or [])
        )
    }
    if not referencing_ids:
        return
    if current_user is None:
        raise UnauthorizedError("Authentication required to read this attachment")
    referencing = (
        db.query(SupportTicket)
        .filter(SupportTicket.ticket_id.in_(referencing_ids))
        .all()
    )
    if not any(can_view_support_ticket(current_user, t, db) for t in referencing):
        raise NotFoundError("File not found")


def _referenced_filename(
    url: str, school_id: int | None, trusted_origins: tuple[str, ...]
) -> str | None:
    """The filename a message's attachment URL references, if it matches the scope.

    With a school id, only that school's upload paths count. With ``None``
    (legacy flat files, whose URLs name any school), any school's upload path
    referencing the same filename counts.
    """
    from common.storage import extract_upload_filename, is_school_upload_url

    if school_id is None:
        parsed = is_school_upload_url(url, trusted_origins)
        return parsed[1] if parsed else None
    return extract_upload_filename(url, school_id, trusted_origins)