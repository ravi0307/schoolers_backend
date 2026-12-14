from datetime import datetime

from pydantic import BaseModel, Field, field_validator


# ---- Session roster (Marks Entry redesign) ----
# The grid needs: every student + their entry state + whole-set summary
# counts, all from a single endpoint so the UI never falls back to
# multiple round-trips that race during filter changes.


class RosterStudentRead(BaseModel):
    """One row in the marks entry grid."""

    student_id: int
    admission_no: str
    name: str
    mark_id: int | None = None
    score: int | None = None
    max_marks: int | None = None
    percentage: float | None = None
    grade: str | None = None
    assessment_status: str = "present"
    # Configured pass/fail only: pass / fail / null. Distinct from the grid's
    # entry status and from non-present assessments.
    result_status: str | None = None
    workflow_status: str = "draft"
    is_withheld: bool = False
    attendance: str = "present"
    status: str = "missing"

    class Config:
        from_attributes = True


class RosterSummaryRead(BaseModel):
    """Whole-set counts so the footer legend and toolbar stay correct
    regardless of pagination."""

    total: int
    entered: int
    missing: int
    absent: int
    exempt: int
    entered_pct: float
    missing_pct: float


class SessionRosterRead(BaseModel):
    """Complete payload for one session's marks entry grid."""

    session_id: int
    class_id: int
    subject_id: int
    max_marks: int
    result_format: str
    grade_scale_id: int | None = None
    students: list[RosterStudentRead]
    summary: RosterSummaryRead
    last_saved: datetime | None = None

    class Config:
        from_attributes = True


class TeacherExaminationSessionRead(BaseModel):
    """One teacher-visible examination session and its entry state."""

    session_id: int
    class_id: int
    class_name: str | None = None
    subject_id: int
    subject_name: str | None = None
    date: str | None = None
    # Per-session date under the name the teacher workspace consumes; the
    # examination-level exam_date is only the earliest session, so it must
    # never replace this value.
    exam_date: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    max_marks: int
    passing_marks: int | None = None
    status: str
    workflow_status: str
    can_enter: bool = False
    total_students: int = 0
    entered: int = 0
    missing: int = 0
    draft: int = 0
    submitted: int = 0
    published: int = 0
    pending_corrections: int = 0


class TeacherExaminationRead(BaseModel):
    """An examination scoped to a teacher's live assignments."""

    exam_id: int
    name: str
    exam_type: str | None = None
    academic_year: str | None = None
    academic_period: str | None = None
    exam_date: str | None = None
    status: str
    result_format: str
    grade_scale_id: int | None = None
    sessions: list[TeacherExaminationSessionRead] = []
    pending_corrections: int = 0


class TeacherExaminationSummaryRead(BaseModel):
    total_examinations: int = 0
    upcoming: int = 0
    active: int = 0
    pending_marks: int = 0
    drafts: int = 0
    submitted: int = 0
    published: int = 0
    pending_corrections: int = 0


class TeacherExaminationsRead(BaseModel):
    examinations: list[TeacherExaminationRead] = []
    summary: TeacherExaminationSummaryRead


class MarkUpsert(BaseModel):
    # Legacy PUT has no examination context, so the caller must name the term
    # explicitly. There is no implicit "Term 1" fallback.
    term: str
    score: int = Field(ge=0, le=100)


class MarkRead(BaseModel):
    mark_id: int
    student_id: int
    subject_id: int
    term: str
    # Session marks may be published with no numeric score (absent/missing
    # rows, grade-format rows) — parents must still receive them instead
    # of a 500, so score and friends are optional and defaulted.
    score: int | None = None
    max_marks: int | None = None
    assessment_status: str | None = None
    # pass / fail from configured policy only; null when unconfigured or when
    # the assessment was not sat.
    result_status: str | None = None
    grade_level_id: int | None = None
    updated_by: int | None = None
    updated_by_user: int | None = None
    # Read-side display metadata: subject name from the school catalog and
    # the resolved grade from the school's configured scale (None when the
    # scale defines nothing — thresholds are never invented here).
    subject_name: str | None = None
    grade: dict | None = None

    class Config:
        from_attributes = True


# ---- Session marks lifecycle (Phase 4) ----


class SessionMarkCreate(BaseModel):
    session_id: int
    student_id: int
    subject_id: int
    score: int | None = None
    grade_label: str | None = None
    assessment_status: str = "present"
    term: str | None = None


class SessionMarkUpdate(BaseModel):
    score: int | None = None
    grade_label: str | None = None
    assessment_status: str | None = None
    subject_id: int | None = None
    term: str | None = None


class WithholdPayload(BaseModel):
    mark_ids: list[int]
    reason: str


class UnwithholdPayload(BaseModel):
    mark_ids: list[int]


class CorrectMarkPayload(BaseModel):
    score: int | None = None
    grade_label: str | None = None
    assessment_status: str | None = None
    term: str | None = None
    # Mandatory: the audit trail is meaningless without a stated reason.
    # Empty or whitespace-only strings are rejected at the HTTP boundary.
    reason: str = Field(min_length=1)

    @field_validator("reason")
    @classmethod
    def _reason_must_not_be_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("A correction reason is required")
        return v


class MarkCorrectionRequestCreate(BaseModel):
    """A teacher's proposed change to a published mark.

    The mark itself is untouched until an authorized admin approves. This is
    the only teacher-initiated path for changing published marks.
    """

    mark_id: int
    score: int | None = None
    grade_label: str | None = None
    assessment_status: str = "present"
    # mark_corrections.reason is VARCHAR(255) and approval copies this value.
    reason: str = Field(min_length=1, max_length=255)

    @field_validator("assessment_status")
    @classmethod
    def _assessment_status_must_be_valid(cls, v: str) -> str:
        if v not in {"present", "absent", "missing", "exempt"}:
            raise ValueError("Invalid assessment status")
        return v

    @field_validator("reason")
    @classmethod
    def _reason_must_not_be_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("A correction reason is required")
        return v


class MarkCorrectionRequestDecision(BaseModel):
    approve: bool
    decision_note: str | None = None


class MarkCorrectionRequestRead(BaseModel):
    request_id: int
    mark_id: int
    requested_score: int | None = None
    requested_grade_level_id: int | None = None
    requested_assessment_status: str | None = None
    reason: str
    status: str
    requested_by: int | None = None
    requested_by_staff: int | None = None
    decided_by: int | None = None
    decision_note: str | None = None
    created_at: datetime | None = None

    class Config:
        from_attributes = True


class MarkReadV2(BaseModel):
    """Session-aware mark read. Legacy rows carry session fields as null."""

    mark_id: int
    student_id: int
    subject_id: int
    term: str
    score: int | None = None
    max_marks: int | None = None
    grade_level_id: int | None = None
    result_format: str = "marks"
    workflow_status: str = "draft"
    assessment_status: str = "present"
    result_status: str | None = None
    is_withheld: bool = False
    examination_session_id: int | None = None
    updated_by: int | None = None
    updated_by_user: int | None = None

    class Config:
        from_attributes = True


class StudentResultsRead(BaseModel):
    student_id: int
    examinations: list[dict] = []
    legacy_terms: list[dict] = []
    aggregate: dict | None = None


class ExaminationResultsRead(BaseModel):
    exam_id: int
    name: str
    status: str
    results: list[dict] = []
    missing_student_ids: list[int] = []


class CorrectionRead(BaseModel):
    """One post-publication correction audit row."""

    correction_id: int
    old_score: int | None = None
    new_score: int | None = None
    old_grade: str | None = None
    new_grade: str | None = None
    reason: str
    corrected_by: int | None = None
    corrected_by_name: str | None = None
    corrected_at: datetime | None = None
    approved_by: int | None = None
    approved_by_name: str | None = None
    approved_at: datetime | None = None


# ---- Exam Results Dashboard (Phase 7) ----

class ExamResultsOverviewRead(BaseModel):
    """KPI overview for an examination."""
    exam_id: int
    exam_name: str
    exam_status: str
    total_students: int
    results_published: int
    incomplete_results: int
    class_average: float | None = None
    highest_score: float | None = None


class ExamResultsListingParams(BaseModel):
    """Query params for paginated, filtered, sorted student results."""
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)
    sort_by: str = Field(default="admission_no")
    sort_order: str = Field(default="asc", pattern="^(asc|desc)$")
    class_id: int | None = None
    subject_id: int | None = None
    search: str | None = None
    result_status: str | None = None  # "published", "incomplete", "missing"


class ExamResultsStudentRow(BaseModel):
    """One student row in the results listing."""
    student_id: int
    admission_no: str
    name: str
    class_id: int
    class_name: str
    marks_obtained: int | None = None
    maximum_marks: int | None = None
    percentage: float | None = None
    grade: str | None = None
    result_status: str  # "published", "incomplete", "missing"
    is_withheld: bool = False


class ExamResultsListingRead(BaseModel):
    """Paginated student results for an examination."""
    exam_id: int
    exam_name: str
    exam_status: str
    items: list[ExamResultsStudentRow]
    total: int
    page: int
    page_size: int
    total_pages: int


class SubjectWiseResult(BaseModel):
    """Subject-wise breakdown for a student."""
    subject_id: int
    subject_name: str
    max_marks: int | None = None
    score: int | None = None
    percentage: float | None = None
    grade: str | None = None
    assessment_status: str
    # Configured pass/fail for this subject row; null until configured.
    result_status: str | None = None
    workflow_status: str
    is_withheld: bool


class ExamResultsStudentDetailRead(BaseModel):
    """Individual student result with subject-wise breakdown and summary."""
    exam_id: int
    exam_name: str
    exam_status: str
    student_id: int
    admission_no: str
    name: str
    class_id: int
    class_name: str
    subjects: list[SubjectWiseResult]
    overall: dict  # obtained, possible, percentage, grade, incomplete, subjects_counted, subjects_total
    remarks: str | None = None


class ExamResultsHistoryItem(BaseModel):
    """One historical examination result for a student."""
    exam_id: int
    exam_name: str
    exam_status: str
    academic_year: str
    period: str | None = None
    overall_percentage: float | None = None
    overall_grade: str | None = None
    result_status: str


class ExamResultsHistoryRead(BaseModel):
    """Historical results for a student across examinations."""
    student_id: int
    admission_no: str
    name: str
    class_id: int
    class_name: str
    history: list[ExamResultsHistoryItem]


class ExamResultsExportParams(BaseModel):
    """Export parameters."""
    format: str = Field(default="csv", pattern="^(csv|excel|pdf)$")
    class_id: int | None = None
    subject_id: int | None = None
    result_status: str | None = None
    search: str | None = None


class ReportCardRead(BaseModel):
    """Report card data for printing."""
    exam_id: int
    exam_name: str
    exam_status: str
    academic_year: str
    period: str | None = None
    student_id: int
    admission_no: str
    name: str
    class_id: int
    class_name: str
    subjects: list[SubjectWiseResult]
    overall: dict
    remarks: str | None = None
    class_average: float | None = None
    highest_in_class: float | None = None
    rank: int | None = None
    total_students_in_class: int | None = None
