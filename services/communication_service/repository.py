from datetime import date, datetime
from types import SimpleNamespace
from typing import Sequence

from sqlalchemy import and_, func, inspect, or_
from sqlalchemy.orm import Session

from common.exceptions import NotFoundError, ForbiddenError
from common.dependencies import CurrentUser
from common.authz import is_school_admin
from common import teacher_scope
from common.models import (
    AcademicEvent,
    AcademicYear,
    AnnouncementAcknowledgement,
    Broadcast,
    BroadcastAttachment,
    ClassTeacherAssignment,
    GradeLevel,
    GradeScale,
    Holiday,
    Parent,
    ParentNotification,
    ParentNotificationPreference,
    ParentStudent,
    Route,
    RouteStudent,
    School,
    SchoolClass,
    Staff,
    Student,
    TeacherClassSubject,
    TeacherNotification,
    User,
)
from common.parent_notifications import (
    OPTIONAL_CATEGORIES,
    channel_availability,
    notify_parents_for_parent_ids,
    resolve_parent_user,
)
from common.storage import resolve_upload_path, save_document

# Which broadcast audiences each role may address. Identity (role_name and
# sender_name) is always derived server-side, never accepted from the client.
ALLOWED_BROADCAST_SCOPES = {
    "admin": {"school", "class", "route", "pilot"},
    # Sub-Admin broadcasts with exactly the Admin's reach (school-level parity).
    "subadmin": {"school", "class", "route", "pilot"},
    # Staff run the front office and transport desk, so they may address any
    # audience a school admin can -- including routes and pilots.
    "staff": {"school", "class", "route", "pilot"},
    "teacher": {"school", "class"},
    "pilot": {"school", "route"},
}

# Preference categories are presentation topics; "events" and "fees" have no
# notification event of their own yet but are still configurable in the UI.
OPTIONAL_PREFERENCE_CATEGORIES = (
    "attendance", "transport", "academics", "leave", "announcement",
    "gallery", "events", "fees", "general",
)
DELIVERY_CHANNELS = ("in_app", "email", "sms", "push")
PAGE_SIZE_CAP = 100


def _now() -> datetime:
    return datetime.now()


def _pagination(page: int, page_size: int, total: int) -> dict:
    size = max(1, min(page_size, PAGE_SIZE_CAP))
    return {
        "page": max(1, page),
        "page_size": size,
        "total": total,
        "total_pages": max(1, (total + size - 1) // size),
    }


def _announcement_text(message: str, title: str | None, description: str | None):
    first_line = next((line.strip() for line in message.splitlines() if line.strip()), "")
    return (title or first_line[:200] or "School Announcement"), (description or message)


def _published_filter():
    """Only published, unexpired broadcasts are visible to parents."""
    return and_(
        Broadcast.publication_status == "published",
        or_(Broadcast.expires_at.is_(None), Broadcast.expires_at >= _now()),
    )


def _active_notification_filter():
    """Inbox rows that are still current, independent of their read state."""
    return and_(
        ParentNotification.is_active.is_(True),
        or_(
            ParentNotification.expires_at.is_(None),
            ParentNotification.expires_at >= _now(),
        ),
    )


def _notification_scope_filter(school_id: int, user_id: int, student: Student | None = None):
    """Only this parent's current notifications; child scope also keeps
    school-wide notices, which are not tied to a single student."""
    clauses = [
        ParentNotification.school_id == school_id,
        ParentNotification.recipient_user_id == user_id,
        _active_notification_filter(),
    ]
    if student:
        clauses.append(
            or_(
                ParentNotification.student_id == student.student_id,
                ParentNotification.student_id.is_(None),
            )
        )
    return and_(*clauses)


def _notification_student(db: Session, notification: ParentNotification) -> Student | None:
    if notification.student_id is None:
        return None
    return (
        db.query(Student)
        .filter(
            Student.student_id == notification.student_id,
            Student.school_id == notification.school_id,
        )
        .first()
    )


def _validate_targets(db: Session, school_id: int, data: dict) -> None:
    class_id = data.get("class_id")
    if class_id is not None:
        target_class = (
            db.query(SchoolClass)
            .filter(
                SchoolClass.class_id == class_id,
                SchoolClass.school_id == school_id,
                SchoolClass.is_active.is_(True),
            )
            .first()
        )
        if not target_class:
            raise NotFoundError("Class not found for this school")

    route_id = data.get("route_id")
    if route_id is not None:
        target_route = (
            db.query(Route)
            .filter(
                Route.route_id == route_id,
                Route.school_id == school_id,
                Route.is_active.is_(True),
            )
            .first()
        )
        if not target_route:
            raise NotFoundError("Route not found for this school")

    academic_year_id = data.get("academic_year_id")
    if academic_year_id is not None:
        year = (
            db.query(AcademicYear)
            .filter(
                AcademicYear.year_id == academic_year_id,
                AcademicYear.school_id == school_id,
                AcademicYear.is_active.is_(True),
            )
            .first()
        )
        if not year:
            raise NotFoundError("Academic year not found for this school")

    grade_level_id = data.get("grade_level_id")
    if grade_level_id is not None:
        grade = (
            db.query(GradeLevel)
            .join(GradeScale, GradeScale.scale_id == GradeLevel.scale_id)
            .filter(GradeLevel.level_id == grade_level_id, GradeScale.school_id == school_id)
            .first()
        )
        if not grade:
            raise NotFoundError("Grade level not found for this school")


def create_broadcast(
    db: Session, school_id: int, data: dict, sender_user_id: int | None = None
) -> Broadcast:
    _validate_targets(db, school_id, data)
    payload = dict(data)
    title, description = _announcement_text(
        payload.get("message", ""), payload.get("title"), payload.get("description")
    )
    payload["title"] = title
    payload["description"] = description
    if payload.get("publication_status") == "published" and not payload.get("published_at"):
        payload["published_at"] = _now()

    # Stamped from the authenticated user rather than accepted from the payload,
    # for the same reason sender_name is: the client must not decide who a
    # broadcast belongs to.
    b = Broadcast(school_id=school_id, sender_user_id=sender_user_id, **payload)
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


def _parent_visible_filter(db: Session, school_id: int, parent_id: int):
    """Broadcasts a parent may see: school-wide, their children's classes,
    and the transport routes their children ride.

    Every linked-student subquery is school-scoped so a stale or malformed
    parent_student row can never widen visibility across tenants.
    """
    child_classes = (
        db.query(Student.class_id)
        .join(ParentStudent, ParentStudent.student_id == Student.student_id)
        .filter(
            ParentStudent.parent_id == parent_id,
            Student.school_id == school_id,
            Student.is_active.is_(True),
        )
    )
    child_routes = (
        db.query(RouteStudent.route_id)
        .join(Student, Student.student_id == RouteStudent.student_id)
        .join(ParentStudent, ParentStudent.student_id == Student.student_id)
        .filter(
            ParentStudent.parent_id == parent_id,
            Student.school_id == school_id,
            Student.is_active.is_(True),
        )
    )
    return or_(
        Broadcast.scope == "school",
        and_(Broadcast.scope == "class", Broadcast.class_id.in_(child_classes)),
        and_(Broadcast.scope == "route", Broadcast.route_id.in_(child_routes)),
    )


def _teacher_visible_filter(db: Session, teacher_id: int):
    """Broadcasts a teacher may see: school-wide, the classes they currently
    teach, and the transport routes carrying students from those classes.
    
    Uses teacher_scope functions which properly check valid_from/valid_to dates
    and authoritative class-teacher assignments (not legacy pointers).
    Falls back to legacy class pointer only when no explicit assignment exists.
    """
    # Get classes the teacher is currently assigned to teach (with effective dates)
    taught_class_ids = [
        row.class_id for row in teacher_scope.teaching_assignments(db, teacher_id)
    ]
    
    # Check if class_teacher_assignments table exists before querying
    if inspect(db.connection()).has_table(ClassTeacherAssignment.__tablename__):
        # Use authoritative class-teacher assignments with effective date checks
        class_teacher_class_ids = [
            row.class_id for row in teacher_scope.class_teacher_assignments(db, teacher_id)
        ]
        # Also include legacy classes that have NO explicit assignments at all
        # A superseded legacy pointer must not authorize a former teacher
        legacy_query = (
            db.query(SchoolClass.class_id)
            .filter(
                SchoolClass.class_teacher_staff_id == teacher_id,
                ~SchoolClass.class_id.in_(
                    db.query(ClassTeacherAssignment.class_id)
                    .filter(ClassTeacherAssignment.school_id == SchoolClass.school_id)
                ),
            )
        )
        class_teacher_class_ids.extend(row.class_id for row in legacy_query.all())
    else:
        # Fallback to legacy class pointer when table doesn't exist yet
        class_teacher_class_ids = [
            row.class_id for row in db.query(SchoolClass.class_id)
            .filter(SchoolClass.class_teacher_staff_id == teacher_id)
            .all()
        ]
    
    scoped_classes = taught_class_ids + class_teacher_class_ids
    
    scoped_routes = (
        db.query(RouteStudent.route_id)
        .join(Student, Student.student_id == RouteStudent.student_id)
        .filter(Student.class_id.in_(scoped_classes))
    )
    return or_(
        Broadcast.scope == "school",
        and_(Broadcast.scope == "class", Broadcast.class_id.in_(scoped_classes)),
        and_(Broadcast.scope == "route", Broadcast.route_id.in_(scoped_routes)),
    )


def resolve_sender_identity(db: Session, current_user: CurrentUser) -> tuple[str, str]:
    """Derive the broadcast's (role_name, sender_name) from the authenticated
    user rather than trusting client-supplied values, so a teacher or pilot
    cannot impersonate an admin."""
    role = current_user.role

    def linked_staff() -> Staff | None:
        return (
            db.query(Staff)
            .filter(
                Staff.staff_id == current_user.linked_person_id,
                Staff.is_active.is_(True),
            )
            .first()
        )

    # Teachers, pilots and staff broadcast under their own name, so an account
    # that isn't linked to a live staff row must not be allowed to post.
    if role in ("teacher", "pilot", "staff"):
        if not current_user.linked_person_id:
            raise ForbiddenError(
                f"This {role} account isn't linked to a staff record"
            )
        staff = linked_staff()
        if not staff:
            raise ForbiddenError("Staff record not found")
        return {"teacher": "Teacher", "pilot": "Pilot", "staff": "Staff"}[role], staff.name

    if role == "subadmin":
        # Same linked-staff requirement as a teacher/poster: the sender name
        # must come from the caller's own live staff record.
        if not current_user.linked_person_id:
            raise ForbiddenError(
                "This subadmin account isn't linked to a staff record"
            )
        staff = linked_staff()
        if not staff:
            raise ForbiddenError("Staff record not found")
        return "Sub-Admin", staff.name

    if current_user.linked_person_id:
        staff = linked_staff()
        if staff:
            return "Admin", staff.name
    return "Admin", "Admin"


def list_broadcasts(
    db: Session,
    school_id: int,
    current_user: CurrentUser,
    scope: str | None = None,
    class_id: int | None = None,
    route_id: int | None = None,
) -> list[Broadcast]:
    q = db.query(Broadcast).filter(Broadcast.school_id == school_id, Broadcast.is_active.is_(True))

    role = current_user.role
    if role in ("admin", "subadmin", "staff"):
        # School admins and staff see every broadcast in their school. Staff run
        # the front desk, so they need the whole feed rather than a scoped slice.
        pass
    elif role == "teacher":
        if current_user.linked_person_id is not None:
            q = q.filter(_teacher_visible_filter(db, current_user.linked_person_id))
        else:
            # An unlinked teacher has no assigned classes to scope by — only
            # school-wide announcements are safe to show.
            q = q.filter(Broadcast.scope == "school")
    elif role == "pilot":
        q = q.filter(Broadcast.scope.in_(["school", "route", "pilot"]))
    elif role == "parent":
        # Parents never see drafts, expired or archived announcements.
        q = q.filter(_published_filter())
        if current_user.linked_person_id is not None:
            q = q.filter(_parent_visible_filter(db, school_id, current_user.linked_person_id))
        else:
            # An unlinked parent has no children to scope by — only school-wide
            # announcements are safe to show, never class/route/pilot feeds.
            q = q.filter(Broadcast.scope == "school")

    if scope:
        q = q.filter(Broadcast.scope == scope)
    if class_id:
        q = q.filter(Broadcast.class_id == class_id)
    if route_id:
        q = q.filter(Broadcast.route_id == route_id)
    return q.order_by(Broadcast.created_at.desc()).all()


def add_broadcast_attachment_views(
    db: Session, broadcasts: list[Broadcast], current_user: CurrentUser
) -> list[Broadcast]:
    """Attach authorized download URLs to broadcast response rows in one query."""
    if not broadcasts:
        return broadcasts
    ids = [row.broadcast_id for row in broadcasts]
    attachments = (
        db.query(BroadcastAttachment)
        .filter(
            BroadcastAttachment.broadcast_id.in_(ids),
            BroadcastAttachment.is_active.is_(True),
        )
        .order_by(BroadcastAttachment.attachment_id)
        .all()
    )
    by_broadcast: dict[int, list[dict]] = {broadcast_id: [] for broadcast_id in ids}
    for item in attachments:
        if current_user.role == "pilot":
            continue
        download_url = (
            f"/api/v1/parent/announcements/{item.broadcast_id}/attachments/{item.attachment_id}"
            if current_user.role == "parent"
            else f"/api/v1/broadcasts/{item.broadcast_id}/attachments/{item.attachment_id}"
        )
        by_broadcast[item.broadcast_id].append({
            "attachment_id": item.attachment_id,
            "original_name": item.original_name,
            "content_type": item.content_type,
            "size_bytes": item.size_bytes,
            "download_url": download_url,
        })
    for row in broadcasts:
        row.attachments = by_broadcast[row.broadcast_id]
    return broadcasts


def update_broadcast(
    db: Session,
    school_id: int,
    broadcast_id: int,
    data: dict,
    current_user: CurrentUser,
) -> Broadcast:
    # Lock the row to prevent concurrent publish/delete race conditions
    broadcast = (
        db.query(Broadcast)
        .filter(
            Broadcast.broadcast_id == broadcast_id,
            Broadcast.school_id == school_id,
            Broadcast.is_active.is_(True),
        )
        .with_for_update()
        .first()
    )
    if not broadcast:
        raise NotFoundError("Broadcast not found")
    # An admin may correct anyone's typo; everyone else -- staff included -- may
    # only rewrite a broadcast they posted themselves. Authorship is the user id
    # recorded at creation, never the display name, because two staff can share
    # the same derived label.
    if not is_school_admin(current_user.role) and broadcast.sender_user_id != current_user.user_id:
        raise ForbiddenError("You can only edit broadcasts you posted")
    if current_user.role == "teacher":
        _require_teacher_draft_access(db, school_id, broadcast, current_user)

    payload = {key: value for key, value in data.items() if value is not None}
    _validate_targets(db, school_id, payload)
    if "message" in payload:
        payload["title"], payload["description"] = _announcement_text(
            payload["message"], payload.get("title"), payload.get("description")
        )
    if payload.get("publication_status") == "published" and not payload.get("published_at"):
        payload["published_at"] = _now()
    for key, value in payload.items():
        setattr(broadcast, key, value)
    db.commit()
    db.refresh(broadcast)
    return broadcast


def update_broadcast_message(
    db: Session,
    school_id: int,
    broadcast_id: int,
    message: str,
    created_at: datetime | None,
    current_user: CurrentUser,
) -> Broadcast:
    """Legacy helper kept for existing callers and tests."""
    data = {"message": message}
    if created_at is not None:
        data["created_at"] = created_at
    return update_broadcast(db, school_id, broadcast_id, data, current_user)


def delete_broadcast(
    db: Session, school_id: int, broadcast_id: int, current_user: CurrentUser
) -> Broadcast:
    """Soft-delete a broadcast after checking tenant and authorship."""
    # Lock the row to prevent concurrent publish/delete race conditions
    broadcast = (
        db.query(Broadcast)
        .filter(
            Broadcast.broadcast_id == broadcast_id,
            Broadcast.school_id == school_id,
            Broadcast.is_active.is_(True),
        )
        .with_for_update()
        .first()
    )
    if not broadcast:
        raise NotFoundError("Broadcast not found")
    if not is_school_admin(current_user.role) and broadcast.sender_user_id != current_user.user_id:
        raise ForbiddenError("You can only delete broadcasts you posted")
    if current_user.role == "teacher":
        _require_teacher_draft_access(db, school_id, broadcast, current_user)
    broadcast.is_active = False
    db.commit()
    db.refresh(broadcast)
    return broadcast


def _require_teacher_draft_access(
    db: Session, school_id: int, broadcast: Broadcast, current_user: CurrentUser
) -> None:
    """Teachers may manage only their own drafts and only while the audience
    remains within their current responsibilities and grants.
    """
    if broadcast.publication_status != "draft":
        raise ForbiddenError("Teachers can only manage their own draft broadcasts")
    actor = teacher_scope.require_teacher_actor(current_user)
    if broadcast.scope == "school":
        allowed = teacher_scope.has_permission(db, actor, school_id, "school_broadcast")
    elif broadcast.scope == "class":
        _validate_targets(db, school_id, {"class_id": broadcast.class_id})
        allowed = teacher_scope.can_monitor_class(
            db, actor, broadcast.class_id, school_id=school_id
        )
    else:
        allowed = False
    if not allowed:
        raise ForbiddenError("You no longer have permission for this broadcast audience")


# ---------------------------------------------------------------------------
# Parent Communication API
# ---------------------------------------------------------------------------


def _parent_context(db: Session, current_user: CurrentUser) -> tuple[Parent, User]:
    return resolve_parent_user(
        db, current_user.user_id, current_user.school_id, current_user.linked_person_id
    )


def _linked_student(db: Session, school_id: int, parent: Parent, student_id: int) -> Student:
    student = (
        db.query(Student)
        .filter(Student.student_id == student_id, Student.school_id == school_id)
        .first()
    )
    if not student:
        raise NotFoundError("Child not found for this school")
    link = (
        db.query(ParentStudent)
        .filter(
            ParentStudent.parent_id == parent.parent_id,
            ParentStudent.student_id == student_id,
        )
        .first()
    )
    if not link:
        raise ForbiddenError("This child is not linked to your account")
    return student


def _child_visible_filter(db: Session, student: Student):
    child_routes = (
        db.query(RouteStudent.route_id)
        .join(Student, Student.student_id == RouteStudent.student_id)
        .filter(
            RouteStudent.student_id == student.student_id,
            Student.school_id == student.school_id,
        )
    )
    return or_(
        Broadcast.scope == "school",
        and_(Broadcast.scope == "class", Broadcast.class_id == student.class_id),
        and_(Broadcast.scope == "route", Broadcast.route_id.in_(child_routes)),
    )


def _visible_announcements_query(
    db: Session, school_id: int, parent: Parent, student: Student | None = None
):
    query = (
        db.query(Broadcast)
        .filter(
            Broadcast.school_id == school_id,
            Broadcast.is_active.is_(True),
            _published_filter(),
            _parent_visible_filter(db, school_id, parent.parent_id),
        )
    )
    if student:
        query = query.filter(_child_visible_filter(db, student))
    return query


def _attachment_views(broadcast_id: int, attachments: list[BroadcastAttachment]) -> list[dict]:
    return [
        {
            "attachment_id": item.attachment_id,
            "original_name": item.original_name,
            "content_type": item.content_type,
            "size_bytes": item.size_bytes,
            "download_url": (
                f"/api/v1/parent/announcements/{broadcast_id}/attachments/{item.attachment_id}"
            ),
        }
        for item in attachments
    ]


def _announcement_view(
    db: Session,
    broadcast: Broadcast,
    parent: Parent,
    student: Student | None = None,
) -> dict:
    attachments = (
        db.query(BroadcastAttachment)
        .filter(
            BroadcastAttachment.broadcast_id == broadcast.broadcast_id,
            BroadcastAttachment.is_active.is_(True),
        )
        .all()
    )
    ack = (
        db.query(AnnouncementAcknowledgement)
        .filter(
            AnnouncementAcknowledgement.broadcast_id == broadcast.broadcast_id,
            AnnouncementAcknowledgement.parent_id == parent.parent_id,
        )
        .first()
    )
    return {
        "broadcast_id": broadcast.broadcast_id,
        "title": broadcast.title or (broadcast.message.splitlines() or ["School Announcement"])[0][:200],
        "description": broadcast.description or broadcast.message,
        "category": broadcast.category or "general",
        "priority": broadcast.priority or "normal",
        "publisher": " ".join(
            part for part in (broadcast.role_name, broadcast.sender_name) if part
        ) or "School",
        "published_at": broadcast.published_at or broadcast.created_at,
        "expires_at": broadcast.expires_at,
        "scope": broadcast.scope,
        "class_id": broadcast.class_id,
        "route_id": broadcast.route_id,
        "student_id": student.student_id if student else None,
        "child_name": student.name if student else None,
        "attachment_indicator": bool(attachments),
        "acknowledgement_required": bool(broadcast.acknowledgement_required),
        "acknowledged_at": ack.acknowledged_at if ack else None,
        "attachments": _attachment_views(broadcast.broadcast_id, attachments),
    }


def _announcement_read_ids(
    db: Session, rows: list[Broadcast], parent: Parent, user_id: int
) -> tuple[set[int], set[int]]:
    """Batch-load read state for candidate rows (acknowledged, notification-read).

    Both publish and update broadcast event keys count as notification reads.
    Keeps read filtering correct without one query per announcement before the
    page is selected.
    """
    ids = [row.broadcast_id for row in rows]
    if not ids:
        return set(), set()
    acknowledged = {
        row[0]
        for row in db.query(AnnouncementAcknowledgement.broadcast_id)
        .filter(
            AnnouncementAcknowledgement.broadcast_id.in_(ids),
            AnnouncementAcknowledgement.parent_id == parent.parent_id,
        )
        .all()
    }
    published_keys = {f"broadcast:{broadcast_id}:published" for broadcast_id in ids}
    key_filters = [ParentNotification.source_event_key.in_(published_keys)]
    key_filters.extend(
        ParentNotification.source_event_key.startswith(
            f"broadcast:{broadcast_id}:updated:"
        )
        for broadcast_id in ids
    )
    notification_read = {
        int(row[0].split(":")[1])
        for row in db.query(ParentNotification.source_event_key)
        .filter(
            ParentNotification.recipient_user_id == user_id,
            ParentNotification.source_type == "broadcast",
            or_(*key_filters),
            ParentNotification.read_at.is_not(None),
        )
        .all()
        if row[0].split(":")[1].isdigit()
    }
    return acknowledged, notification_read


def list_parent_announcements(
    db: Session,
    school_id: int,
    current_user: CurrentUser,
    *,
    student_id: int | None = None,
    search: str | None = None,
    category: str | None = None,
    priority: str | Sequence[str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    academic_year_id: int | None = None,
    grade_level_id: int | None = None,
    read_status: str | None = None,
    sort: str = "newest",
    page: int = 1,
    page_size: int = 10,
    fetch_all: bool = False,
) -> dict:
    parent, user = _parent_context(db, current_user)
    student = _linked_student(db, school_id, parent, student_id) if student_id is not None else None
    query = _visible_announcements_query(db, school_id, parent, student)

    if category:
        query = query.filter(Broadcast.category == category)
    if priority:
        values = [priority] if isinstance(priority, str) else list(priority)
        query = query.filter(Broadcast.priority.in_(values))
    if academic_year_id:
        query = query.filter(Broadcast.academic_year_id == academic_year_id)
    if grade_level_id:
        query = query.filter(Broadcast.grade_level_id == grade_level_id)
    if date_from:
        query = query.filter(Broadcast.published_at >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        query = query.filter(Broadcast.published_at <= datetime.combine(date_to, datetime.max.time()))

    rows = query.all()
    needle = (search or "").strip().lower()
    if needle:
        rows = [
            row for row in rows
            if needle in " ".join(
                [row.title or "", row.description or "", row.message or ""]
            ).lower()
        ]

    if read_status in ("read", "unread"):
        acknowledged, notification_read = _announcement_read_ids(db, rows, parent, user.user_id)
        want_read = read_status == "read"
        rows = [
            row for row in rows
            if (
                row.broadcast_id in acknowledged
                if row.acknowledgement_required
                else row.broadcast_id in notification_read
            ) == want_read
        ]

    # Filter, read-check and sort the full candidate set first. Only the
    # requested page gets the per-row attachment/acknowledgement lookups.
    rows.sort(
        key=lambda row: row.published_at or row.created_at or datetime.min,
        reverse=sort != "oldest",
    )
    pagination = _pagination(page, page_size, len(rows))
    start = (pagination["page"] - 1) * pagination["page_size"]
    page_rows = rows if fetch_all else rows[start:start + pagination["page_size"]]
    return {
        **pagination,
        "items": [_announcement_view(db, row, parent, student) for row in page_rows],
    }


def get_parent_announcement(
    db: Session, school_id: int, broadcast_id: int, current_user: CurrentUser,
    *, student_id: int | None = None,
) -> dict:
    parent, _ = _parent_context(db, current_user)
    student = _linked_student(db, school_id, parent, student_id) if student_id is not None else None
    broadcast = _visible_announcements_query(db, school_id, parent, student).filter(
        Broadcast.broadcast_id == broadcast_id
    ).first()
    if not broadcast:
        raise NotFoundError("Announcement not found")
    return _announcement_view(db, broadcast, parent, student)


def announcement_recipient_parent_ids(db: Session, broadcast: Broadcast) -> list[int]:
    """Parents whose children match this broadcast's audience.

    Only audiences a parent can actually open are notified: school/class/route.
    Pilot-scope posts are deliberately excluded from parent notifications.
    """
    if broadcast.scope == "pilot":
        return []
    query = (
        db.query(ParentStudent.parent_id)
        .join(Student, Student.student_id == ParentStudent.student_id)
        .join(Parent, Parent.parent_id == ParentStudent.parent_id)
        .filter(Parent.school_id == broadcast.school_id, Parent.is_active.is_(True))
    )
    if broadcast.scope == "class":
        query = query.filter(Student.class_id == broadcast.class_id)
    elif broadcast.scope == "route" and broadcast.route_id:
        # Both predicates stay inside the correlated EXISTS. Adding RouteStudent
        # to the outer query lets SQLAlchemy correlate it away and breaks the
        # statement; it would also match a parent on the wrong route.
        routed = (
            db.query(RouteStudent.route_id)
            .filter(
                RouteStudent.student_id == Student.student_id,
                RouteStudent.route_id == broadcast.route_id,
            )
            .exists()
        )
        query = query.filter(routed)
    return list(dict.fromkeys(row[0] for row in query.all()))


def _notifiable_broadcast(broadcast: Broadcast) -> bool:
    # Draft/expired/archived content must never be pushed into parent inboxes;
    # the draft is stored as submitted, so the priority check alone is unsafe.
    return (
        broadcast.publication_status == "published"
        and broadcast.priority in ("important", "urgent")
        and (broadcast.expires_at is None or broadcast.expires_at >= _now())
    )


def notify_announcement_published(db: Session, broadcast: Broadcast) -> list:
    if not _notifiable_broadcast(broadcast):
        return []
    parent_ids = announcement_recipient_parent_ids(db, broadcast)
    return notify_parents_for_parent_ids(
        db,
        broadcast.school_id,
        parent_ids,
        category="announcement",
        title=broadcast.title or "School Announcement",
        message=broadcast.description or broadcast.message,
        source_module="communication",
        source_type="broadcast",
        source_event_key=f"broadcast:{broadcast.broadcast_id}:published",
        priority=broadcast.priority,
        deep_link=f"/parent/communication/announcements?announcement={broadcast.broadcast_id}",
    )


def notify_announcement_updated(db: Session, broadcast: Broadcast) -> list:
    # Minor wording edits are deliberately silent; only a priority escalation
    # or a draft becoming published generates a parent notification. Unpublished
    # states never generate notifications, including on edit.
    if not _notifiable_broadcast(broadcast):
        return []
    parent_ids = announcement_recipient_parent_ids(db, broadcast)
    return notify_parents_for_parent_ids(
        db,
        broadcast.school_id,
        parent_ids,
        category="announcement",
        title=broadcast.title or "School Announcement",
        message=broadcast.description or broadcast.message,
        source_module="communication",
        source_type="broadcast",
        source_event_key=(
            f"broadcast:{broadcast.broadcast_id}:updated:"
            f"{broadcast.priority}:{broadcast.publication_status}"
        ),
        priority=broadcast.priority,
        deep_link=f"/parent/communication/announcements?announcement={broadcast.broadcast_id}",
    )


def acknowledge_announcement(
    db: Session, school_id: int, broadcast_id: int, current_user: CurrentUser,
    *, student_id: int | None = None,
) -> dict:
    parent, user = _parent_context(db, current_user)
    student = _linked_student(db, school_id, parent, student_id) if student_id is not None else None
    broadcast = _visible_announcements_query(db, school_id, parent, student).filter(
        Broadcast.broadcast_id == broadcast_id
    ).first()
    if not broadcast:
        raise NotFoundError("Announcement not found")
    if not broadcast.acknowledgement_required:
        raise ForbiddenError("This announcement does not require acknowledgement")

    existing = (
        db.query(AnnouncementAcknowledgement)
        .filter(
            AnnouncementAcknowledgement.broadcast_id == broadcast_id,
            AnnouncementAcknowledgement.parent_id == parent.parent_id,
        )
        .first()
    )
    if existing:
        return {
            "broadcast_id": broadcast_id,
            "acknowledged_at": existing.acknowledged_at,
            "already_acknowledged": True,
        }

    record = AnnouncementAcknowledgement(
        broadcast_id=broadcast_id,
        parent_id=parent.parent_id,
        school_id=school_id,
        user_id=user.user_id,
        acknowledged_at=_now(),
    )
    try:
        with db.begin_nested():
            db.add(record)
            db.flush()
    except Exception:
        existing = (
            db.query(AnnouncementAcknowledgement)
            .filter(
                AnnouncementAcknowledgement.broadcast_id == broadcast_id,
                AnnouncementAcknowledgement.parent_id == parent.parent_id,
            )
            .first()
        )
        if existing:
            return {
                "broadcast_id": broadcast_id,
                "acknowledged_at": existing.acknowledged_at,
                "already_acknowledged": True,
            }
        raise
    db.commit()
    return {
        "broadcast_id": broadcast_id,
        "acknowledged_at": record.acknowledged_at,
        "already_acknowledged": False,
    }


def add_broadcast_attachment(
    db: Session,
    school_id: int,
    school_name: str,
    broadcast_id: int,
    current_user: CurrentUser,
    file_name: str,
    content_type: str,
    file_bytes: bytes,
) -> BroadcastAttachment:
    broadcast = (
        db.query(Broadcast)
        .filter(
            Broadcast.broadcast_id == broadcast_id,
            Broadcast.school_id == school_id,
            Broadcast.is_active.is_(True),
        )
        .first()
    )
    if not broadcast:
        raise NotFoundError("Broadcast not found")
    if not is_school_admin(current_user.role) and broadcast.sender_user_id != current_user.user_id:
        raise ForbiddenError("You can only attach files to broadcasts you posted")
    if current_user.role == "teacher":
        _require_teacher_draft_access(db, school_id, broadcast, current_user)
    try:
        storage_key = save_document(file_bytes, content_type, school_id, school_name, file_name)
    except ValueError as exc:
        raise ForbiddenError(str(exc)) from exc
    attachment = BroadcastAttachment(
        broadcast_id=broadcast_id,
        school_id=school_id,
        original_name=file_name,
        storage_key=storage_key,
        content_type=content_type,
        size_bytes=len(file_bytes),
        uploaded_by=current_user.user_id,
    )
    db.add(attachment)
    db.commit()
    db.refresh(attachment)
    return attachment


def broadcast_attachment_path(
    db: Session, school_id: int, broadcast_id: int, attachment_id: int,
    current_user: CurrentUser,
):
    if current_user.role == "teacher":
        actor = teacher_scope.require_teacher_actor(current_user)
        visible = _teacher_visible_filter(db, actor)
    else:
        visible = True
    broadcast = (
        db.query(Broadcast)
        .filter(
            Broadcast.broadcast_id == broadcast_id,
            Broadcast.school_id == school_id,
            Broadcast.is_active.is_(True),
            visible,
        )
        .first()
    )
    if not broadcast:
        raise NotFoundError("Broadcast not found")
    attachment = (
        db.query(BroadcastAttachment)
        .filter(
            BroadcastAttachment.attachment_id == attachment_id,
            BroadcastAttachment.broadcast_id == broadcast_id,
            BroadcastAttachment.school_id == school_id,
            BroadcastAttachment.is_active.is_(True),
        )
        .first()
    )
    if not attachment:
        raise NotFoundError("Attachment not found")
    school = db.query(School).filter(School.school_id == school_id).first()
    if not school:
        raise NotFoundError("School not found")
    return resolve_upload_path(attachment.storage_key, school_id, school.name, "documents"), attachment.original_name


def parent_attachment_path(
    db: Session, school_id: int, broadcast_id: int, attachment_id: int,
    current_user: CurrentUser, *, student_id: int | None = None,
):
    parent, _ = _parent_context(db, current_user)
    student = _linked_student(db, school_id, parent, student_id) if student_id is not None else None
    broadcast = _visible_announcements_query(db, school_id, parent, student).filter(
        Broadcast.broadcast_id == broadcast_id
    ).first()
    if not broadcast:
        raise NotFoundError("Announcement not found")
    attachment = (
        db.query(BroadcastAttachment)
        .filter(
            BroadcastAttachment.attachment_id == attachment_id,
            BroadcastAttachment.broadcast_id == broadcast_id,
            BroadcastAttachment.school_id == school_id,
            BroadcastAttachment.is_active.is_(True),
        )
        .first()
    )
    if not attachment:
        raise NotFoundError("Attachment not found")
    school_row = db.query(School).filter(School.school_id == school_id).first()
    if not school_row:
        raise NotFoundError("School not found")
    return resolve_upload_path(
        attachment.storage_key, school_id, school_row.name, "documents"
    ), attachment.original_name


def _notification_view(db: Session, notification: ParentNotification, student: Student | None = None) -> dict:
    return {
        "notification_id": notification.notification_id,
        "category": notification.category,
        "title": notification.title,
        "message": notification.message,
        "priority": notification.priority,
        "source_module": notification.source_module,
        "source_type": notification.source_type,
        "student_id": notification.student_id,
        "child_name": student.name if student else None,
        "created_at": notification.created_at,
        "read_at": notification.read_at,
        "deep_link": notification.deep_link,
    }


def list_parent_notifications(
    db: Session,
    school_id: int,
    current_user: CurrentUser,
    *,
    student_id: int | None = None,
    category: str | None = None,
    priority: str | Sequence[str] | None = None,
    read_status: str | None = None,
    search: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    sort: str = "newest",
    page: int = 1,
    page_size: int = 10,
    fetch_all: bool = False,
) -> dict:
    parent, user = _parent_context(db, current_user)
    student = _linked_student(db, school_id, parent, student_id) if student_id is not None else None
    query = db.query(ParentNotification).filter(
        _notification_scope_filter(school_id, user.user_id, student)
    )
    if category:
        query = query.filter(ParentNotification.category == category)
    if priority:
        values = [priority] if isinstance(priority, str) else list(priority)
        query = query.filter(ParentNotification.priority.in_(values))
    if read_status == "read":
        query = query.filter(ParentNotification.read_at.is_not(None))
    elif read_status == "unread":
        query = query.filter(ParentNotification.read_at.is_(None))
    if date_from:
        query = query.filter(ParentNotification.created_at >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        query = query.filter(ParentNotification.created_at <= datetime.combine(date_to, datetime.max.time()))
    needle = (search or "").strip().lower()
    if needle:
        query = query.filter(
            or_(
                ParentNotification.title.ilike(f"%{needle}%"),
                ParentNotification.message.ilike(f"%{needle}%"),
            )
        )
    rows = query.all()
    children = {
        item.student_id: item
        for item in db.query(Student).filter(
            Student.student_id.in_([row.student_id for row in rows if row.student_id is not None])
        ).all()
    } if rows else {}
    views = [_notification_view(db, row, children.get(row.student_id)) for row in rows]
    views.sort(key=lambda item: item["created_at"] or datetime.min, reverse=sort != "oldest")
    pagination = _pagination(page, page_size, len(views))
    start = (pagination["page"] - 1) * pagination["page_size"]
    return {
        **pagination,
        "items": views if fetch_all else views[start:start + pagination["page_size"]],
    }


def get_parent_notification(
    db: Session, school_id: int, notification_id: int, current_user: CurrentUser,
    *, student_id: int | None = None,
) -> dict:
    parent, user = _parent_context(db, current_user)
    student = _linked_student(db, school_id, parent, student_id) if student_id is not None else None
    notification = (
        db.query(ParentNotification)
        .filter(
            ParentNotification.notification_id == notification_id,
            _notification_scope_filter(school_id, user.user_id, student),
        )
        .first()
    )
    if not notification:
        raise NotFoundError("Notification not found")
    if student and notification.student_id not in (None, student.student_id):
        raise NotFoundError("Notification not found")
    return _notification_view(db, notification, _notification_student(db, notification))


def _get_owned_notification(db, school_id, notification_id, user_id) -> ParentNotification:
    notification = (
        db.query(ParentNotification)
        .filter(
            ParentNotification.notification_id == notification_id,
            _notification_scope_filter(school_id, user_id),
        )
        .first()
    )
    if not notification:
        raise NotFoundError("Notification not found")
    return notification


def set_notification_read(
    db: Session, school_id: int, notification_id: int, current_user: CurrentUser, *, read: bool
) -> dict:
    _, user = _parent_context(db, current_user)
    notification = _get_owned_notification(db, school_id, notification_id, user.user_id)
    notification.read_at = _now() if read else None
    db.commit()
    db.refresh(notification)
    return _notification_view(db, notification, _notification_student(db, notification))


def mark_all_notifications_read(
    db: Session, school_id: int, current_user: CurrentUser,
    *, student_id: int | None = None,
) -> dict:
    parent, user = _parent_context(db, current_user)
    student = _linked_student(db, school_id, parent, student_id) if student_id is not None else None
    updated = (
        db.query(ParentNotification)
        .filter(
            _notification_scope_filter(school_id, user.user_id, student),
            ParentNotification.read_at.is_(None),
        )
        .update({"read_at": _now()}, synchronize_session=False)
    )
    db.commit()
    return {"updated": updated}


def unread_notification_count(
    db: Session, school_id: int, current_user: CurrentUser,
    *, student_id: int | None = None,
) -> int:
    parent, user = _parent_context(db, current_user)
    student = _linked_student(db, school_id, parent, student_id) if student_id is not None else None
    return (
        db.query(ParentNotification)
        .filter(
            _notification_scope_filter(school_id, user.user_id, student),
            ParentNotification.read_at.is_(None),
        )
        .count()
    )


# ---- Teacher-owned notification inbox ---------------------------------------
# Unlike parent notifications there is no child scope and no client-supplied
# recipient: the JWT user id is the only ownership key.


def _teacher_notification_scope(db: Session, school_id: int, user_id: int):
    return db.query(TeacherNotification).filter(
        TeacherNotification.school_id == school_id,
        TeacherNotification.recipient_user_id == user_id,
        TeacherNotification.is_active.is_(True),
    )


def _teacher_notification_view(row: TeacherNotification) -> dict:
    return {
        "notification_id": row.notification_id,
        "category": row.category,
        "title": row.title,
        "message": row.message,
        "priority": row.priority,
        "source_module": row.source_module,
        "source_type": row.source_type,
        "source_event_key": row.source_event_key,
        "created_at": row.created_at,
        "read_at": row.read_at,
        "deep_link": row.deep_link,
    }


def _get_owned_teacher_notification(db, school_id, notification_id, user_id):
    row = _teacher_notification_scope(db, school_id, user_id).filter(
        TeacherNotification.notification_id == notification_id
    ).first()
    if row is None:
        raise NotFoundError("Notification not found")
    return row


def list_teacher_notifications(
    db: Session,
    school_id: int,
    user_id: int,
    *,
    category: str | None = None,
    priority: str | None = None,
    read_status: str | None = None,
    search: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    sort: str = "newest",
    page: int = 1,
    page_size: int = 10,
) -> dict:
    query = _teacher_notification_scope(db, school_id, user_id)
    if category:
        query = query.filter(TeacherNotification.category == category)
    if priority:
        query = query.filter(TeacherNotification.priority == priority)
    if read_status == "read":
        query = query.filter(TeacherNotification.read_at.is_not(None))
    elif read_status == "unread":
        query = query.filter(TeacherNotification.read_at.is_(None))
    if date_from:
        query = query.filter(
            TeacherNotification.created_at >= datetime.combine(date_from, datetime.min.time())
        )
    if date_to:
        query = query.filter(
            TeacherNotification.created_at <= datetime.combine(date_to, datetime.max.time())
        )
    needle = (search or "").strip().lower()
    if needle:
        query = query.filter(
            or_(
                TeacherNotification.title.ilike(f"%{needle}%"),
                TeacherNotification.message.ilike(f"%{needle}%"),
            )
        )
    total = query.order_by(None).with_entities(func.count()).scalar() or 0
    pagination = _pagination(page, page_size, total)
    start = (pagination["page"] - 1) * pagination["page_size"]
    descending = sort != "oldest"
    created_at = (
        TeacherNotification.created_at.desc()
        if descending else TeacherNotification.created_at.asc()
    )
    notification_id = (
        TeacherNotification.notification_id.desc()
        if descending else TeacherNotification.notification_id.asc()
    )
    rows = (
        query.order_by(created_at, notification_id)
        .offset(start)
        .limit(pagination["page_size"])
        .all()
    )
    return {
        **pagination,
        "items": [_teacher_notification_view(row) for row in rows],
    }


def get_teacher_notification(db: Session, school_id: int, notification_id: int, user_id: int) -> dict:
    return _teacher_notification_view(
        _get_owned_teacher_notification(db, school_id, notification_id, user_id)
    )


def set_teacher_notification_read(
    db: Session, school_id: int, notification_id: int, user_id: int, *, read: bool
) -> dict:
    row = _get_owned_teacher_notification(db, school_id, notification_id, user_id)
    row.read_at = _now() if read else None
    db.commit()
    db.refresh(row)
    return _teacher_notification_view(row)


def mark_all_teacher_notifications_read(
    db: Session, school_id: int, user_id: int
) -> dict:
    updated = _teacher_notification_scope(db, school_id, user_id).filter(
        TeacherNotification.read_at.is_(None),
    ).update({"read_at": _now()}, synchronize_session=False)
    db.commit()
    return {"updated": updated}


def unread_teacher_notification_count(db: Session, school_id: int, user_id: int) -> int:
    return _teacher_notification_scope(db, school_id, user_id).filter(
        TeacherNotification.read_at.is_(None)
    ).count()


def communication_feed(
    db: Session,
    school_id: int,
    current_user: CurrentUser,
    *,
    student_id: int | None = None,
    search: str | None = None,
    category: str | None = None,
    item_type: str | None = None,
    priority: str | None = None,
    important_only: bool = False,
    date_from: date | None = None,
    date_to: date | None = None,
    read_status: str | None = None,
    sort: str = "newest",
    page: int = 1,
    page_size: int = 10,
) -> dict:
    # "Important" covers both important and urgent records. Filtering is done
    # in the query so pagination totals stay correct for every tab.
    priority_filter: str | tuple[str, ...] | None = (
        ("important", "urgent") if important_only else priority
    )
    parent, user = _parent_context(db, current_user)
    items: list[dict] = []
    if item_type in (None, "announcement"):
        announcements = list_parent_announcements(
            db, school_id, current_user, student_id=student_id, search=search,
            category=category, priority=priority_filter, date_from=date_from, date_to=date_to,
            read_status=read_status, sort=sort, fetch_all=True,
        )["items"]
        acknowledged, notification_read = _announcement_read_ids(
            db,
            [SimpleNamespace(broadcast_id=item["broadcast_id"]) for item in announcements],
            parent,
            user.user_id,
        )
        for item in announcements:
            read = (
                item["broadcast_id"] in acknowledged
                if item["acknowledgement_required"]
                else item["broadcast_id"] in notification_read
            )
            items.append({
                "id": item["broadcast_id"],
                "type": "announcement",
                "category": item["category"],
                "priority": item["priority"],
                "title": item["title"],
                "description": item["description"],
                "sender": item["publisher"],
                "created_at": item["published_at"],
                "student_id": item["student_id"],
                "child_name": item["child_name"],
                "read": read,
                "attachment_indicator": item["attachment_indicator"],
                "acknowledgement_required": item["acknowledgement_required"],
                "acknowledged": item["acknowledged_at"] is not None,
                "deep_link": f"/parent/communication/announcements?announcement={item['broadcast_id']}",
            })
    if item_type in (None, "notification"):
        notifications = list_parent_notifications(
            db, school_id, current_user, student_id=student_id, search=search,
            category=category, priority=priority_filter, date_from=date_from, date_to=date_to,
            read_status=read_status, sort=sort, fetch_all=True,
        )["items"]
        for item in notifications:
            items.append({
                "id": item["notification_id"],
                "type": "notification",
                "category": item["category"],
                "priority": item["priority"],
                "title": item["title"],
                "description": item["message"],
                "sender": item["source_module"],
                "created_at": item["created_at"],
                "student_id": item["student_id"],
                "child_name": item["child_name"],
                "read": item["read_at"] is not None,
                "attachment_indicator": False,
                "acknowledgement_required": False,
                "acknowledged": False,
                "deep_link": item["deep_link"],
            })
    items.sort(key=lambda item: item["created_at"] or datetime.min, reverse=sort != "oldest")
    pagination = _pagination(page, page_size, len(items))
    start = (pagination["page"] - 1) * pagination["page_size"]
    return {**pagination, "items": items[start:start + pagination["page_size"]]}


def upcoming_events(
    db: Session, school_id: int, current_user: CurrentUser,
    *, student_id: int | None = None, limit: int = 10,
) -> list[dict]:
    parent, _ = _parent_context(db, current_user)
    student = _linked_student(db, school_id, parent, student_id) if student_id is not None else None
    today = date.today()
    events: list[dict] = []
    academic = (
        db.query(AcademicEvent)
        .filter(
            AcademicEvent.school_id == school_id,
            AcademicEvent.is_active.is_(True),
            AcademicEvent.end_date >= today,
        )
        .all()
    )
    for row in academic:
        applicable = row.applicable_class_ids or []
        if student and applicable and student.class_id not in applicable:
            continue
        events.append({
            "id": row.event_id,
            "title": row.title,
            "description": row.description,
            "event_type": row.event_type,
            "start_date": row.start_date,
            "end_date": row.end_date,
            "source": "academic_event",
        })
    holidays = (
        db.query(Holiday)
        .filter(Holiday.school_id == school_id, Holiday.holiday_date >= today)
        .all()
    )
    for row in holidays:
        events.append({
            "id": row.holiday_id,
            "title": row.occasion,
            "description": row.description or row.category,
            "event_type": "holiday",
            "start_date": row.holiday_date,
            "end_date": row.holiday_date,
            "source": "holiday",
        })
    events.sort(key=lambda item: item["start_date"])
    return events[:limit]


def communication_summary(
    db: Session, school_id: int, current_user: CurrentUser,
    *, student_id: int | None = None,
) -> dict:
    parent, user = _parent_context(db, current_user)
    student = _linked_student(db, school_id, parent, student_id) if student_id is not None else None
    announcements = _visible_announcements_query(db, school_id, parent, student)
    total_announcements = announcements.count()
    important_announcements = announcements.filter(
        Broadcast.priority.in_(["important", "urgent"])
    ).count()
    notification_scope = _notification_scope_filter(school_id, user.user_id, student)
    unread = (
        db.query(ParentNotification)
        .filter(notification_scope, ParentNotification.read_at.is_(None))
        .count()
    )
    important_notifications = (
        db.query(ParentNotification)
        .filter(
            notification_scope,
            ParentNotification.priority.in_(["important", "urgent"]),
        )
        .count()
    )
    return {
        "total_announcements": total_announcements,
        "unread_notifications": unread,
        "important_updates": important_announcements + important_notifications,
        "upcoming_events": len(upcoming_events(db, school_id, current_user, student_id=student_id, limit=1000)),
    }


def get_notification_preferences(db: Session, school_id: int, current_user: CurrentUser) -> dict:
    parent, _ = _parent_context(db, current_user)
    stored = {
        (row.category, row.channel): row.enabled
        for row in db.query(ParentNotificationPreference)
        .filter(
            ParentNotificationPreference.school_id == school_id,
            ParentNotificationPreference.parent_id == parent.parent_id,
        )
        .all()
    }
    availability = channel_availability()
    preferences = []
    for category in OPTIONAL_PREFERENCE_CATEGORIES:
        for channel in DELIVERY_CHANNELS:
            info = availability[channel]
            if channel == "in_app":
                enabled, mandatory = True, True
            elif not info["available"]:
                enabled, mandatory = False, False
            else:
                enabled, mandatory = stored.get((category, channel), True), False
            preferences.append({
                "category": category,
                "channel": channel,
                "enabled": enabled,
                "available": info["available"],
                "reason": info["reason"],
                "mandatory": mandatory,
            })
    return {"channels": availability, "preferences": preferences}


def update_notification_preferences(
    db: Session, school_id: int, current_user: CurrentUser, values: list[dict]
) -> dict:
    parent, user = _parent_context(db, current_user)
    availability = channel_availability()
    for item in values:
        category, channel = item["category"], item["channel"]
        if category not in OPTIONAL_PREFERENCE_CATEGORIES:
            raise ForbiddenError(f"Preference category '{category}' is not configurable")
        if channel == "in_app" or not availability[channel]["available"]:
            # Mandatory in-app state and unavailable channels cannot be toggled.
            continue
        row = (
            db.query(ParentNotificationPreference)
            .filter(
                ParentNotificationPreference.school_id == school_id,
                ParentNotificationPreference.parent_id == parent.parent_id,
                ParentNotificationPreference.category == category,
                ParentNotificationPreference.channel == channel,
            )
            .first()
        )
        if not row:
            row = ParentNotificationPreference(
                school_id=school_id,
                parent_id=parent.parent_id,
                user_id=user.user_id,
                category=category,
                channel=channel,
            )
            db.add(row)
        row.enabled = bool(item["enabled"])
        row.updated_at = _now()
    db.commit()
    return get_notification_preferences(db, school_id, current_user)
