"""Parent-facing notification generation shared by all business services.

There is no Kafka broker or job runner in this codebase, so notifications are
written in the same transaction as the business event that caused them. The
unique ``(school, recipient, source_type, source_event_key)`` constraint makes
repeated events idempotent. External email is only *queued* here; delivery is
attempted in a FastAPI background task so SMTP never blocks the core request.

Only In-App and Email are operational channels. SMS and Push are visible in
preference payloads as unavailable and are never queued.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Iterable

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.config import settings
from common.database import SessionLocal
from common.email import (
    MAX_DELIVERY_ATTEMPTS,
    RETRY_MIN_AGE,
    is_email_configured,
    send_parent_notification_email,
)
from common.exceptions import ForbiddenError, NotFoundError
from common.models import (
    ExaminationSession,
    Parent,
    ParentNotification,
    ParentNotificationDelivery,
    ParentNotificationPreference,
    ParentStudent,
    School,
    Student,
    User,
)

VALID_CATEGORIES = {
    "attendance", "transport", "academics", "leave", "gallery", "fees",
    "general", "announcement", "events",
}
VALID_PRIORITIES = {"normal", "important", "urgent"}
OPTIONAL_CATEGORIES = (
    "attendance", "transport", "academics", "leave", "gallery", "fees",
    "general", "announcement", "events",
)


def _now() -> datetime:
    """Naive UTC, matching the TIMESTAMP(without timezone) columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def channel_availability() -> dict[str, dict[str, object]]:
    """Which channels the deployment can actually deliver through."""
    email_ready = is_email_configured()
    return {
        "in_app": {"available": True, "reason": None},
        "email": {
            "available": email_ready,
            "reason": None if email_ready else "Email delivery is not configured for this school.",
        },
        "sms": {"available": False, "reason": "SMS delivery is not configured."},
        "push": {"available": False, "reason": "Push notifications are not configured."},
    }


def operational_channels() -> tuple[str, ...]:
    return ("in_app", "email") if is_email_configured() else ("in_app",)


def channel_enabled(
    db: Session,
    school_id: int,
    parent_id: int,
    category: str,
    channel: str,
    priority: str = "normal",
) -> bool:
    """Resolve one preference, with policy applied in this order:

    1. In-App is always on — it is the durable record, not an opt-in channel.
    2. SMS/Push are unavailable regardless of stored rows.
    3. Urgent notifications are safety/critical and cannot be opted out.
    4. Otherwise an explicit preference wins; missing rows default to enabled.
    """
    if channel == "in_app":
        return True
    if channel not in operational_channels():
        return False
    if priority == "urgent":
        return True
    preference = (
        db.query(ParentNotificationPreference)
        .filter(
            ParentNotificationPreference.school_id == school_id,
            ParentNotificationPreference.parent_id == parent_id,
            ParentNotificationPreference.category == category,
            ParentNotificationPreference.channel == channel,
        )
        .first()
    )
    return bool(preference.enabled) if preference else True


def resolve_parent_user(
    db: Session, user_id: int, school_id: int | None, linked_person_id: int | None
) -> tuple[Parent, User]:
    """Resolve and authorize the parent behind the current JWT.

    School and parent identity come from the token/linked person, never from a
    request body. Master/admin roles cannot borrow parent endpoints.
    """
    if not school_id or not linked_person_id:
        raise ForbiddenError("User is not associated with a school parent record")
    user = (
        db.query(User)
        .filter(
            User.user_id == user_id,
            User.role == "parent",
            User.school_id == school_id,
            User.is_active.is_(True),
        )
        .first()
    )
    if not user or user.linked_person_id != linked_person_id:
        raise ForbiddenError("Parent account is not authorized for this request")
    parent = (
        db.query(Parent)
        .filter(
            Parent.parent_id == linked_person_id,
            Parent.school_id == school_id,
            Parent.is_active.is_(True),
        )
        .first()
    )
    if not parent:
        raise NotFoundError("Parent record not found")
    return parent, user


def parents_for_student(db: Session, student_id: int) -> list[tuple[Parent, User]]:
    """Active parent accounts linked to a student, scoped to the student's school."""
    student = db.query(Student).filter(Student.student_id == student_id).first()
    if not student:
        return []
    rows = (
        db.query(Parent, User)
        .join(ParentStudent, ParentStudent.parent_id == Parent.parent_id)
        .join(
            User,
            and_(
                User.linked_person_id == Parent.parent_id,
                User.role == "parent",
                User.is_active.is_(True),
            ),
        )
        .filter(
            ParentStudent.student_id == student_id,
            Parent.school_id == student.school_id,
            Parent.is_active.is_(True),
        )
        .all()
    )
    seen: set[int] = set()
    unique: list[tuple[Parent, User]] = []
    for parent, user in rows:
        if user.user_id in seen:
            continue
        seen.add(user.user_id)
        unique.append((parent, user))
    return unique


def parents_for_parent_ids(
    db: Session, school_id: int, parent_ids: Iterable[int]
) -> list[tuple[Parent, User]]:
    ids = [int(value) for value in parent_ids if value is not None]
    if not ids:
        return []
    rows = (
        db.query(Parent, User)
        .join(
            User,
            and_(
                User.linked_person_id == Parent.parent_id,
                User.role == "parent",
                User.is_active.is_(True),
            ),
        )
        .filter(
            Parent.parent_id.in_(ids),
            Parent.school_id == school_id,
            Parent.is_active.is_(True),
        )
        .all()
    )
    seen: set[int] = set()
    unique: list[tuple[Parent, User]] = []
    for parent, user in rows:
        if user.user_id in seen:
            continue
        seen.add(user.user_id)
        unique.append((parent, user))
    return unique


def parents_for_school(db: Session, school_id: int) -> list[tuple[Parent, User]]:
    """Every active parent account in a school, deduped by user id."""
    rows = (
        db.query(Parent, User)
        .join(
            User,
            and_(
                User.linked_person_id == Parent.parent_id,
                User.role == "parent",
                User.is_active.is_(True),
            ),
        )
        .filter(Parent.school_id == school_id, Parent.is_active.is_(True))
        .all()
    )
    seen: set[int] = set()
    unique: list[tuple[Parent, User]] = []
    for parent, user in rows:
        if user.user_id in seen:
            continue
        seen.add(user.user_id)
        unique.append((parent, user))
    return unique


def parents_for_class(
    db: Session, school_id: int, class_id: int
) -> list[tuple[Parent, User]]:
    """Parents of students currently enrolled in one school class."""
    student_ids = (
        db.query(Student.student_id)
        .filter(Student.school_id == school_id, Student.class_id == class_id)
    )
    rows = (
        db.query(Parent, User)
        .join(ParentStudent, ParentStudent.parent_id == Parent.parent_id)
        .join(
            User,
            and_(
                User.linked_person_id == Parent.parent_id,
                User.role == "parent",
                User.is_active.is_(True),
            ),
        )
        .filter(
            ParentStudent.student_id.in_(student_ids),
            Parent.school_id == school_id,
            Parent.is_active.is_(True),
        )
        .all()
    )
    seen: set[int] = set()
    unique: list[tuple[Parent, User]] = []
    for parent, user in rows:
        if user.user_id in seen:
            continue
        seen.add(user.user_id)
        unique.append((parent, user))
    return unique


def parents_for_exam(
    db: Session, school_id: int, exam_id: int
) -> list[tuple[Parent, User]]:
    """Parents of students in the classes an examination's sessions target."""
    class_ids = [
        row[0]
        for row in db.query(ExaminationSession.class_id)
        .filter(
            ExaminationSession.exam_id == exam_id,
            ExaminationSession.class_id.is_not(None),
        )
        .distinct()
        .all()
    ]
    if not class_ids:
        return []
    student_ids = (
        db.query(Student.student_id)
        .filter(Student.school_id == school_id, Student.class_id.in_(class_ids))
    )
    rows = (
        db.query(Parent, User)
        .join(ParentStudent, ParentStudent.parent_id == Parent.parent_id)
        .join(
            User,
            and_(
                User.linked_person_id == Parent.parent_id,
                User.role == "parent",
                User.is_active.is_(True),
            ),
        )
        .filter(
            ParentStudent.student_id.in_(student_ids),
            Parent.school_id == school_id,
            Parent.is_active.is_(True),
        )
        .all()
    )
    seen: set[int] = set()
    unique: list[tuple[Parent, User]] = []
    for parent, user in rows:
        if user.user_id in seen:
            continue
        seen.add(user.user_id)
        unique.append((parent, user))
    return unique


def _parent_email(parent: Parent, user: User) -> str | None:
    for candidate in (user.email, parent.email):
        if candidate and candidate.strip():
            return candidate.strip()
    return None


def _validate(category: str, priority: str, source_type: str, source_event_key: str) -> None:
    if category not in VALID_CATEGORIES:
        raise ValueError(f"Unsupported notification category: {category}")
    if priority not in VALID_PRIORITIES:
        raise ValueError(f"Unsupported notification priority: {priority}")
    if not source_type.strip() or not source_event_key.strip():
        raise ValueError("A source type and event key are required for idempotency")


def create_parent_notification(
    db: Session,
    *,
    school_id: int,
    parent: Parent,
    user: User,
    student_id: int | None,
    category: str,
    title: str,
    message: str,
    source_module: str,
    source_type: str,
    source_event_key: str,
    priority: str = "normal",
    deep_link: str | None = None,
    expires_at: datetime | None = None,
) -> ParentNotification | None:
    """Insert one notification and its channel deliveries, idempotently.

    The savepoint means a duplicate event rolls back only this insert, never
    the surrounding business transaction that triggered it.
    """
    _validate(category, priority, source_type, source_event_key)
    existing = (
        db.query(ParentNotification)
        .filter(
            ParentNotification.school_id == school_id,
            ParentNotification.recipient_user_id == user.user_id,
            ParentNotification.source_type == source_type,
            ParentNotification.source_event_key == source_event_key,
        )
        .first()
    )
    if existing:
        return None

    notification = ParentNotification(
        school_id=school_id,
        recipient_user_id=user.user_id,
        parent_id=parent.parent_id,
        student_id=student_id,
        category=category,
        title=title,
        message=message,
        priority=priority,
        source_module=source_module,
        source_type=source_type,
        source_event_key=source_event_key,
        deep_link=deep_link,
        expires_at=expires_at,
        created_at=_now(),
    )
    try:
        with db.begin_nested():
            db.add(notification)
            db.flush()
            moment = _now()
            db.add(
                ParentNotificationDelivery(
                    notification_id=notification.notification_id,
                    school_id=school_id,
                    channel="in_app",
                    status="delivered",
                    attempts=1,
                    delivered_at=moment,
                    last_attempt_at=moment,
                )
            )
            if channel_enabled(db, school_id, parent.parent_id, category, "email", priority):
                recipient = _parent_email(parent, user)
                if recipient:
                    db.add(
                        ParentNotificationDelivery(
                            notification_id=notification.notification_id,
                            school_id=school_id,
                            channel="email",
                            status="queued",
                            attempts=0,
                        )
                    )
    except IntegrityError:
        # Another request won the race to create this exact event.
        return None
    return notification


def _notify_recipients(
    db: Session,
    recipients: list[tuple[Parent, User]],
    *,
    school_id: int,
    student_id: int | None,
    category: str,
    title: str,
    message: str,
    source_module: str,
    source_type: str,
    source_event_key: str,
    priority: str,
    deep_link: str | None,
    expires_at: datetime | None = None,
) -> list[ParentNotification]:
    created: list[ParentNotification] = []
    for parent, user in recipients:
        notification = create_parent_notification(
            db,
            school_id=school_id,
            parent=parent,
            user=user,
            student_id=student_id,
            category=category,
            title=title,
            message=message,
            source_module=source_module,
            source_type=source_type,
            source_event_key=source_event_key,
            priority=priority,
            deep_link=deep_link,
            expires_at=expires_at,
        )
        if notification:
            created.append(notification)
    return created


def notify_parents_for_student(
    db: Session,
    student_id: int,
    *,
    category: str,
    title: str,
    message: str,
    source_module: str,
    source_type: str,
    source_event_key: str,
    priority: str = "normal",
    deep_link: str | None = None,
    expires_at: datetime | None = None,
) -> list[ParentNotification]:
    recipients = parents_for_student(db, student_id)
    if not recipients:
        return []
    school_id = recipients[0][0].school_id
    return _notify_recipients(
        db,
        recipients,
        school_id=school_id,
        student_id=student_id,
        category=category,
        title=title,
        message=message,
        source_module=source_module,
        source_type=source_type,
        source_event_key=source_event_key,
        priority=priority,
        deep_link=deep_link,
        expires_at=expires_at,
    )


def notify_parents_for_parent_ids(
    db: Session,
    school_id: int,
    parent_ids: Iterable[int],
    *,
    category: str,
    title: str,
    message: str,
    source_module: str,
    source_type: str,
    source_event_key: str,
    priority: str = "normal",
    student_id: int | None = None,
    deep_link: str | None = None,
    expires_at: datetime | None = None,
) -> list[ParentNotification]:
    recipients = parents_for_parent_ids(db, school_id, parent_ids)
    return _notify_recipients(
        db,
        recipients,
        school_id=school_id,
        student_id=student_id,
        category=category,
        title=title,
        message=message,
        source_module=source_module,
        source_type=source_type,
        source_event_key=source_event_key,
        priority=priority,
        deep_link=deep_link,
        expires_at=expires_at,
    )


def schedule_deliveries(background_tasks, notifications: Iterable[ParentNotification]) -> None:
    """Attach a draining SMTP background task when the caller exposes one.

    Repository-only callers (including unit tests) still get queued delivery
    rows; they simply do not attempt SMTP in the request. The drain continues
    past the first batch and schedules later retry passes itself.
    """
    if background_tasks is None:
        return
    ids = [item.notification_id for item in notifications if item.notification_id]
    if ids:
        background_tasks.add_task(drain_parent_email_deliveries, ids)


def _normalize_ids(notification_ids: Iterable[int] | None) -> list[int] | None:
    if notification_ids is None:
        return None
    return [int(value) for value in notification_ids]


def _eligible_email_deliveries(db, notification_ids: Iterable[int] | None = None):
    """Queued rows, plus failed rows whose retry delay has elapsed.

    Excluding ineligible failures from the query is what lets a batch loop make
    progress: a recently failed row never keeps showing up in every pass.
    """
    cutoff = _now() - RETRY_MIN_AGE
    query = db.query(ParentNotificationDelivery).filter(
        ParentNotificationDelivery.channel == "email",
        ParentNotificationDelivery.status.in_(["queued", "failed"]),
        ParentNotificationDelivery.attempts < MAX_DELIVERY_ATTEMPTS,
        or_(
            ParentNotificationDelivery.status == "queued",
            and_(
                ParentNotificationDelivery.status == "failed",
                or_(
                    ParentNotificationDelivery.last_attempt_at.is_(None),
                    ParentNotificationDelivery.last_attempt_at <= cutoff,
                ),
            ),
        ),
    )
    ids = _normalize_ids(notification_ids)
    if ids is not None:
        query = query.filter(ParentNotificationDelivery.notification_id.in_(ids or [-1]))
    return query


def process_queued_deliveries(
    notification_ids: Iterable[int] | None = None, limit: int = 50
) -> int:
    """Attempt one batch of eligible queued/stale Email deliveries.

    Runs in its own session so it can be called after the request response has
    been sent. Failures stay visible as Failed delivery rows; the async drain
    owns bounded retries after RETRY_MIN_AGE.
    """
    db = SessionLocal()
    processed = 0
    try:
        rows = (
            _eligible_email_deliveries(db, notification_ids)
            .order_by(ParentNotificationDelivery.last_attempt_at)
            .limit(limit)
            .all()
        )
        for row in rows:
            notification = (
                db.query(ParentNotification)
                .filter(ParentNotification.notification_id == row.notification_id)
                .first()
            )
            if not notification:
                db.delete(row)
                db.commit()
                continue
            school = db.query(School).filter(School.school_id == notification.school_id).first()
            parent = db.query(Parent).filter(Parent.parent_id == notification.parent_id).first()
            user = (
                db.query(User)
                .filter(User.user_id == notification.recipient_user_id)
                .first()
            )
            recipient = _parent_email(parent, user) if parent and user else None
            moment = _now()
            row.attempts += 1
            row.last_attempt_at = moment
            if not recipient or not school:
                row.status = "failed"
                row.failure_reason = "Missing recipient or school"
                db.commit()
                processed += 1
                continue
            ok = send_parent_notification_email(
                school.name,
                notification.title,
                notification.message,
                [recipient],
                db=db,
                school_email=school.primary_email,
                school_phone=school.primary_contact,
                delivery_id=row.delivery_id,
            )
            if ok:
                row.status = "sent"
                row.delivered_at = _now()
                row.failure_reason = None
            else:
                row.status = "failed"
                row.failure_reason = "SMTP delivery failed"
            db.commit()
            processed += 1
    finally:
        db.close()
    return processed


def _retryable_delivery_count(notification_ids: Iterable[int] | None = None) -> int:
    """How many deliveries still have an attempt left (eligible or waiting)."""
    db = SessionLocal()
    try:
        query = db.query(ParentNotificationDelivery).filter(
            ParentNotificationDelivery.channel == "email",
            ParentNotificationDelivery.status.in_(["queued", "failed"]),
            ParentNotificationDelivery.attempts < MAX_DELIVERY_ATTEMPTS,
        )
        ids = _normalize_ids(notification_ids)
        if ids is not None:
            query = query.filter(ParentNotificationDelivery.notification_id.in_(ids or [-1]))
        return query.count()
    finally:
        db.close()


def _next_retry_delay(notification_ids: Iterable[int] | None = None) -> float:
    """Seconds until the earliest waiting failure becomes eligible again."""
    db = SessionLocal()
    try:
        query = db.query(ParentNotificationDelivery.last_attempt_at).filter(
            ParentNotificationDelivery.channel == "email",
            ParentNotificationDelivery.status == "failed",
            ParentNotificationDelivery.attempts < MAX_DELIVERY_ATTEMPTS,
            ParentNotificationDelivery.last_attempt_at.is_not(None),
        )
        ids = _normalize_ids(notification_ids)
        if ids is not None:
            query = query.filter(ParentNotificationDelivery.notification_id.in_(ids or [-1]))
        moments = [row[0] for row in query.all() if row[0] is not None]
        if not moments:
            return RETRY_MIN_AGE.total_seconds()
        return max(0.0, (min(moments) + RETRY_MIN_AGE - _now()).total_seconds())
    finally:
        db.close()


async def drain_parent_email_deliveries(
    notification_ids: Iterable[int] | None = None, batch_size: int = 50
) -> int:
    """Drain every eligible row, then retry waiting failures until bounded out.

    A single background task loops over batches (so a 200-recipient broadcast
    does not stop at 50). When only not-yet-eligible failures remain it sleeps
    until the next retry is due, instead of spinning on rows it cannot send.
    """
    ids = _normalize_ids(notification_ids)
    total = 0
    while True:
        processed = await asyncio.to_thread(process_queued_deliveries, ids, batch_size)
        total += processed
        if processed:
            continue
        if not await asyncio.to_thread(_retryable_delivery_count, ids):
            return total
        await asyncio.sleep(await asyncio.to_thread(_next_retry_delay, ids))
