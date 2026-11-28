from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator


AnnouncementCategory = Literal[
    "general", "academic", "events", "holidays", "transport", "administration"
]
CommunicationPriority = Literal["normal", "important", "urgent"]
PublicationStatus = Literal["draft", "published", "expired", "archived"]
ParentNotificationCategory = Literal[
    "attendance", "transport", "academics", "leave", "gallery", "fees",
    "general", "announcement", "events",
]
ReadStatus = Literal["read", "unread"] | None
DeliveryChannel = Literal["in_app", "email", "sms", "push"]


class BroadcastCreate(BaseModel):
    scope: Literal["school", "class", "route", "pilot"]
    class_id: int | None = None
    route_id: int | None = None
    # Accepted for backwards compatibility but ignored: the server derives the
    # broadcaster's role and name from the authenticated user.
    role_name: str | None = Field(default=None, min_length=1)
    sender_name: str | None = Field(default=None, min_length=1)
    message: str = Field(min_length=1)

    # New announcement metadata. Legacy admin/staff clients send only `message`;
    # these defaults keep those broadcasts valid and immediately published.
    title: str | None = Field(default=None, max_length=200)
    description: str | None = None
    category: AnnouncementCategory = "general"
    priority: CommunicationPriority = "normal"
    publication_status: PublicationStatus = "published"
    published_at: datetime | None = None
    expires_at: datetime | None = None
    academic_year_id: int | None = None
    grade_level_id: int | None = None
    acknowledgement_required: bool = False

    @model_validator(mode="after")
    def validate_scope_target(self):
        if self.scope == "class" and self.class_id is None:
            raise ValueError("class_id is required for class broadcasts")
        if self.scope == "route" and self.route_id is None:
            raise ValueError("route_id is required for route broadcasts")
        if self.scope != "class" and self.class_id is not None:
            raise ValueError("class_id is only supported for class broadcasts")
        if self.scope != "route" and self.route_id is not None:
            raise ValueError("route_id is only supported for route broadcasts")
        if self.expires_at and self.published_at and self.expires_at < self.published_at:
            raise ValueError("expires_at must be after published_at")
        return self


class BroadcastUpdate(BaseModel):
    message: str | None = Field(default=None, min_length=1)
    title: str | None = Field(default=None, max_length=200)
    description: str | None = None
    category: AnnouncementCategory | None = None
    priority: CommunicationPriority | None = None
    publication_status: PublicationStatus | None = None
    published_at: datetime | None = None
    expires_at: datetime | None = None
    academic_year_id: int | None = None
    grade_level_id: int | None = None
    acknowledgement_required: bool | None = None

    @model_validator(mode="after")
    def has_updates(self):
        if not self.model_fields_set:
            raise ValueError("At least one field must be supplied")
        return self


class AttachmentRead(BaseModel):
    attachment_id: int
    original_name: str
    content_type: str
    size_bytes: int
    download_url: str

    class Config:
        from_attributes = True


class BroadcastRead(BaseModel):
    broadcast_id: int
    school_id: int
    class_id: int | None
    route_id: int | None
    scope: str
    role_name: str
    sender_name: str
    # The author's user id. Null on rows written before authorship was recorded,
    # so a client that needs to tell its own messages from everyone else's must
    # have a fallback rather than treating null as "not mine".
    sender_user_id: int | None = None
    message: str
    title: str | None = None
    description: str | None = None
    category: str = "general"
    priority: str = "normal"
    publication_status: str = "published"
    published_at: datetime | None = None
    expires_at: datetime | None = None
    academic_year_id: int | None = None
    grade_level_id: int | None = None
    acknowledgement_required: bool = False
    created_at: datetime
    attachments: list[AttachmentRead] = []

    class Config:
        from_attributes = True


class Pagination(BaseModel):
    page: int
    page_size: int
    total: int
    total_pages: int


class CommunicationItem(BaseModel):
    id: int
    type: Literal["announcement", "notification"]
    category: str
    priority: str
    title: str
    description: str
    sender: str | None = None
    created_at: datetime | None = None
    student_id: int | None = None
    child_name: str | None = None
    read: bool = True
    attachment_indicator: bool = False
    acknowledgement_required: bool = False
    acknowledged: bool = False
    deep_link: str | None = None


class CommunicationFeed(Pagination):
    items: list[CommunicationItem]


class ParentAnnouncement(BaseModel):
    broadcast_id: int
    title: str
    description: str
    category: str
    priority: str
    publisher: str
    published_at: datetime | None = None
    expires_at: datetime | None = None
    scope: str
    class_id: int | None = None
    route_id: int | None = None
    student_id: int | None = None
    child_name: str | None = None
    attachment_indicator: bool = False
    acknowledgement_required: bool = False
    acknowledged_at: datetime | None = None
    attachments: list[AttachmentRead] = []


class AnnouncementList(Pagination):
    items: list[ParentAnnouncement]


class ParentNotificationRecord(BaseModel):
    notification_id: int
    category: str
    title: str
    message: str
    priority: str
    source_module: str
    source_type: str | None = None
    student_id: int | None = None
    child_name: str | None = None
    created_at: datetime
    read_at: datetime | None = None
    deep_link: str | None = None


class NotificationList(Pagination):
    items: list[ParentNotificationRecord]


class TeacherNotificationRecord(BaseModel):
    notification_id: int
    category: str
    title: str
    message: str
    priority: str
    source_module: str
    source_type: str | None = None
    source_event_key: str | None = None
    created_at: datetime
    read_at: datetime | None = None
    deep_link: str | None = None

    class Config:
        from_attributes = True


class TeacherNotificationList(Pagination):
    items: list[TeacherNotificationRecord]


class UnreadCount(BaseModel):
    count: int


class CommunicationSummary(BaseModel):
    total_announcements: int
    unread_notifications: int
    important_updates: int
    upcoming_events: int


class UpcomingEvent(BaseModel):
    id: int
    title: str
    description: str | None = None
    event_type: str
    start_date: date
    end_date: date
    source: Literal["academic_event", "holiday"]


class EventList(BaseModel):
    items: list[UpcomingEvent]


class AcknowledgeResult(BaseModel):
    broadcast_id: int
    acknowledged_at: datetime
    already_acknowledged: bool = False


class ChannelAvailability(BaseModel):
    available: bool
    reason: str | None = None


class PreferenceEntry(BaseModel):
    category: str
    channel: DeliveryChannel
    enabled: bool
    available: bool
    reason: str | None = None
    mandatory: bool = False


class PreferencesResponse(BaseModel):
    channels: dict[str, ChannelAvailability]
    preferences: list[PreferenceEntry]


class PreferenceUpdate(BaseModel):
    category: ParentNotificationCategory
    channel: DeliveryChannel
    enabled: bool


class PreferencesUpdate(BaseModel):
    preferences: list[PreferenceUpdate]
