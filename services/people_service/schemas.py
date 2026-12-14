import re
from datetime import date, datetime
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, field_validator


class TeacherCreate(BaseModel):
    name: str
    role_title: str
    phone: str
    email: str | None = Field(
        default=None,
        validation_alias=AliasChoices("email", "email_id"),
    )
    present_address: str | None = None
    permanent_address: str | None = None
    date_of_birth: date | None = None
    date_of_joining: date | None = None
    emergency_number: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "emergency_number",
            "emergency_contact_number",
            "emergency_contact",
        ),
    )
    gender: str | None = None


class TeacherUpdate(BaseModel):
    name: str | None = None
    role_title: str | None = None
    phone: str | None = None
    email: str | None = Field(
        default=None,
        validation_alias=AliasChoices("email", "email_id"),
    )
    present_address: str | None = None
    permanent_address: str | None = None
    date_of_birth: date | None = None
    date_of_joining: date | None = None
    emergency_number: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "emergency_number",
            "emergency_contact_number",
            "emergency_contact",
        ),
    )
    gender: str | None = None


class TeacherRead(BaseModel):
    """A teaching staff member.

    teacher_id is a read-only alias of staff_id: the teachers table is gone and
    every teacher is a staff row with person_type='teacher'.
    """

    teacher_id: int
    staff_id: int
    school_id: int
    name: str
    role: str
    role_title: str | None = None
    person_type: str
    phone: str
    email: str | None
    present_address: str | None
    permanent_address: str | None
    date_of_birth: date | None
    date_of_joining: date | None
    emergency_number: str | None
    gender: str | None
    is_active: bool

    class Config:
        from_attributes = True


class StaffCreate(BaseModel):
    name: str
    role: str = Field(
        min_length=1,
        validation_alias=AliasChoices("role", "role_title"),
    )
    # Employment category used by teaching assignments and reporting. When the
    # client omits it, repository.create_staff infers it from the role label
    # (so a staff-form "Teacher"/"Pilot" becomes person_type teacher/pilot and
    # reaches the teachers list and the driver sync respectively).
    person_type: Literal["teacher", "pilot", "admin", "staff"] | None = None
    phone: str
    email: str = Field(
        min_length=1,
        validation_alias=AliasChoices("email", "email_id"),
    )
    date_of_birth: date
    # Employment start date; optional on create so imports can omit it.
    date_of_joining: date | None = None
    marital_status: str = Field(min_length=1)
    gender: str = Field(min_length=1)
    present_address: str
    permanent_address: str
    aadhaar_card: str = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "aadhaar_card",
            "aadhaar_number",
            "aadhaar_card_number",
        ),
    )
    emergency_number: str = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "emergency_number",
            "emergency_contact_number",
            "emergency_contact",
        ),
    )
    driving_license: str | None = Field(default=None, min_length=1)


class StaffUpdate(BaseModel):
    name: str | None = None
    role: str | None = Field(
        default=None,
        min_length=1,
        validation_alias=AliasChoices("role", "role_title"),
    )
    role_title: str | None = None
    person_type: Literal["teacher", "pilot", "admin", "staff"] | None = None
    phone: str | None = None
    email: str | None = Field(
        default=None,
        validation_alias=AliasChoices("email", "email_id"),
    )
    date_of_birth: date | None = None
    date_of_joining: date | None = None
    marital_status: str | None = Field(default=None, min_length=1)
    gender: str | None = Field(default=None, min_length=1)
    present_address: str | None = None
    permanent_address: str | None = None
    aadhaar_card: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "aadhaar_card",
            "aadhaar_number",
            "aadhaar_card_number",
        ),
    )
    emergency_number: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "emergency_number",
            "emergency_contact_number",
            "emergency_contact",
        ),
    )
    driving_license: str | None = Field(default=None, min_length=1)
    is_active: bool | None = None


class StaffRead(BaseModel):
    staff_id: int
    school_id: int
    name: str
    role: str
    role_title: str | None = None
    person_type: str
    phone: str | None
    email: str | None
    date_of_birth: date | None
    date_of_joining: date | None
    marital_status: str | None
    gender: str | None
    present_address: str | None
    permanent_address: str | None
    aadhaar_card: str | None
    emergency_number: str | None
    driving_license: str | None
    is_active: bool

    class Config:
        from_attributes = True


class ParentCreate(BaseModel):
    name: str
    phone: str
    email: str | None = None


class ParentRead(BaseModel):
    parent_id: int
    school_id: int
    name: str
    phone: str
    email: str | None

    class Config:
        from_attributes = True


class StudentCreate(BaseModel):
    class_id: int
    admission_no: str | None = None
    name: str = Field(min_length=2, max_length=100)
    date_of_birth: date | None = None
    gender: str | None = Field(default=None, max_length=10)
    photo_url: str | None = Field(default=None, max_length=255)
    aadhaar_number: str | None = Field(default=None, max_length=20)
    birth_certificate_number: str | None = Field(default=None, max_length=40)
    documents: list[str] | None = None
    parent_id: int | None = None  # optionally link on create
    parent_name: str | None = Field(default=None, max_length=100)
    parent_phone: str | None = Field(default=None, max_length=20)
    parent_email: str | None = Field(default=None, max_length=254)
    parent_address: str | None = Field(default=None, max_length=500)
    parent_emergency_number: str | None = Field(default=None, max_length=20)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Name is required")
        stripped = v.strip()
        if len(stripped) < 2:
            raise ValueError("Name must be at least 2 characters")
        # Reject control characters and SQL-injection-like patterns but allow
        # Unicode names, apostrophes, hyphens, and spaces.
        if re.search(r"[\x00-\x1f\x7f]", stripped):
            raise ValueError("Name contains invalid characters")
        if re.search(r"(\b(SELECT|INSERT|UPDATE|DELETE|DROP|UNION|--|;)\b)", stripped, re.IGNORECASE):
            raise ValueError("Name contains invalid content")
        return stripped

    @field_validator("date_of_birth")
    @classmethod
    def _validate_dob(cls, v: date | None) -> date | None:
        if v is None:
            return None
        today = date.today()
        if v > today:
            raise ValueError("Date of birth cannot be in the future")
        return v

    @field_validator("parent_email")
    @classmethod
    def _validate_parent_email(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        if not stripped:
            return None
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", stripped):
            raise ValueError("Invalid email address")
        if len(stripped) > 254:
            raise ValueError("Email address too long")
        return stripped

    @field_validator("parent_phone", "parent_emergency_number")
    @classmethod
    def _validate_phone(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        if not stripped:
            return None
        digits = "".join(ch for ch in stripped if ch.isdigit())
        if len(digits) < 10 or len(digits) > 15:
            raise ValueError("Phone number must have 10 to 15 digits")
        return stripped


class StudentUpdate(BaseModel):
    class_id: int | None = None
    admission_no: str | None = None
    name: str | None = Field(default=None, min_length=2, max_length=100)
    date_of_birth: date | None = None
    gender: str | None = Field(default=None, max_length=10)
    photo_url: str | None = Field(default=None, max_length=255)
    aadhaar_number: str | None = Field(default=None, max_length=20)
    birth_certificate_number: str | None = Field(default=None, max_length=40)
    documents: list[str] | None = None
    present_today: bool | None = None
    parent_id: int | None = None
    parent_name: str | None = Field(default=None, max_length=100)
    parent_phone: str | None = Field(default=None, max_length=20)
    parent_email: str | None = Field(default=None, max_length=254)
    parent_address: str | None = Field(default=None, max_length=500)
    parent_emergency_number: str | None = Field(default=None, max_length=20)


class StudentRead(BaseModel):
    student_id: int
    school_id: int
    class_id: int
    class_name: str | None = None
    admission_no: str
    roll_number: str | None = None
    name: str
    date_of_birth: date | None
    gender: str | None
    photo_url: str | None = None
    aadhaar_number: str | None = None
    birth_certificate_number: str | None = None
    documents: list[str] | None = None
    present_today: bool
    attendance_status: str | None = None  # "present" | "absent" | null (not marked) for a given date
    parent_id: int | None = None
    parent_name: str | None = None
    parent_phone: str | None = None
    parent_email: str | None = None
    parent_address: str | None = None
    parent_emergency_number: str | None = None

    class Config:
        from_attributes = True


class StudentsListResponse(BaseModel):
    students: list[StudentRead]
    total: int
    page: int
    page_size: int


class StudentsSummary(BaseModel):
    total_students: int
    active_students: int
    present_today: int
    absent_today: int
    not_marked_today: int


# ---- Teacher Portal: student directory -------------------------------------


class TeacherStudentRead(BaseModel):
    """Teacher-safe projection of a student.

    Deliberately excludes identity documents and every parent/guardian field:
    a teacher needs the roster and classroom context, not a family record.
    """

    student_id: int
    school_id: int
    class_id: int
    class_name: str | None = None
    admission_no: str
    roll_number: str | None = None
    name: str
    date_of_birth: date | None = None
    gender: str | None = None
    photo_url: str | None = None
    present_today: bool
    attendance_status: str | None = None
    is_active: bool = True

    class Config:
        extra = "forbid"


class TeacherDirectorySummary(BaseModel):
    my_classes: int
    total_students: int
    average_attendance: float | None = None
    # No verified teacher-scoped marks aggregate exists yet; stay null rather
    # than presenting an invented or school-wide number as a class average.
    class_average: float | None = None


class TeacherStudentListResponse(BaseModel):
    students: list[TeacherStudentRead]
    total: int
    page: int
    page_size: int
    summary: TeacherDirectorySummary


class TeacherSubjectAccess(BaseModel):
    subject_id: int
    subject_name: str | None = None
    ownership: Literal["teaches", "read_only"]


class TeacherAttendanceSummary(BaseModel):
    percent: float | None = None
    present: int = 0
    absent: int = 0
    leave: int = 0
    total_marked: int = 0
    date_from: date
    date_to: date


class TeacherStudentDetailRead(TeacherStudentRead):
    class_teacher_name: str | None = None
    academic_year_id: int | None = None
    academic_year_name: str | None = None
    subjects: list[TeacherSubjectAccess] = Field(default_factory=list)
    attendance: TeacherAttendanceSummary | None = None


class TeacherClassSubjectCreate(BaseModel):
    # staff_id is the stored key; teacher_id is accepted as an alias so existing
    # clients keep working now that the teachers table is gone.
    staff_id: int = Field(validation_alias=AliasChoices("staff_id", "teacher_id"))
    class_id: int
    subject_id: int
    is_class_teacher: bool = False
    academic_year_id: int | None = None
    valid_from: date | None = None
    valid_to: date | None = None
    is_active: bool = True


class ClassTeacherAssignmentCreate(BaseModel):
    staff_id: int = Field(validation_alias=AliasChoices("staff_id", "teacher_id"))
    class_id: int
    academic_year_id: int | None = None
    responsibility_type: Literal["primary", "assistant", "substitute"] = "primary"
    valid_from: date | None = None
    valid_to: date | None = None
    is_active: bool = True


class TeacherPermissionCreate(BaseModel):
    staff_id: int = Field(validation_alias=AliasChoices("staff_id", "teacher_id"))
    permission_key: Literal["school_broadcast", "approve_leave", "manage_timetable"]


# ---- Promotion and carry-forward (Phase 5) ----


class ClassMapEntry(BaseModel):
    """One source→destination class mapping.

    `source_year_id`/`target_year_id` identify the promotion cycle and are
    required when saving a mapping. Preview/commit payloads reuse this model
    for the inline map, where the years live on the parent object, so they
    stay optional here.
    """
    from_class_id: int
    to_class_id: int
    source_year_id: int | None = None
    target_year_id: int | None = None


class PromotionOptions(BaseModel):
    """Options that control promotion behavior."""
    create_enrollment: bool = True
    carry_forward_electives: bool = True
    keep_records: bool = True
    notify_parents: bool = False


class PromotionPreview(BaseModel):
    source_year_id: int | None = None
    target_year_id: int
    class_map: list[ClassMapEntry] = []
    options: PromotionOptions = PromotionOptions()


class PromotionProposedRow(BaseModel):
    student_id: int
    student_name: str
    from_class_id: int | None
    to_class_id: int | None
    suggested_status: str
    exception_reason: str | None = None


class PromotionPreviewResult(BaseModel):
    proposed: list[PromotionProposedRow]
    exceptions: list[dict]
    already_done: list[int]
    # KPI counts for the dashboard
    total_students: int = 0
    eligible_students: int = 0
    exception_count: int = 0
    class_mappings_count: int = 0


class PromotionAssignment(BaseModel):
    student_id: int
    to_class_id: int | None = None
    status: Literal["promoted", "retained", "transferred", "withdrawn", "new", "enrolled"]
    remarks: str | None = None


class PromotionCommit(BaseModel):
    source_year_id: int | None = None
    target_year_id: int
    assignments: list[PromotionAssignment]
    idempotency_key: str
    options: PromotionOptions = PromotionOptions()
    class_map: list[ClassMapEntry] = []


class IndividualPromotionRequest(BaseModel):
    """One-off administrative promotion for a single student.

    `remarks` is mandatory: an individual decision is an explicit
    administrative act and must say why (e.g. "promoted on merit",
    "retained — incomplete results", "manual review").
    """
    student_id: int
    target_year_id: int
    source_year_id: int | None = None
    class_map: list[ClassMapEntry] = []
    status: Literal["promoted", "retained", "transferred", "withdrawn", "new", "enrolled"]
    to_class_id: int | None = None
    remarks: str = Field(min_length=1)
    options: PromotionOptions = PromotionOptions()


class PromotionBatchRead(BaseModel):
    batch_id: int
    school_id: int
    source_year_id: int | None
    target_year_id: int
    status: str
    applied: int = 0
    created_at: datetime | None = None
    created_by: int | None = None
    options: dict | None = None

    class Config:
        from_attributes = True


class PromotionBatchDetail(BaseModel):
    batch_id: int
    school_id: int
    source_year_id: int | None
    target_year_id: int
    status: str
    applied: int = 0
    created_at: datetime | None = None
    created_by: int | None = None
    options: dict | None = None
    class_map: list[ClassMapEntry] = []
    rows: list[dict] = []
    counts: dict = {}


# Pagination schemas
class PaginatedPromotionBatches(BaseModel):
    items: list[PromotionBatchRead]
    total: int
    page: int
    page_size: int


# ---- Student subject enrollment reads/writes (Phase 5) ----
# Shapes live here because the routes live under /students (people service);
# the storage functions stay in the academics repository next to offerings.


class StudentSubjectEnroll(BaseModel):
    subject_id: int
    year_id: int
    is_optional: bool = False


class StudentSubjectUpdate(BaseModel):
    state: Literal["enrolled", "dropped"]


class StudentSubjectRead(BaseModel):
    student_id: int
    subject_id: int
    subject_name: str | None = None
    academic_year_id: int
    state: str
    is_optional: bool

    class Config:
        from_attributes = True
