from datetime import date, datetime
from pydantic import BaseModel


class LeaveRequestCreate(BaseModel):
    requester_type: str  # 'Teacher' | 'Student' | 'Staff' | 'Pilot'
    requester_name: str
    student_id: int | None = None  # verified child for Student requests
    from_date: date
    to_date: date
    reason: str | None = None


class LeaveRequestReview(BaseModel):
    remark: str | None = None


class LeaveRequestRead(BaseModel):
    leave_id: int
    school_id: int
    requester_type: str
    requester_name: str
    student_id: int | None = None
    from_date: date
    to_date: date
    reason: str | None
    status: str
    created_at: datetime | None = None
    reviewed_at: datetime | None = None
    reviewed_by: str | None = None
    review_remark: str | None = None

    class Config:
        from_attributes = True
