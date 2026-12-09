"""Shared visibility rule for support tickets.

Lives in common (not in support_service) so the schools_service upload route
can apply exactly the same scope check as the support API when a file turns
out to be referenced by a ticket, without importing another service's package.

The rule mirrors the schools and notifications services: a Master sees every
ticket, a Sub-Master only tickets for schools they created and still active,
and a school admin only their own school's.
"""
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
