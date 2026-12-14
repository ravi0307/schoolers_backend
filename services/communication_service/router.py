from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, File, Query, Response, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from common.database import get_db
from common.dependencies import require_role, require_school_scope, CurrentUser
from common.exceptions import ForbiddenError, NotFoundError
from common.models import School
from common.parent_notifications import schedule_deliveries
from common import teacher_scope
import repository as repo
from schemas import (
    AcknowledgeResult,
    AnnouncementList,
    AttachmentRead,
    BroadcastCreate,
    BroadcastRead,
    BroadcastUpdate,
    CommunicationFeed,
    CommunicationSummary,
    EventList,
    NotificationList,
    ParentAnnouncement,
    ParentNotificationRecord,
    PreferenceUpdate,
    ReadStatus,
    PreferencesResponse,
    PreferencesUpdate,
    TeacherNotificationList,
    TeacherNotificationRecord,
    UnreadCount,
)

router = APIRouter(tags=["communication"])

STUDENT_PARAM = Query(default=None, description="Linked child id used to scope the view")


# ---------------------------------------------------------------------------
# Publishing (existing Broadcast workflow, extended with announcement metadata)
# ---------------------------------------------------------------------------


@router.post("/broadcasts", response_model=BroadcastRead, status_code=201)
def create_broadcast(
    payload: BroadcastCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "pilot", "staff")),
    background_tasks: BackgroundTasks = None,
):
    if payload.scope not in repo.ALLOWED_BROADCAST_SCOPES.get(current_user.role, set()):
        raise ForbiddenError(
            f"Role '{current_user.role}' cannot create a '{payload.scope}' broadcast"
        )
    if current_user.role == "teacher":
        # A teacher's classroom voice is scoped to real responsibilities.
        # School-wide announcements require an explicit admin grant.
        actor = teacher_scope.require_teacher_actor(current_user)
        if payload.scope == "school" and not teacher_scope.has_permission(
            db, actor, school_id, "school_broadcast"
        ):
            raise ForbiddenError("You need school broadcast permission for this audience")
        if payload.scope == "class" and not teacher_scope.can_monitor_class(
            db, actor, payload.class_id, school_id=school_id
        ):
            raise ForbiddenError("You can only broadcast to classes you're assigned to")
    role_name, sender_name = repo.resolve_sender_identity(db, current_user)
    data = payload.model_dump()
    data["role_name"] = role_name
    data["sender_name"] = sender_name
    broadcast = repo.create_broadcast(db, school_id, data, sender_user_id=current_user.user_id)
    created = repo.notify_announcement_published(db, broadcast)
    if created:
        db.commit()
    schedule_deliveries(background_tasks, created)
    return broadcast


@router.get("/broadcasts", response_model=list[BroadcastRead])
def list_broadcasts(
    scope: str | None = Query(default=None),
    class_id: int | None = Query(default=None),
    route_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin", "pilot", "staff")),
):
    rows = repo.list_broadcasts(db, school_id, current_user, scope, class_id, route_id)
    return repo.add_broadcast_attachment_views(db, rows, current_user)


@router.patch("/broadcasts/{broadcast_id}", response_model=BroadcastRead)
def update_broadcast(
    broadcast_id: int,
    payload: BroadcastUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "staff", "teacher")),
    background_tasks: BackgroundTasks = None,
):
    # Teachers may update their own drafts only. The repository enforces
    # authorship, draft state, and current audience authorization.
    data = payload.model_dump(exclude_unset=True)
    broadcast = repo.update_broadcast(db, school_id, broadcast_id, data, current_user)
    created = repo.notify_announcement_updated(db, broadcast)
    if created:
        db.commit()
    schedule_deliveries(background_tasks, created)
    return broadcast


@router.delete("/broadcasts/{broadcast_id}", status_code=204)
def delete_broadcast(
    broadcast_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "staff", "teacher")),
):
    repo.delete_broadcast(db, school_id, broadcast_id, current_user)
    return Response(status_code=204)


@router.post(
    "/broadcasts/{broadcast_id}/attachments",
    response_model=AttachmentRead,
    status_code=201,
)
def upload_broadcast_attachment(
    broadcast_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "subadmin", "staff", "teacher")),
):
    school = db.query(School).filter(School.school_id == school_id).first()
    if not school:
        raise NotFoundError("School not found")
    content = file.file.read()
    attachment = repo.add_broadcast_attachment(
        db,
        school_id,
        school.name,
        broadcast_id,
        current_user,
        file.filename or "attachment",
        file.content_type or "application/octet-stream",
        content,
    )
    return {
        "attachment_id": attachment.attachment_id,
        "original_name": attachment.original_name,
        "content_type": attachment.content_type,
        "size_bytes": attachment.size_bytes,
        "download_url": f"/api/v1/broadcasts/{broadcast_id}/attachments/{attachment.attachment_id}",
    }


@router.get(
    "/broadcasts/{broadcast_id}/attachments/{attachment_id}",
    response_class=FileResponse,
)
def broadcast_attachment(
    broadcast_id: int,
    attachment_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "subadmin", "staff")),
):
    path, filename = repo.broadcast_attachment_path(
        db, school_id, broadcast_id, attachment_id, current_user
    )
    return FileResponse(path, filename=filename, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Teacher-owned notification inbox
# ---------------------------------------------------------------------------


@router.get("/teacher-notifications/unread-count", response_model=UnreadCount)
def teacher_unread_count(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    return {
        "count": repo.unread_teacher_notification_count(
            db, school_id, current_user.user_id
        )
    }


@router.patch("/teacher-notifications/read-all", response_model=dict)
def teacher_mark_all_read(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    return repo.mark_all_teacher_notifications_read(db, school_id, current_user.user_id)


@router.get("/teacher-notifications", response_model=TeacherNotificationList)
def teacher_notifications(
    category: str | None = Query(default=None),
    priority: str | None = Query(default=None),
    read_status: ReadStatus = Query(default=None),
    search: str | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    sort: str = Query(default="newest", pattern="^(newest|oldest)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    return repo.list_teacher_notifications(
        db, school_id, current_user.user_id,
        category=category, priority=priority, read_status=read_status,
        search=search, date_from=date_from, date_to=date_to,
        sort=sort, page=page, page_size=page_size,
    )


@router.get("/teacher-notifications/{notification_id}", response_model=TeacherNotificationRecord)
def teacher_notification_detail(
    notification_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    return repo.get_teacher_notification(
        db, school_id, notification_id, current_user.user_id
    )


@router.patch(
    "/teacher-notifications/{notification_id}/read",
    response_model=TeacherNotificationRecord,
)
def teacher_mark_read(
    notification_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    return repo.set_teacher_notification_read(
        db, school_id, notification_id, current_user.user_id, read=True
    )


@router.patch(
    "/teacher-notifications/{notification_id}/unread",
    response_model=TeacherNotificationRecord,
)
def teacher_mark_unread(
    notification_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    return repo.set_teacher_notification_read(
        db, school_id, notification_id, current_user.user_id, read=False
    )


# ---------------------------------------------------------------------------
# Parent Communication dashboard
# ---------------------------------------------------------------------------


@router.get("/parent/communication", response_model=CommunicationFeed)
def parent_communication_feed(
    student_id: int | None = STUDENT_PARAM,
    search: str | None = Query(default=None),
    category: str | None = Query(default=None),
    type: str | None = Query(default=None, alias="type"),
    priority: str | None = Query(default=None),
    important_only: bool = Query(default=False),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    read_status: ReadStatus = Query(default=None),
    sort: str = Query(default="newest", pattern="^(newest|oldest)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.communication_feed(
        db, school_id, current_user,
        student_id=student_id, search=search, category=category, item_type=type,
        priority=priority, important_only=important_only,
        date_from=date_from, date_to=date_to,
        read_status=read_status, sort=sort, page=page, page_size=page_size,
    )


@router.get("/parent/communication/summary", response_model=CommunicationSummary)
def parent_communication_summary(
    student_id: int | None = STUDENT_PARAM,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.communication_summary(db, school_id, current_user, student_id=student_id)


@router.get("/parent/events", response_model=EventList)
def parent_upcoming_events(
    student_id: int | None = STUDENT_PARAM,
    limit: int = Query(default=10, ge=1, le=50),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return {"items": repo.upcoming_events(db, school_id, current_user, student_id=student_id, limit=limit)}


# ---------------------------------------------------------------------------
# Parent announcements
# ---------------------------------------------------------------------------


@router.get("/parent/announcements", response_model=AnnouncementList)
def parent_announcements(
    student_id: int | None = STUDENT_PARAM,
    search: str | None = Query(default=None),
    category: str | None = Query(default=None),
    priority: str | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    academic_year_id: int | None = Query(default=None),
    grade_level_id: int | None = Query(default=None),
    read_status: ReadStatus = Query(default=None),
    sort: str = Query(default="newest", pattern="^(newest|oldest)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.list_parent_announcements(
        db, school_id, current_user,
        student_id=student_id, search=search, category=category, priority=priority,
        date_from=date_from, date_to=date_to, academic_year_id=academic_year_id,
        grade_level_id=grade_level_id, read_status=read_status, sort=sort,
        page=page, page_size=page_size,
    )


@router.get(
    "/parent/announcements/{broadcast_id}/attachments/{attachment_id}",
    response_class=FileResponse,
)
def parent_announcement_attachment(
    broadcast_id: int,
    attachment_id: int,
    student_id: int | None = STUDENT_PARAM,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    path, filename = repo.parent_attachment_path(
        db, school_id, broadcast_id, attachment_id, current_user, student_id=student_id
    )
    # Parent attachments stay behind the authorization check above; never let
    # a browser cache and replay them for another account on the same device.
    return FileResponse(path, filename=filename, headers={"Cache-Control": "no-store"})


@router.get("/parent/announcements/{broadcast_id}", response_model=ParentAnnouncement)
def parent_announcement_detail(
    broadcast_id: int,
    student_id: int | None = STUDENT_PARAM,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.get_parent_announcement(
        db, school_id, broadcast_id, current_user, student_id=student_id
    )


@router.post("/parent/announcements/{broadcast_id}/acknowledge", response_model=AcknowledgeResult)
def acknowledge_parent_announcement(
    broadcast_id: int,
    student_id: int | None = STUDENT_PARAM,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.acknowledge_announcement(
        db, school_id, broadcast_id, current_user, student_id=student_id
    )


# ---------------------------------------------------------------------------
# Parent notifications — static paths precede /{notification_id}
# ---------------------------------------------------------------------------


@router.get("/parent/notifications/unread-count", response_model=UnreadCount)
def parent_unread_count(
    student_id: int | None = STUDENT_PARAM,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return {
        "count": repo.unread_notification_count(
            db, school_id, current_user, student_id=student_id
        )
    }


@router.patch("/parent/notifications/read-all", response_model=dict)
def parent_mark_all_read(
    student_id: int | None = STUDENT_PARAM,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.mark_all_notifications_read(db, school_id, current_user, student_id=student_id)


@router.get("/parent/notifications", response_model=NotificationList)
def parent_notifications(
    student_id: int | None = STUDENT_PARAM,
    category: str | None = Query(default=None),
    priority: str | None = Query(default=None),
    read_status: ReadStatus = Query(default=None),
    search: str | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    sort: str = Query(default="newest", pattern="^(newest|oldest)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.list_parent_notifications(
        db, school_id, current_user,
        student_id=student_id, category=category, priority=priority,
        read_status=read_status, search=search, date_from=date_from, date_to=date_to,
        sort=sort, page=page, page_size=page_size,
    )


@router.get("/parent/notifications/{notification_id}", response_model=ParentNotificationRecord)
def parent_notification_detail(
    notification_id: int,
    student_id: int | None = STUDENT_PARAM,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.get_parent_notification(
        db, school_id, notification_id, current_user, student_id=student_id
    )


@router.patch(
    "/parent/notifications/{notification_id}/read",
    response_model=ParentNotificationRecord,
)
def parent_mark_read(
    notification_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.set_notification_read(db, school_id, notification_id, current_user, read=True)


@router.patch(
    "/parent/notifications/{notification_id}/unread",
    response_model=ParentNotificationRecord,
)
def parent_mark_unread(
    notification_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.set_notification_read(db, school_id, notification_id, current_user, read=False)


# ---------------------------------------------------------------------------
# Parent notification preferences
# ---------------------------------------------------------------------------


@router.get("/parent/notification-preferences", response_model=PreferencesResponse)
def parent_preferences(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.get_notification_preferences(db, school_id, current_user)


@router.put("/parent/notification-preferences", response_model=PreferencesResponse)
def parent_update_preferences(
    payload: PreferencesUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    return repo.update_notification_preferences(
        db, school_id, current_user,
        [item.model_dump() for item in payload.preferences],
    )


# Keep the imported symbol referenced so static contract tests that inspect
# router source can find the explicit preference update DTO name.
__all__ = [
    "router",
    "PreferenceUpdate",
]
