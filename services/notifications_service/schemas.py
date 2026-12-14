from datetime import datetime
from typing import Literal
from pydantic import BaseModel, Field


class NotificationCreate(BaseModel):
    # The three categories the product actually sends. The column is
    # varchar(20), so an unvalidated free string could also overflow.
    type: Literal["Dues", "Activation", "General"]
    message: str = Field(min_length=1, max_length=2000)


class NotificationRead(BaseModel):
    notification_id: int
    school_id: int
    type: str
    message: str
    status: str
    sent_at: datetime | None = None
    email_recipients: list[str] = []

    class Config:
        from_attributes = True

    @classmethod
    def from_notification(cls, notification: object) -> "NotificationRead":
        recipients = getattr(notification, "_email_recipients", [])
        return cls(
            notification_id=notification.notification_id,
            school_id=notification.school_id,
            type=notification.type,
            message=notification.message,
            status=notification.status,
            sent_at=notification.sent_at,
            email_recipients=recipients,
        )
