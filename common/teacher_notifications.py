"""Direct, module-specific writes to a teacher's own notification inbox.

This is intentionally not a central event bus. The module that owns the event
calls this helper in its own transaction, the same way parent notifications are
created today. Delivery is in-app only; email/SMS integration remains with the
existing notification services.
"""
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.models import TeacherNotification


def notify_teacher(
    db: Session,
    *,
    school_id: int,
    recipient_user_id: int,
    category: str,
    title: str,
    message: str,
    source_module: str,
    source_type: str,
    source_event_key: str,
    deep_link: str | None = None,
    priority: str = "normal",
) -> TeacherNotification | None:
    """Idempotently insert one teacher inbox item; never raise on duplicates."""
    existing = (
        db.query(TeacherNotification)
        .filter(
            TeacherNotification.recipient_user_id == recipient_user_id,
            TeacherNotification.source_event_key == source_event_key,
        )
        .first()
    )
    if existing is not None:
        return None
    row = TeacherNotification(
        school_id=school_id,
        recipient_user_id=recipient_user_id,
        category=category,
        title=title,
        message=message,
        source_module=source_module,
        source_type=source_type,
        source_event_key=source_event_key,
        deep_link=deep_link,
        priority=priority,
    )
    # A concurrent request can insert the same event key between the check
    # above and our flush. Roll back only that insert (savepoint), so a lost
    # race never fails the caller's successful write or leaves the outer
    # transaction unusable. Sequential duplicates still return above.
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        return None
    return row
