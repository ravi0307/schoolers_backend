from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel


class AttendanceMarkOne(BaseModel):
    student_id: int
    status: Literal["Present", "Absent"]


class AttendanceMarkBulk(BaseModel):
    class_id: int
    date: date
    entries: list[AttendanceMarkOne]


class AttendanceRead(BaseModel):
    attendance_id: int
    student_id: int
    class_id: int
    date: date
    status: str

    class Config:
        from_attributes = True


class ClassAttendanceSummary(BaseModel):
    class_id: int
    date: date
    present: int
    absent: int
    total: int


class AttendanceSessionOne(BaseModel):
    student_id: int
    status: Literal["Present", "Absent", "Unmarked"]


class AttendanceSessionCreate(BaseModel):
    class_id: int
    date: date
    subject_id: int | None = None
    entries: list[AttendanceSessionOne]


class AttendanceSheetRow(BaseModel):
    student_id: int
    student_name: str
    roll_number: str | None = None
    admission_no: str | None = None
    status: str
    workflow_status: str
    marked_by: int | None = None
    session_id: int | None = None
    date: date


class AttendanceHistoryRead(BaseModel):
    history_id: int
    attendance_id: int
    student_id: int
    class_id: int
    date: date
    old_status: str | None = None
    new_status: str
    changed_by: int | None = None
    reason: str | None = None
    created_at: datetime | None = None


class AttendanceRangeStudent(BaseModel):
    student_id: int
    student_name: str
    roll_number: str | None = None
    admission_no: str | None = None
    photo_url: str | None = None
    present: int
    absent: int
    unmarked_days: int
    marked_days: int
    percentage: int


class AttendanceRangeRead(BaseModel):
    class_id: int
    date_from: date
    date_to: date
    present: int
    absent: int
    marked_days: int
    students: list[AttendanceRangeStudent]


class AttendanceCorrectionCreate(BaseModel):
    attendance_id: int
    # A correction must resolve to a final marked state. "Unmarked" is a
    # pre-submission state and can never be the outcome of a correction.
    requested_status: Literal["Present", "Absent"]
    reason: str


class AttendanceCorrectionDecision(BaseModel):
    approve: bool
    decision_note: str | None = None


class StaffAttendanceMarkOne(BaseModel):
    staff_id: int
    status: Literal["Present", "Absent", "On leave", "Half day"]
    check_in: str | None = None
    check_out: str | None = None
    remarks: str | None = None


class StaffAttendanceMarkBulk(BaseModel):
    date: date
    entries: list[StaffAttendanceMarkOne]


class StaffAttendanceRead(BaseModel):
    attendance_id: int
    school_id: int
    staff_id: int
    staff_name: str | None = None
    person_type: str | None = None
    date: date
    status: str
    check_in: time | None = None
    check_out: time | None = None
    remarks: str | None = None

    class Config:
        from_attributes = True
