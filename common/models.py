"""
SQLAlchemy ORM models — one class per table in schoolers_schema.sql.
Grouped by domain with comments; kept in one file deliberately so the
mapping to the schema is easy to audit in one place. Individual API
modules import only what they need from here.
"""
from datetime import date, datetime
from typing import List, Any

from sqlalchemy import (
    Column, Integer, String, Boolean, Text, Date, DateTime, Time, ForeignKey,
    Numeric, UniqueConstraint, CheckConstraint, Index, func, text, JSON, TypeDecorator, ARRAY
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import relationship

from common.database import Base


class MutableListType(TypeDecorator):
    """Cross-database mutable list: uses ARRAY on PostgreSQL, JSON on SQLite."""
    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(ARRAY(Integer))
        return dialect.type_descriptor(JSON)

    def process_bind_param(self, value, dialect):
        if value is None:
            return []
        return list(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return []
        return list(value)

    def copy_value(self, value):
        return list(value) if value is not None else []

# ============================================================================
# AUDIT TRACKING
# ============================================================================


class AuditColumnsMixin:
    """Track who last modified a row and when.

    Every domain table carries `modified_by` (FK to users.user_id — NULL for
    seed/system writes) and `modified_at` (server time on insert, bumped on
    every update). The user id is filled automatically by common.audit's
    before-flush listener from a request-scoped context; call sites that issue
    bulk queries use common.audit.bulk_modified_columns() explicitly.
    """

    modified_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    modified_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


# ============================================================================
# 1. PLATFORM / MASTER ADMIN
# ============================================================================

class School(AuditColumnsMixin, Base):
    __tablename__ = "schools"

    school_id = Column(Integer, primary_key=True)
    name = Column(String(150), nullable=False)
    # Short human-readable identifier (e.g. "SUNRISE01"). Unique when present;
    # existing schools keep it NULL until a Master/Sub-Master sets one.
    code = Column(String(20), unique=True)
    # Optional onboarding descriptors. Kept free-form (bounded length) because
    # there is no authoritative school-type/category enumeration.
    school_type = Column(String(40))
    category = Column(String(40))
    established_year = Column(Integer)
    address = Column(String(200), nullable=False)
    pincode = Column(String(12), nullable=False)
    city = Column(String(80), nullable=False)
    state = Column(String(80), nullable=False)
    gstin = Column(String(15))
    country = Column(String(80), nullable=False, default="India")
    primary_contact = Column(String(30), nullable=False)
    alternative_contact = Column(String(30))
    primary_email = Column(String(120), nullable=False)
    alternative_email = Column(String(120))
    first_name = Column(String(100))
    last_name = Column(String(100))
    logo_url = Column(String(255))
    status = Column(String(10), nullable=False, default="Active")
    route_enabled = Column(Boolean, nullable=False, default=False)
    website_enabled = Column(Boolean, nullable=False, default=False)
    library_enabled = Column(Boolean, nullable=False, default=False)
    fees_enabled = Column(Boolean, nullable=False, default=False)
    salary_enabled = Column(Boolean, nullable=False, default=False)
    # Phase 2 (marks_feature): per-school marking system. 'marks' is the
    # legacy behavior (numeric entry, global grade display); 'grades' uses
    # the school's own grade scale. Published history keeps its own format
    # per mark row, so switching never reinterprets the past.
    marking_system = Column(String(10), nullable=False, default="marks", server_default="marks")
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    # Ownership for scoped roles: a Sub-Master only ever sees schools they
    # created. NULL means "platform-owned" (pre-existing rows and any school a
    # Master created), so a Sub-Master cannot see it. SET NULL on user removal
    # means deleting a privileged account never deletes a school.
    created_by_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    # Billing ownership: a separate field so a billing handoff does not grant
    # operational access (edit, delete, notifications). A Sub-Master whose
    # billing_owner_user_id matches can bill the school but not manage it.
    # NULL means Master-only billing. SET NULL on user removal.
    billing_owner_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    # Tracks whether any feature flag has been explicitly set by a Master.
    # Used by the one-time backfill to distinguish untouched schools from
    # explicitly disabled ones. Default false, set to true on first feature change.
    features_configured = Column(Boolean, nullable=False, default=False, server_default="false")
    # B1 rollout gate (marks_feature): per-school opt-in for the examination
    # framework. Default off. Checked ONLY by new examination/marks endpoints;
    # legacy paths never read it, so the flag cannot disable legacy marks.
    examinations_enabled = Column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (CheckConstraint("marking_system IN ('marks', 'grades')"),)


class SchoolNotification(AuditColumnsMixin, Base):
    __tablename__ = "school_notifications"

    notification_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    type = Column(String(20), nullable=False)
    message = Column(Text, nullable=False)
    sent_at = Column(DateTime, server_default=func.now())
    status = Column(String(10), nullable=False, default="Sent")


class SchoolAuditLog(Base):
    """Append-only record of sensitive school-management operations.

    This is deliberately separate from the ``modified_by/modified_at`` audit
    stamping on every row: that only answers "who touched this last", while
    this table answers "what happened, to which school, by whom, and when".
    ``details`` holds a small JSON payload (changed field names, status
    transition, feature keys) and never credentials or message bodies.
    """

    __tablename__ = "school_audit_log"

    audit_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    actor_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    actor_role = Column(String(20))
    action = Column(String(40), nullable=False)
    details = Column(JSON)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("idx_school_audit_log_school_created", "school_id", "created_at"),
    )


# ============================================================================
# 2. ACADEMIC STRUCTURE
# ============================================================================

class Subject(AuditColumnsMixin, Base):
    __tablename__ = "subjects"

    subject_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(40), nullable=False)
    code = Column(String(20), nullable=True)
    description = Column(String(200), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (UniqueConstraint("school_id", "name"),)


class SchoolClass(AuditColumnsMixin, Base):
    __tablename__ = "classes"

    class_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(40), nullable=False)
    class_teacher_staff_id = Column(Integer, ForeignKey("staff.staff_id", ondelete="SET NULL"))
    student_count = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (UniqueConstraint("school_id", "name"),)

    @property
    def class_teacher_id(self) -> int | None:
        """Read-only alias of class_teacher_staff_id for existing clients."""
        return self.class_teacher_staff_id


class Period(AuditColumnsMixin, Base):
    __tablename__ = "periods"

    period_id = Column(Integer, primary_key=True)
    period_no = Column(Integer, nullable=False, unique=True)
    period_time = Column(String(31), nullable=False)


class Holiday(AuditColumnsMixin, Base):
    """A single named holiday on a single calendar date.

    This is deliberately *not* a recurring weekday flag: "we are closed every
    Saturday" and "Diwali on 8 November" are different facts, and a table can
    only answer one of them at a time. Timetable entries stay a recurring
    weekday template, so a dated holiday is resolved against the real dates of
    whichever week is being displayed.
    """

    __tablename__ = "holidays"

    holiday_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    occasion = Column(String(120), nullable=False)
    holiday_date = Column(Date, nullable=False)
    # Optional presentation fields. They are repeated on every row of a span so
    # a single date can be rendered without joining anything else; ``None`` is
    # treated as "other" for rows that predate categories.
    category = Column(String(40), nullable=True)
    description = Column(String(500), nullable=True)

    # A school cannot have two holidays on the same date; the timetable would
    # otherwise have to pick one arbitrarily when highlighting that column.
    __table_args__ = (UniqueConstraint("school_id", "holiday_date"),)


# ============================================================================
# 2b. ACADEMIC CALENDAR (Phase 1, marks_feature)
# ============================================================================
# Years and periods give examinations their temporal context. Nothing here
# existed before: terms were free-text on marks rows and `Period` is the
# daily bell schedule, not an academic term. Events cover dated non-closure
# periods (exam windows, revision weeks, result dates); the holidays table
# stays exactly as it is (closures only).


class AcademicYear(AuditColumnsMixin, Base):
    __tablename__ = "academic_years"

    year_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(20), nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    is_founding = Column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        UniqueConstraint("school_id", "name"),
        CheckConstraint("end_date > start_date"),
    )


class AcademicPeriod(AuditColumnsMixin, Base):
    __tablename__ = "academic_periods"

    period_id = Column(Integer, primary_key=True)
    year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(40), nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        UniqueConstraint("year_id", "name"),
        CheckConstraint("end_date > start_date"),
    )


class AcademicEvent(AuditColumnsMixin, Base):
    __tablename__ = "academic_events"

    event_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="SET NULL"), nullable=True)
    event_type = Column(String(20), nullable=False)
    title = Column(String(150), nullable=False)
    description = Column(Text, nullable=True)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    applicable_class_ids = Column(MutableListType, nullable=False, default=list)
    subject_ids = Column(MutableListType, nullable=False, default=list)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        CheckConstraint("end_date >= start_date"),
        CheckConstraint("event_type IN ('exam_period', 'revision', 'result_date', 'other')"),
    )


# ============================================================================
# 2c. EXAMINATION CONFIG (Phase 2, marks_feature)
# ============================================================================
# School-owned examination types and grade scales. Grade scales are
# versioned by copy-on-write: a scale row referenced (via its levels) by
# published marks is frozen, and further edits require a new version.
# Nothing here existed before; numeric entry assumed global 0-100 maxima
# and ParentMarks hardcoded its grade bands.


class ExaminationType(AuditColumnsMixin, Base):
    __tablename__ = "examination_types"

    type_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(60), nullable=False)
    description = Column(String(255))
    default_max_marks = Column(Integer, nullable=False, default=100, server_default="100")
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        UniqueConstraint("school_id", "name"),
        CheckConstraint("default_max_marks > 0"),
    )


class GradeScale(AuditColumnsMixin, Base):
    __tablename__ = "grade_scales"

    scale_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(60), nullable=False)
    description = Column(String(120))
    version = Column(Integer, nullable=False, default=1, server_default="1")
    supersedes_id = Column(Integer, ForeignKey("grade_scales.scale_id", ondelete="SET NULL"))
    effective_from = Column(Date)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (UniqueConstraint("school_id", "name", "version"),)


class GradeLevel(AuditColumnsMixin, Base):
    __tablename__ = "grade_levels"

    level_id = Column(Integer, primary_key=True)
    scale_id = Column(Integer, ForeignKey("grade_scales.scale_id", ondelete="CASCADE"), nullable=False)
    label = Column(String(10), nullable=False)
    rank = Column(Integer, nullable=False, default=0, server_default="0")
    min_score = Column(Integer, nullable=True)
    max_score = Column(Integer, nullable=True)
    description = Column(String(255))
    grade_point = Column(Integer, nullable=True)
    remark = Column(String(255), nullable=True)
    # Optional pass/fail policy. NULL means the school has not configured it;
    # it is never read as fail or pass by derivation helpers.
    is_passing = Column(Boolean, nullable=True)

    __table_args__ = (UniqueConstraint("scale_id", "label"),)


# ============================================================================
# 2d. EXAMINATIONS AND SESSIONS (Phase 3, marks_feature)
# ============================================================================
# An examination is academic context (year, period, type, format); its
# sessions are the schedulable units (class × subject × date/time/venue).
# Sessions are the source of truth for timetables and conflict checks.
# Amendments to published sessions append version rows; the live row is
# always current. Marks link to sessions in Phase 4 (nothing references
# sessions yet, so all Phase-3 sessions are freely editable within the
# conflict rules).


class Examination(AuditColumnsMixin, Base):
    __tablename__ = "examinations"

    exam_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    type_id = Column(Integer, ForeignKey("examination_types.type_id", ondelete="RESTRICT"), nullable=False)
    year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="RESTRICT"), nullable=False)
    period_id = Column(Integer, ForeignKey("academic_periods.period_id", ondelete="SET NULL"), nullable=True)
    name = Column(String(120), nullable=False)
    description = Column(String(255))
    result_format_expectation = Column(String(10), nullable=False, default="marks", server_default="marks")
    grade_scale_id = Column(Integer, ForeignKey("grade_scales.scale_id", ondelete="RESTRICT"), nullable=True)
    status = Column(String(20), nullable=False, default="draft", server_default="draft")
    created_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))

    __table_args__ = (
        UniqueConstraint("school_id", "year_id", "name"),
        CheckConstraint("result_format_expectation IN ('marks', 'grade')"),
        CheckConstraint("status IN ('draft', 'published', 'cancelled')"),
    )


class ExaminationSession(AuditColumnsMixin, Base):
    __tablename__ = "examination_sessions"

    session_id = Column(Integer, primary_key=True)
    exam_id = Column(Integer, ForeignKey("examinations.exam_id", ondelete="CASCADE"), nullable=False)
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="RESTRICT"), nullable=False)
    subject_id = Column(Integer, ForeignKey("subjects.subject_id", ondelete="RESTRICT"), nullable=False)
    date = Column(Date, nullable=False)
    start_time = Column(Time, nullable=False)
    end_time = Column(Time, nullable=False)
    venue = Column(String(120))
    max_marks = Column(Integer, nullable=False)
    # Optional per-paper passing threshold. NULL means no pass/fail policy is
    # configured for this session; legacy sessions stay policy-free.
    passing_marks = Column(Integer, nullable=True)
    status = Column(String(20), nullable=False, default="scheduled", server_default="scheduled")

    __table_args__ = (
        CheckConstraint("end_time > start_time"),
        CheckConstraint("max_marks > 0"),
        CheckConstraint("status IN ('scheduled', 'rescheduled', 'cancelled', 'completed')"),
        CheckConstraint("passing_marks IS NULL OR passing_marks > 0"),
    )


class ExaminationSessionVersion(AuditColumnsMixin, Base):
    __tablename__ = "examination_session_versions"

    version_id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("examination_sessions.session_id", ondelete="CASCADE"), nullable=False)
    changed_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    changed_at = Column(DateTime, server_default=func.now())
    reason = Column(String(255))
    old_row = Column(JSON)
    new_row = Column(JSON)


# ============================================================================
# 3. PEOPLE
# ============================================================================

class TeacherClassSubject(AuditColumnsMixin, Base):
    """A staff member's teaching assignment.

    staff_id points at the unified staff table; teacher_id is a read-only alias
    kept so existing clients keep working after the teachers/pilots merge.
    Academic-year and effective-date columns let a responsibility be scoped to
    a year without inventing history for rows created before they existed.
    """

    __tablename__ = "teacher_class_subjects"

    id = Column(Integer, primary_key=True)
    staff_id = Column(Integer, ForeignKey("staff.staff_id", ondelete="CASCADE"), nullable=False)
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="CASCADE"), nullable=False)
    subject_id = Column(Integer, ForeignKey("subjects.subject_id", ondelete="CASCADE"), nullable=False)
    is_class_teacher = Column(Boolean, nullable=False, default=False)
    academic_year_id = Column(
        Integer, ForeignKey("academic_years.year_id", ondelete="SET NULL"), nullable=True
    )
    valid_from = Column(Date, nullable=True)
    valid_to = Column(Date, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        UniqueConstraint("staff_id", "class_id", "subject_id"),
        Index("idx_teacher_load_staff_year", "staff_id", "academic_year_id", "is_active"),
        Index("idx_teacher_load_class_subject", "class_id", "subject_id", "is_active"),
    )

    @property
    def teacher_id(self) -> int:
        return self.staff_id


class ClassTeacherAssignment(AuditColumnsMixin, Base):
    """A first-class class-teacher responsibility, independent of role.

    ``classes.class_teacher_staff_id`` stays as a compatibility/display cache.
    Authorization resolves responsibility from this table first and falls back
    to the legacy pointer only when no explicit assignment exists.
    """

    __tablename__ = "class_teacher_assignments"

    assignment_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    staff_id = Column(Integer, ForeignKey("staff.staff_id", ondelete="CASCADE"), nullable=False)
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="CASCADE"), nullable=False)
    academic_year_id = Column(
        Integer, ForeignKey("academic_years.year_id", ondelete="SET NULL"), nullable=True
    )
    responsibility_type = Column(
        String(20), nullable=False, default="primary", server_default="primary"
    )
    valid_from = Column(Date, nullable=True)
    valid_to = Column(Date, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        CheckConstraint(
            "responsibility_type IN ('primary', 'assistant', 'substitute')",
            name="ck_class_teacher_assignment_type",
        ),
        Index("idx_class_teacher_staff_school", "staff_id", "school_id", "is_active"),
        Index(
            "uq_active_primary_class_teacher",
            "class_id", "academic_year_id",
            unique=True,
            sqlite_where=text("is_active AND responsibility_type = 'primary'"),
            postgresql_where=text("is_active AND responsibility_type = 'primary'"),
        ),
        # PostgreSQL treats NULLs as distinct in a unique index, so yearless
        # primary rows need their own partial uniqueness guarantee.
        Index(
            "uq_active_primary_class_teacher_null_year",
            "class_id",
            unique=True,
            sqlite_where=text(
                "is_active AND responsibility_type = 'primary'"
                " AND academic_year_id IS NULL"
            ),
            postgresql_where=text(
                "is_active AND responsibility_type = 'primary'"
                " AND academic_year_id IS NULL"
            ),
        ),
    )


class TeacherPermission(AuditColumnsMixin, Base):
    """An explicitly granted school-level teacher capability."""

    __tablename__ = "teacher_permissions"

    permission_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    staff_id = Column(Integer, ForeignKey("staff.staff_id", ondelete="CASCADE"), nullable=False)
    permission_key = Column(String(40), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    granted_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    granted_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("school_id", "staff_id", "permission_key", name="uq_teacher_permission"),
        CheckConstraint(
            "permission_key IN ('school_broadcast', 'approve_leave', 'manage_timetable')",
            name="ck_teacher_permission_key",
        ),
    )


class Staff(AuditColumnsMixin, Base):
    __tablename__ = "staff"

    staff_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(100), nullable=False)
    # role is the free-text display label; person_type is the reliable
    # discriminator (teacher/pilot/admin/staff) that teaching assignments and
    # reporting filter on. role_title replaces the old teachers.role_title.
    role = Column(String(60), nullable=False)
    role_title = Column(String(100))
    person_type = Column(
        String(20), nullable=False, default="staff", server_default="staff"
    )
    phone = Column(String(30))
    email = Column(String(120))
    date_of_birth = Column(Date)
    # Employment start date (nullable so legacy rows stay valid until backfilled).
    date_of_joining = Column(Date)
    marital_status = Column(String(20))
    gender = Column(String(20))
    present_address = Column(String(255))
    permanent_address = Column(String(255))
    aadhaar_card = Column(String(30))
    emergency_number = Column(String(30))
    driving_license = Column(String(40))
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        CheckConstraint(
            "person_type IN ('teacher', 'pilot', 'admin', 'staff')",
            name="ck_staff_person_type",
        ),
        Index("staff_lower_email_idx", func.lower(email)),
    )


class Parent(AuditColumnsMixin, Base):
    __tablename__ = "parents"

    parent_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(100), nullable=False)
    phone = Column(String(30), nullable=False)
    email = Column(String(120))
    address = Column(String(255))
    emergency_number = Column(String(30))
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        Index("parents_lower_email_idx", func.lower(email)),
        # One account per parent-school: the provisioning flow matches on
        # this key first; the index makes concurrent enrolments deterministic
        # instead of minting duplicate identities.
        Index(
            "parents_school_phone_active_unique", "school_id", "phone",
            unique=True,
            postgresql_where=text("is_active"),
            sqlite_where=text("is_active"),
        ),
    )


class Student(AuditColumnsMixin, Base):
    __tablename__ = "students"

    student_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="RESTRICT"), nullable=False)
    admission_no = Column(String(20), unique=True, nullable=False)
    roll_number = Column(String(20), nullable=True)
    name = Column(String(100), nullable=False)
    date_of_birth = Column(Date)
    gender = Column(String(10))
    photo_url = Column(String(255))
    aadhaar_number = Column(String(20))
    birth_certificate_number = Column(String(40))
    documents = Column(JSON)
    present_today = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        # Billing school lists correlate active-student counts by school;
        # indexing this FK prevents a full students-table scan per school.
        Index("idx_students_school", "school_id"),
    )


# ============================================================================
# 3b. ENROLLMENT AND PROMOTION (Phase 5, marks_feature)
# ============================================================================
# students.class_id is the CURRENT class cache. class_enrollments is the
# history: one active row per (student, year); promotion writes enrollment
# rows plus the cache update in a single transaction. Published marks,
# sessions, and report inputs keep pointing at student_id (and sessions
# embed class-at-time), so promotion never rewrites history.


class PromotionBatch(AuditColumnsMixin, Base):
    __tablename__ = "promotion_batches"

    batch_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    source_year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="SET NULL"))
    target_year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="CASCADE"), nullable=False)
    created_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    created_at = Column(DateTime, server_default=func.now())
    status = Column(String(20), nullable=False, default="committed", server_default="committed")
    idempotency_key = Column(String(64), nullable=False)
    # Promotion options (JSON): create_enrollment, carry_forward_electives, keep_records, notify_parents
    options = Column(JSON, nullable=True)
    # Source→destination class mappings as applied at commit (audit snapshot).
    class_map = Column(JSON, nullable=True)

    __table_args__ = (
        UniqueConstraint("school_id", "idempotency_key"),
        CheckConstraint("status IN ('committed', 'failed')"),
    )


class ClassMapping(AuditColumnsMixin, Base):
    """Configurable source-to-destination class mappings for a promotion cycle."""
    __tablename__ = "class_mappings"

    mapping_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    source_year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="CASCADE"), nullable=False)
    target_year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="CASCADE"), nullable=False)
    source_class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="CASCADE"), nullable=False)
    destination_class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="CASCADE"), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        UniqueConstraint("school_id", "source_year_id", "target_year_id", "source_class_id"),
        Index("ix_class_mappings_school_target", "school_id", "target_year_id"),
    )


class ClassEnrollment(AuditColumnsMixin, Base):
    __tablename__ = "class_enrollments"

    enroll_id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="RESTRICT"), nullable=False)
    academic_year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="CASCADE"), nullable=False)
    status = Column(String(20), nullable=False)
    batch_id = Column(Integer, ForeignKey("promotion_batches.batch_id", ondelete="SET NULL"))
    decided_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    decided_at = Column(DateTime, server_default=func.now())
    remarks = Column(String(500), nullable=True)

    __table_args__ = (
        # One active enrollment per student-year; transferred/withdrawn are
        # terminal history rows outside this index (re-admission allowed).
        Index(
            "class_enrollments_active_unique", "student_id", "academic_year_id",
            unique=True,
            postgresql_where=text("status IN ('enrolled', 'promoted', 'retained', 'new')"),
            sqlite_where=text("status IN ('enrolled', 'promoted', 'retained', 'new')"),
        ),
        CheckConstraint(
            "status IN ('enrolled', 'promoted', 'retained', 'transferred', 'withdrawn', 'new')"
        ),
    )


class ClassSubject(AuditColumnsMixin, Base):
    """What each class actually offers (Phase 5). The subjects catalog stays
    school-scoped; this table says which of them a class teaches, and which
    are required. Sessions and enrollments validate against it once a class
    has any offering rows (opt-in: classes without rows keep legacy behavior)."""

    __tablename__ = "class_subjects"

    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="CASCADE"), primary_key=True)
    subject_id = Column(Integer, ForeignKey("subjects.subject_id", ondelete="CASCADE"), primary_key=True)
    is_required = Column(Boolean, nullable=False, default=True, server_default="true")


class StudentSubject(AuditColumnsMixin, Base):
    """Per-student subject enrollment for a year (Phase 5). Non-enrolled
    subjects are excluded from entry grids and aggregates — never zero,
    never missing."""

    __tablename__ = "student_subjects"

    id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    subject_id = Column(Integer, ForeignKey("subjects.subject_id", ondelete="CASCADE"), nullable=False)
    academic_year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="CASCADE"), nullable=False)
    state = Column(String(20), nullable=False, default="enrolled", server_default="enrolled")
    is_optional = Column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        UniqueConstraint("student_id", "subject_id", "academic_year_id"),
        CheckConstraint("state IN ('enrolled', 'dropped')"),
    )


class ParentStudent(AuditColumnsMixin, Base):
    __tablename__ = "parent_student"

    id = Column(Integer, primary_key=True)
    parent_id = Column(Integer, ForeignKey("parents.parent_id", ondelete="CASCADE"), nullable=False)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    relationship_ = Column("relationship", String(20), nullable=False, default="Parent")

    __table_args__ = (UniqueConstraint("parent_id", "student_id"),)


# ============================================================================
# 4. TRANSPORT / ROUTES
# ============================================================================

class Route(AuditColumnsMixin, Base):
    __tablename__ = "routes"

    route_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(100), nullable=False)
    vehicle = Column(String(60), nullable=False)
    # The driver is not stored here: a route's driver is the staff member whose
    # pilots row points at this route. See Pilot.route_id.
    status = Column(String(15), nullable=False, default="Scheduled")
    # --- Journey tracking (no GPS; stop-based progress only) -----------------
    current_stop_id = Column(
        Integer, ForeignKey("route_stops.stop_id", ondelete="SET NULL"), nullable=True
    )
    delay_reason = Column(String(255), nullable=True)
    last_status_update = Column(DateTime, nullable=True)
    # -------------------------------------------------------------------------
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    pilot = relationship("Pilot", uselist=False, viewonly=True, back_populates="route")
    current_stop = relationship(
        "RouteStop", uselist=False, viewonly=True,
        foreign_keys=[current_stop_id],
    )

    @property
    def driver_name(self) -> str | None:
        """Derived driver name. Kept in the API so the parent pick/drop
        payload and existing clients are unaffected by the drivers table
        becoming a reference to pilots."""
        if self.pilot is not None and self.pilot.staff is not None:
            return self.pilot.staff.name
        return None


class Vehicle(AuditColumnsMixin, Base):
    __tablename__ = "vehicles"

    vehicle_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    vehicle_number = Column(String(30), nullable=False)
    vehicle_type = Column(String(40))
    registration_number = Column(String(40), nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (UniqueConstraint("school_id", "vehicle_number"),)


class RouteStop(AuditColumnsMixin, Base):
    __tablename__ = "route_stops"

    stop_id = Column(Integer, primary_key=True)
    route_id = Column(Integer, ForeignKey("routes.route_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(120), nullable=False)
    stop_time = Column(String(15), nullable=False)
    stop_type = Column(String(10), nullable=False)
    stop_order = Column(Integer, nullable=False, default=1)
    # Removed stops are retired instead of deleted so live timetable/route
    # views keep their reference; completed trips carry their own snapshots.
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")


class RouteStudent(AuditColumnsMixin, Base):
    __tablename__ = "route_students"

    id = Column(Integer, primary_key=True)
    route_id = Column(Integer, ForeignKey("routes.route_id", ondelete="CASCADE"), nullable=False)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    status = Column(String(10), nullable=False, default="pending")  # pending/picked/dropped (app-level, not in original DDL)
    pickup_stop_id = Column(Integer, ForeignKey("route_stops.stop_id", ondelete="SET NULL"), nullable=True)
    drop_stop_id = Column(Integer, ForeignKey("route_stops.stop_id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        UniqueConstraint("route_id", "student_id"),
        UniqueConstraint("student_id"),
    )


# ============================================================================
# 4c. TRANSPORT / ROUTES - JOURNEY TRACKING (no GPS)
# ============================================================================
# Journey session state lives on Route (current_stop_id, delay_reason,
# last_status_update) and on Trip (started_at/ended_at). Stop-wise progress
# is recorded per (route, stop) in RouteStopProgress; every status change is
# appended to RouteStatusHistory so the journey trail is never overwritten.


class RouteStatusHistory(AuditColumnsMixin, Base):
    """Append-only audit trail of every route status change.

    Preserves who changed the route's journey status, from what, to what, why,
    and when — so a completed/cancelled route can never have its history
    rewritten by a later status edit.
    """

    __tablename__ = "route_status_history"

    history_id = Column(Integer, primary_key=True)
    route_id = Column(Integer, ForeignKey("routes.route_id", ondelete="CASCADE"), nullable=False)
    from_status = Column(String(15), nullable=True)
    to_status = Column(String(15), nullable=False)
    action = Column(String(60), nullable=True)
    reason = Column(String(255), nullable=True)
    changed_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True)
    changed_at = Column(DateTime, server_default=func.now(), nullable=False)


class RouteStopProgress(AuditColumnsMixin, Base):
    """Stop-wise completion for one route's live journey.

    One row per stop on a route. Records when the vehicle arrived at the stop
    and when pickup/drop were completed there — all stop-based, no GPS.
    """

    __tablename__ = "route_stop_progress"

    progress_id = Column(Integer, primary_key=True)
    route_id = Column(Integer, ForeignKey("routes.route_id", ondelete="CASCADE"), nullable=False)
    stop_id = Column(Integer, ForeignKey("route_stops.stop_id", ondelete="CASCADE"), nullable=False)
    # Links to the day's Trip (journey session) when known; nullable so a
    # stop's progress survives even if the trip row is archived.
    trip_id = Column(Integer, ForeignKey("trips.trip_id", ondelete="SET NULL"), nullable=True)
    arrived_at = Column(DateTime, nullable=True)
    pickup_completed_at = Column(DateTime, nullable=True)
    drop_completed_at = Column(DateTime, nullable=True)
    is_completed = Column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        UniqueConstraint("route_id", "stop_id"),
    )


class TripStopProgress(AuditColumnsMixin, Base):
    """Stop-wise completion for one trip run.

    `route_stop_progress` is the live, one-row-per-(route, stop) view used by
    the driver screens. It cannot represent two runs of the same route on the
    same day. Trip history needs its own trip-scoped rows so a completed run
    keeps the pilot's arrival/pickup/drop timestamps after the route restarts.
    """

    __tablename__ = "trip_stop_progress"

    progress_id = Column(Integer, primary_key=True)
    trip_id = Column(Integer, ForeignKey("trips.trip_id", ondelete="CASCADE"), nullable=False)
    stop_id = Column(Integer, ForeignKey("route_stops.stop_id", ondelete="CASCADE"), nullable=False)
    # Snapshots of RouteStop.name/stop_order when the event was recorded.
    # Renaming, reordering or retiring a stop must not rewrite a completed
    # trip's reported stop history; RouteStop stays the live route/timetable view.
    stop_name = Column(String(120), nullable=True)
    stop_order = Column(Integer, nullable=True)
    # Snapshot of RouteStop.stop_time when the event was recorded. Later
    # timetable edits must not rewrite a completed trip's reported schedule.
    scheduled_time = Column(String(15), nullable=True)
    arrived_at = Column(DateTime, nullable=True)
    pickup_completed_at = Column(DateTime, nullable=True)
    drop_completed_at = Column(DateTime, nullable=True)
    is_completed = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("trip_id", "stop_id"),
    )


# ============================================================================
# 4b. TRANSPORT / ROUTES - HISTORICAL TRIP DATA
# ============================================================================

class Trip(AuditColumnsMixin, Base):
    """A single route run on a specific calendar date - an immutable historical
    record of one trip instance.

    A trip is created once for (route, trip_date, direction) and then never
    updated. All configuration fields are snapshots taken at creation time so
    that a later route/pilot/vehicle change cannot rewrite history: changing a
    route's current vehicle must not make an old trip appear to have used the
    new vehicle.

    Immutable snapshots captured at creation:
      - vehicle:       Route.vehicle as a plain string (that is the value the
                       parent pick/drop payloads display; the separate
                       `vehicles` catalog is unrelated and references no route).
      - pilot_id:      the pilots.pilot_id of the driver assigned to the route
                       at creation (NULL if the route had no driver), used for
                       "who drove this date" filtering.
      - driver_name:   the driver's Staff.name at creation, snapshot separately
                       so renaming/deactivating/deleting a staff member cannot
                       rewrite who drove. Deleting a staff row also cascades to
                       its pilots row, which would NULL pilot_id; the name
                       survives for display.

    The trip lifecycle mirrors a real-day run:
        scheduled  -> in_progress  -> completed
                       |                ^
                       v                |
                     cancelled -+--------+  (reopened, goes back to in_progress)

    A cancelled run is reopened on the SAME row rather than creating a second
    trip, which is why the (route, trip_date, direction) uniqueness holds even
    across cancellations. The `status` on a trip is deliberately independent of
    RouteStudent.status: a trip can be completed while a student's route row
    still shows 'pending' until the pilot catches up.

    direction is 'pickup' (the boarding run of the day by convention) or 'drop'
    (the returning run). This mirrors the transport domain's own vocabulary
    (RouteStop.stop_type pickup/drop, pickup_time/drop_time) - there is no
    morning/evening concept in the application.
    """

    __tablename__ = "trips"

    trip_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    route_id = Column(Integer, ForeignKey("routes.route_id", ondelete="CASCADE"), nullable=False)
    trip_date = Column(Date, nullable=False)
    direction = Column(String(10), nullable=False, default="pickup")  # 'pickup' | 'drop'
    pilot_id = Column(Integer, ForeignKey("pilots.pilot_id", ondelete="SET NULL"))
    driver_name = Column(String(100))  # snapshot of the driver's staff name at creation
    vehicle = Column(String(60), nullable=False)  # snapshot of Route.vehicle at creation
    # Snapshot of the leg's first/last stored stop_time. Parent history reads
    # these instead of the live timetable so later edits cannot rewrite a past run.
    scheduled_start = Column(String(15), nullable=True)
    scheduled_end = Column(String(15), nullable=True)
    status = Column(String(15), nullable=False, default="scheduled")
    started_at = Column(DateTime)
    ended_at = Column(DateTime)
    cancelled_at = Column(DateTime)
    cancelled_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    cancellation_reason = Column(String(255))
    reopened_at = Column(DateTime)
    reopened_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    reopen_reason = Column(String(255))
    created_at = Column(DateTime, server_default=func.now())

    students = relationship(
        "TripStudent",
        back_populates="trip",
        cascade="all, delete-orphan",
        order_by="TripStudent.created_at",
    )

    __table_args__ = (
        UniqueConstraint("route_id", "trip_date", "direction"),
        CheckConstraint("direction IN ('pickup','drop')", name="trips_direction_check"),
        CheckConstraint(
            "status IN ('scheduled','in_progress','completed','cancelled')",
            name="trips_status_check",
        ),
    )


class TripStudent(AuditColumnsMixin, Base):
    """One participation row per student on a trip.

    Records the boarding and drop outcomes for that specific child on that
    specific trip, together with the actual times. The two legs are tracked
    independently: a child may be picked (boarding_status 'picked') and later
    have no drop recorded (drop_status 'drop_not_recorded'), or never be picked
    at all ('did_not_board'). This is why `drop_at` is nullable even when
    `boarding_at` was recorded: history must be able to say "child was picked
    up but the driver never recorded a drop".

    The historical outcome is what matters here - it must not move merely
    because RouteStudent.status is overwritten the next day. If a pilot updates
    a student's live route status on a later date, the trip_student rows from
    prior trips remain exactly as they were recorded.

    boarding_stop_id / drop_stop_id are optional and are recorded ONLY when the
    pilot explicitly selects a stop: RouteStudent has no stop assignment, so
    nothing sane can be derived and no fabrication is attempted.

    boarding_status values use the live model's own word for a boarding:
    'picked' (RouteStudent.status pending/picked/dropped), plus the new
    negative outcome 'did_not_board'. drop_status uses 'dropped' plus
    'drop_not_recorded'.
    """

    __tablename__ = "trip_students"

    trip_student_id = Column(Integer, primary_key=True)
    trip_id = Column(Integer, ForeignKey("trips.trip_id", ondelete="CASCADE"), nullable=False)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    boarding_status = Column(String(20), nullable=False, default="pending")  # pending | picked | did_not_board
    boarding_at = Column(DateTime)
    boarding_stop_id = Column(Integer, ForeignKey("route_stops.stop_id", ondelete="SET NULL"))
    drop_status = Column(String(20), nullable=False, default="pending")  # pending | dropped | drop_not_recorded
    drop_at = Column(DateTime)
    drop_stop_id = Column(Integer, ForeignKey("route_stops.stop_id", ondelete="SET NULL"))
    # Snapshots taken when the trip is created. is_rider records whether this
    # child actually rides this leg (a child assigned only to the other leg is
    # silently excluded from lifecycle alerts). scheduled_time is the stop time
    # in force for this child at creation, so timetable edits cannot rewrite it.
    is_rider = Column(Boolean, nullable=False, default=True, server_default="true")
    scheduled_stop_id = Column(Integer, ForeignKey("route_stops.stop_id", ondelete="SET NULL"))
    scheduled_time = Column(String(15), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    trip = relationship("Trip", back_populates="students")

    __table_args__ = (
        UniqueConstraint("trip_id", "student_id"),
        CheckConstraint(
            "boarding_status IN ('pending','picked','did_not_board')",
            name="trip_students_boarding_status_check",
        ),
        CheckConstraint(
            "drop_status IN ('pending','dropped','drop_not_recorded')",
            name="trip_students_drop_status_check",
        ),
    )


# ============================================================================
# 5. TIMETABLE
# ============================================================================

class TimetableEntry(AuditColumnsMixin, Base):
    __tablename__ = "timetable_entries"

    entry_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="CASCADE"), nullable=False)
    day_of_week = Column(String(3), nullable=False)
    period_id = Column(Integer, ForeignKey("periods.period_id", ondelete="CASCADE"), nullable=False)
    period_start_time = Column(Time)
    period_end_time = Column(Time)
    subject_id = Column(Integer, ForeignKey("subjects.subject_id", ondelete="SET NULL"))
    staff_id = Column(Integer, ForeignKey("staff.staff_id", ondelete="SET NULL"))
    created_on = Column(DateTime, server_default=text("timezone('Asia/Kolkata', now())"))
    created_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    is_holiday_override = Column(Boolean, nullable=False, default=False)

    __table_args__ = (UniqueConstraint("class_id", "day_of_week", "period_id"),)

    @property
    def teacher_id(self) -> int | None:
        return self.staff_id


# ============================================================================
# 6. ATTENDANCE & MARKS
# ============================================================================

class Attendance(AuditColumnsMixin, Base):
    __tablename__ = "attendance"

    attendance_id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="CASCADE"), nullable=False)
    date = Column(Date, nullable=False)
    status = Column(String(10), nullable=False)
    marked_by = Column(Integer, ForeignKey("staff.staff_id", ondelete="SET NULL"))
    # Historical rows are explicitly 'legacy'. Never backfill a submitted
    # state or an owner we cannot prove from the old data.
    workflow_status = Column(
        String(20), nullable=False, default="legacy", server_default="legacy"
    )
    session_id = Column(Integer, ForeignKey("attendance_sessions.session_id", ondelete="SET NULL"))
    updated_by_user = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("student_id", "date"),
        CheckConstraint(
            "workflow_status IN ('legacy', 'draft', 'submitted', 'locked')",
            name="ck_attendance_workflow_status",
        ),
        CheckConstraint(
            "status IN ('Present', 'Absent', 'Unmarked')",
            name="ck_attendance_status",
        ),
        Index("idx_attendance_class_date", "class_id", "date", "workflow_status"),
        Index("idx_attendance_session", "session_id"),
    )


class AttendanceSession(AuditColumnsMixin, Base):
    """One teacher's attendance sheet for a class/date and optional subject."""

    __tablename__ = "attendance_sessions"

    session_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="CASCADE"), nullable=False)
    subject_id = Column(Integer, ForeignKey("subjects.subject_id", ondelete="SET NULL"))
    attendance_date = Column(Date, nullable=False)
    scope_key = Column(String(20), nullable=False, default="class", server_default="class")
    responsible_staff_id = Column(Integer, ForeignKey("staff.staff_id", ondelete="SET NULL"))
    workflow_status = Column(
        String(20), nullable=False, default="draft", server_default="draft"
    )
    submitted_at = Column(DateTime)
    submitted_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    locked_at = Column(DateTime)
    locked_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("school_id", "class_id", "attendance_date", "scope_key"),
        CheckConstraint(
            "workflow_status IN ('draft', 'submitted', 'locked')",
            name="ck_attendance_session_status",
        ),
    )


class AttendanceHistory(AuditColumnsMixin, Base):
    """Append-only status transitions for attendance rows."""

    __tablename__ = "attendance_history"

    history_id = Column(Integer, primary_key=True)
    attendance_id = Column(Integer, ForeignKey("attendance.attendance_id", ondelete="CASCADE"), nullable=False)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    old_status = Column(String(10))
    new_status = Column(String(10), nullable=False)
    changed_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    # A 500-character correction reason plus the approval prefix must fit.
    reason = Column(String(1000))
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("idx_attendance_history_student", "student_id", "created_at"),
        Index("idx_attendance_history_row", "attendance_id"),
    )


class AttendanceCorrectionRequest(AuditColumnsMixin, Base):
    """Teacher-requested, admin-approved change to locked attendance."""

    __tablename__ = "attendance_correction_requests"

    request_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    attendance_id = Column(Integer, ForeignKey("attendance.attendance_id", ondelete="CASCADE"), nullable=False)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    requested_status = Column(String(10), nullable=False)
    reason = Column(String(500), nullable=False)
    requested_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    requested_by_staff = Column(Integer, ForeignKey("staff.staff_id", ondelete="SET NULL"))
    status = Column(String(20), nullable=False, default="pending", server_default="pending")
    decided_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    decided_at = Column(DateTime)
    decision_note = Column(String(500))
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')",
            name="ck_attendance_correction_status",
        ),
        Index("idx_attendance_correction_school_status", "school_id", "status", "created_at"),
    )


class Mark(AuditColumnsMixin, Base):
    """One student's assessment in one subject.

    Two disjoint identity scopes (Phase 4, marks_feature):
    - legacy rows (examination_session_id IS NULL) keep the original
      (student_id, subject_id, term) uniqueness and 0-100 behavior;
    - session rows belong to exactly one examination session and are
      unique per (session, student); the subject is the session's own.
    Workflow (draft/submitted/published) is independent from assessment
    (present/absent/missing/exempt); is_withheld suppresses a published
    row without touching either status. result_format/max_marks are
    captured at publish so later edits cannot rewrite history.
    """

    __tablename__ = "marks"

    mark_id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    subject_id = Column(Integer, ForeignKey("subjects.subject_id", ondelete="CASCADE"), nullable=False)
    # Authoritative fallbacks use the linked period name or, when none is
    # linked, the examination name (String(120)). Widen to match so a long
    # exam name is persisted in full rather than rejected or truncated.
    term = Column(String(120), nullable=False, default="Term 1")
    score = Column(Integer, nullable=True)
    max_marks = Column(Integer, nullable=True)
    grade_level_id = Column(Integer, ForeignKey("grade_levels.level_id", ondelete="RESTRICT"), nullable=True)
    result_format = Column(String(10), nullable=False, default="marks", server_default="marks")
    workflow_status = Column(String(20), nullable=False, default="draft", server_default="draft")
    assessment_status = Column(String(20), nullable=False, default="present", server_default="present")
    is_withheld = Column(Boolean, nullable=False, default=False, server_default="false")
    withheld_reason = Column(String(255))
    withheld_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    withheld_at = Column(DateTime)
    examination_session_id = Column(
        Integer, ForeignKey("examination_sessions.session_id", ondelete="RESTRICT"), nullable=True
    )
    updated_by = Column(Integer, ForeignKey("staff.staff_id", ondelete="SET NULL"))
    updated_by_user = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        # Legacy identity survives only for session-less rows.
        Index(
            "marks_legacy_unique", "student_id", "subject_id", "term",
            unique=True,
            postgresql_where=text("examination_session_id IS NULL"),
            sqlite_where=text("examination_session_id IS NULL"),
        ),
        # Session identity: one mark per student per session.
        Index(
            "marks_session_unique", "examination_session_id", "student_id",
            unique=True,
            postgresql_where=text("examination_session_id IS NOT NULL"),
            sqlite_where=text("examination_session_id IS NOT NULL"),
        ),
        CheckConstraint("score IS NULL OR score >= 0", name="marks_score_nonnegative"),
        CheckConstraint("max_marks IS NULL OR max_marks > 0", name="marks_max_positive"),
        CheckConstraint("result_format IN ('marks', 'grade')", name="marks_format_check"),
        CheckConstraint(
            "workflow_status IN ('draft', 'submitted', 'published')",
            name="marks_workflow_check",
        ),
        CheckConstraint(
            "assessment_status IN ('present', 'absent', 'missing', 'exempt')",
            name="marks_assessment_check",
        ),
        # Payload coherence per format: exactly one payload kind, and
        # non-present assessments carry neither score nor grade.
        CheckConstraint(
            "(assessment_status = 'present' AND result_format = 'marks'"
            " AND score IS NOT NULL AND max_marks IS NOT NULL AND grade_level_id IS NULL)"
            " OR (assessment_status = 'present' AND result_format = 'grade'"
            " AND grade_level_id IS NOT NULL AND score IS NULL)"
            " OR (assessment_status IN ('absent', 'missing', 'exempt')"
            " AND score IS NULL AND grade_level_id IS NULL)",
            name="marks_payload_coherence",
        ),
    )


class MarkCorrection(AuditColumnsMixin, Base):
    """Append-only record of every post-publish mark change (Phase 4).

    Published rows change ONLY through this flow: the correction stores
    both sides, who reasoned it, and who approved it. The original value
    stays auditable here even after the mark row moves on.
    """

    __tablename__ = "mark_corrections"

    correction_id = Column(Integer, primary_key=True)
    mark_id = Column(Integer, ForeignKey("marks.mark_id", ondelete="CASCADE"), nullable=False)
    old_score = Column(Integer, nullable=True)
    old_grade_level_id = Column(Integer, ForeignKey("grade_levels.level_id", ondelete="RESTRICT"))
    new_score = Column(Integer, nullable=True)
    new_grade_level_id = Column(Integer, ForeignKey("grade_levels.level_id", ondelete="RESTRICT"))
    reason = Column(String(255), nullable=False)
    corrected_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    corrected_at = Column(DateTime, server_default=func.now())
    approved_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    approved_at = Column(DateTime)


class MarkCorrectionRequest(AuditColumnsMixin, Base):
    """A teacher's proposed correction, approved by an authorized admin.

    The published mark is untouched until approval; the eventual write still
    goes through ``marks_service.repository.correct_mark`` so the append-only
    correction trail and validation stay authoritative.
    """

    __tablename__ = "mark_correction_requests"

    request_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    mark_id = Column(Integer, ForeignKey("marks.mark_id", ondelete="CASCADE"), nullable=False)
    requested_score = Column(Integer, nullable=True)
    requested_grade_level_id = Column(
        Integer, ForeignKey("grade_levels.level_id", ondelete="RESTRICT"), nullable=True
    )
    requested_assessment_status = Column(String(20), nullable=True)
    reason = Column(String(500), nullable=False)
    requested_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    requested_by_staff = Column(Integer, ForeignKey("staff.staff_id", ondelete="SET NULL"))
    status = Column(String(20), nullable=False, default="pending", server_default="pending")
    decided_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    decided_at = Column(DateTime)
    decision_note = Column(String(500))
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')",
            name="ck_mark_correction_request_status",
        ),
        Index("idx_mark_correction_request_school", "school_id", "status", "created_at"),
        Index("idx_mark_correction_request_mark", "mark_id"),
        Index(
            "uq_mark_correction_request_pending",
            "mark_id",
            unique=True,
            sqlite_where=text("status = 'pending'"),
            postgresql_where=text("status = 'pending'"),
        ),
    )


class MarkImportBatch(AuditColumnsMixin, Base):
    """One spreadsheet upload: previewed, then committed atomically (Phase 4).

    Idempotent retry: (school_id, file_hash, scope-hash) is unique, so a
    repeated upload returns the prior receipt instead of duplicating rows.
    """

    __tablename__ = "mark_import_batches"

    batch_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    uploaded_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    source_filename = Column(String(255), nullable=False)
    file_hash = Column(String(64), nullable=False)
    scope_hash = Column(String(64), nullable=False)
    session_id = Column(Integer, ForeignKey("examination_sessions.session_id", ondelete="CASCADE"), nullable=False)
    status = Column(String(20), nullable=False, default="preview", server_default="preview")
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("school_id", "file_hash", "scope_hash"),
        CheckConstraint("status IN ('preview', 'committed', 'failed')"),
    )


class MarkImportRow(AuditColumnsMixin, Base):
    __tablename__ = "mark_import_rows"

    row_id = Column(Integer, primary_key=True)
    batch_id = Column(Integer, ForeignKey("mark_import_batches.batch_id", ondelete="CASCADE"), nullable=False)
    row_no = Column(Integer, nullable=False)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"))
    subject_id = Column(Integer, ForeignKey("subjects.subject_id", ondelete="CASCADE"))
    payload = Column(JSON)
    verdict = Column(String(20), nullable=False)
    errors = Column(JSON)

    __table_args__ = (CheckConstraint("verdict IN ('valid', 'invalid', 'warning')"),)


# ============================================================================
# 7. LEAVE REQUESTS
# ============================================================================

class LeaveRequest(AuditColumnsMixin, Base):
    __tablename__ = "leave_requests"

    leave_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    requester_type = Column(String(10), nullable=False)
    requester_name = Column(String(100), nullable=False)
    # Verified child identity for Student requests. Name matching alone is not
    # an identity and must never decide which family receives a notification.
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="SET NULL"))
    # Verified staff identity for Teacher/Staff/Pilot requests. Binds leave to
    # a stable staff_id so renaming the staff member does not break ownership
    # or allow history to be redirected to another person with the same name.
    staff_id = Column(Integer, ForeignKey("staff.staff_id", ondelete="SET NULL"))
    from_date = Column(Date, nullable=False)
    to_date = Column(Date, nullable=False)
    reason = Column(String(255))
    # Optional classification ("Sick Leave", "Personal Leave", ...) so the
    # requester and the reviewing admin can tell kinds of absence apart.
    leave_type = Column(String(30))
    # Optional supporting document, stored as the public URL returned by the
    # leave attachment upload endpoint.
    attachment_url = Column(String(500))
    status = Column(String(10), nullable=False, default="Pending")
    review_remark = Column(String(500))
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")


# ============================================================================
# 8. COMMUNICATION
# ============================================================================

class Broadcast(AuditColumnsMixin, Base):
    __tablename__ = "broadcasts"

    broadcast_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="CASCADE"))
    route_id = Column(Integer, ForeignKey("routes.route_id", ondelete="CASCADE"))
    scope = Column(String(10), nullable=False)
    role_name = Column(String(100), nullable=False)
    sender_name = Column(String(100), nullable=False, server_default="")
    # Who authored this, as a user id. sender_name is only a label and cannot
    # answer "is this mine?": two admins both post as "Admin", and one person's
    # name can change after the fact. NULL for rows written before this column
    # existed, and for seed data with no author.
    sender_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    # Communication metadata is optional for legacy broadcasts: old rows are
    # treated as General/Normal/Published announcements by the API layer.
    title = Column(String(200), nullable=True)
    description = Column(Text, nullable=True)
    category = Column(
        String(30), nullable=False, default="general", server_default="general"
    )
    priority = Column(
        String(20), nullable=False, default="normal", server_default="normal"
    )
    publication_status = Column(
        String(20), nullable=False, default="published", server_default="published"
    )
    published_at = Column(
        DateTime, default=datetime.now,
        server_default=text("timezone('Asia/Kolkata', now())"),
    )
    expires_at = Column(DateTime, nullable=True)
    academic_year_id = Column(
        Integer, ForeignKey("academic_years.year_id", ondelete="SET NULL"), nullable=True
    )
    grade_level_id = Column(
        Integer, ForeignKey("grade_levels.level_id", ondelete="SET NULL"), nullable=True
    )
    acknowledgement_required = Column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    message = Column(Text, nullable=False)
    created_at = Column(
        DateTime,
        server_default=text("timezone('Asia/Kolkata', now())"),
    )
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        CheckConstraint(
            "category IN ('general', 'academic', 'events', 'holidays', 'transport', 'administration')",
            name="broadcasts_category_check",
        ),
        CheckConstraint(
            "priority IN ('normal', 'important', 'urgent')",
            name="broadcasts_priority_check",
        ),
        CheckConstraint(
            "publication_status IN ('draft', 'published', 'expired', 'archived')",
            name="broadcasts_publication_status_check",
        ),
        Index("idx_broadcasts_publication", "school_id", "publication_status", "published_at"),
    )


class BroadcastAttachment(AuditColumnsMixin, Base):
    """An authorized file attached to a school announcement."""

    __tablename__ = "broadcast_attachments"

    attachment_id = Column(Integer, primary_key=True)
    broadcast_id = Column(
        Integer, ForeignKey("broadcasts.broadcast_id", ondelete="CASCADE"), nullable=False
    )
    school_id = Column(
        Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False
    )
    original_name = Column(String(255), nullable=False)
    storage_key = Column(String(255), nullable=False)
    content_type = Column(String(100), nullable=False)
    size_bytes = Column(Integer, nullable=False, default=0)
    uploaded_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        Index("idx_broadcast_attachments_broadcast", "broadcast_id", "is_active"),
    )


class TeacherNotification(AuditColumnsMixin, Base):
    """A teacher-owned inbox item. Read state belongs to the recipient only."""

    __tablename__ = "teacher_notifications"

    notification_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    recipient_user_id = Column(
        Integer, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    category = Column(String(30), nullable=False, default="general", server_default="general")
    title = Column(String(200), nullable=False)
    message = Column(Text, nullable=False)
    source_module = Column(String(40))
    source_type = Column(String(40))
    source_event_key = Column(String(255))
    deep_link = Column(String(255))
    priority = Column(String(20), nullable=False, default="normal", server_default="normal")
    read_at = Column(DateTime)
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        Index("idx_teacher_notification_recipient", "recipient_user_id", "read_at", "created_at"),
        Index(
            "uq_teacher_notification_event",
            "recipient_user_id", "source_event_key",
            unique=True,
            sqlite_where=text("source_event_key IS NOT NULL"),
            postgresql_where=text("source_event_key IS NOT NULL"),
        ),
    )


class ParentNotification(AuditColumnsMixin, Base):
    """One parent-facing communication record.

    Read state lives on this row because every notification is generated for a
    specific parent. Delivery state is tracked separately in
    ParentNotificationDelivery so a failed email never flips an in-app item to
    "read", and vice versa.
    """

    __tablename__ = "parent_notifications"

    notification_id = Column(Integer, primary_key=True)
    school_id = Column(
        Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False
    )
    recipient_user_id = Column(
        Integer, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    parent_id = Column(
        Integer, ForeignKey("parents.parent_id", ondelete="CASCADE"), nullable=False
    )
    student_id = Column(
        Integer, ForeignKey("students.student_id", ondelete="SET NULL"), nullable=True
    )
    category = Column(String(30), nullable=False, default="general", server_default="general")
    title = Column(String(200), nullable=False)
    message = Column(Text, nullable=False)
    priority = Column(String(20), nullable=False, default="normal", server_default="normal")
    source_module = Column(String(40), nullable=False)
    source_type = Column(String(60), nullable=False)
    source_event_key = Column(String(255), nullable=False)
    deep_link = Column(String(500), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    read_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        UniqueConstraint(
            "school_id",
            "recipient_user_id",
            "source_type",
            "source_event_key",
            name="uq_parent_notification_event",
        ),
        Index("idx_parent_notifications_inbox", "school_id", "recipient_user_id", "created_at"),
        Index("idx_parent_notifications_unread", "recipient_user_id", "read_at"),
        CheckConstraint(
            "category IN ('attendance', 'transport', 'academics', 'leave', "
            "'gallery', 'fees', 'general', 'announcement', 'events')",
            name="parent_notifications_category_check",
        ),
        CheckConstraint(
            "priority IN ('normal', 'important', 'urgent')",
            name="parent_notifications_priority_check",
        ),
    )


class ParentNotificationDelivery(AuditColumnsMixin, Base):
    """Per-channel delivery attempt for a parent notification."""

    __tablename__ = "parent_notification_deliveries"

    delivery_id = Column(Integer, primary_key=True)
    notification_id = Column(
        Integer,
        ForeignKey("parent_notifications.notification_id", ondelete="CASCADE"),
        nullable=False,
    )
    school_id = Column(
        Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False
    )
    channel = Column(String(20), nullable=False)
    status = Column(String(20), nullable=False, default="queued", server_default="queued")
    attempts = Column(Integer, nullable=False, default=0)
    provider_reference = Column(String(255), nullable=True)
    last_attempt_at = Column(DateTime, nullable=True)
    delivered_at = Column(DateTime, nullable=True)
    failure_reason = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("notification_id", "channel", name="uq_parent_notification_delivery"),
        Index("idx_parent_notification_delivery_queue", "status", "last_attempt_at"),
        CheckConstraint(
            "channel IN ('in_app', 'email', 'sms', 'push')",
            name="parent_notification_delivery_channel_check",
        ),
        CheckConstraint(
            "status IN ('queued', 'sent', 'delivered', 'failed')",
            name="parent_notification_delivery_status_check",
        ),
    )


class ParentNotificationPreference(AuditColumnsMixin, Base):
    """Parent-controlled optional delivery preferences.

    In-app records are always kept; preferences gate optional channels. Safety
    and urgent categories are enforced independently in the notification
    service and cannot be disabled here.
    """

    __tablename__ = "parent_notification_preferences"

    preference_id = Column(Integer, primary_key=True)
    school_id = Column(
        Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False
    )
    parent_id = Column(
        Integer, ForeignKey("parents.parent_id", ondelete="CASCADE"), nullable=False
    )
    user_id = Column(Integer, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False)
    category = Column(String(30), nullable=False)
    channel = Column(String(20), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("parent_id", "category", "channel", name="uq_parent_notification_pref"),
        Index("idx_parent_notification_prefs", "school_id", "parent_id"),
        CheckConstraint(
            "channel IN ('in_app', 'email', 'sms', 'push')",
            name="parent_notification_pref_channel_check",
        ),
    )


class AnnouncementAcknowledgement(AuditColumnsMixin, Base):
    """A parent's acknowledgement of an announcement that requires it."""

    __tablename__ = "announcement_acknowledgements"

    acknowledgement_id = Column(Integer, primary_key=True)
    broadcast_id = Column(
        Integer, ForeignKey("broadcasts.broadcast_id", ondelete="CASCADE"), nullable=False
    )
    parent_id = Column(
        Integer, ForeignKey("parents.parent_id", ondelete="CASCADE"), nullable=False
    )
    school_id = Column(
        Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False
    )
    user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    acknowledged_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("broadcast_id", "parent_id", name="uq_announcement_ack"),
        Index("idx_announcement_ack_school_parent", "school_id", "parent_id"),
    )


class Media(AuditColumnsMixin, Base):
    __tablename__ = "media"

    media_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="SET NULL"))
    title = Column(String(150), nullable=False)
    posted_by = Column(String(100), nullable=False)
    icon = Column(String(10))
    # Who uploaded this, as a user id. posted_by is only a display label and
    # cannot answer "is this mine?": two teachers can share a name, and a name
    # can change after the upload. NULL for rows written before this column
    # existed -- those stay admin-only rather than being guessed at.
    uploader_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    # Gallery media file. file_url is the API path to the stored file; kind is
    # either "image" or "video" (NULL for legacy text-only album rows).
    file_url = Column(String(255))
    media_kind = Column(String(10))
    # Redesigned parent gallery metadata. Nullable defaults keep every legacy
    # row readable: NULL publication/visibility means published for parents.
    description = Column(String(500))
    thumbnail_url = Column(String(255))
    duration_seconds = Column(Integer)
    album_id = Column(Integer, ForeignKey("gallery_albums.album_id", ondelete="SET NULL"))
    visibility = Column(String(20), nullable=False, default="parents", server_default="parents")
    publication_status = Column(
        String(20), nullable=False, default="published", server_default="published"
    )
    allow_download = Column(Boolean, nullable=False, default=True, server_default="true")
    # Only set when the row actually becomes parent-visible. Legacy rows fall
    # back to created_at for display and sorting.
    published_at = Column(DateTime)
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    @property
    def preview_url(self) -> str | None:
        """Signed, short-lived URL for browser previews.

        The stored ``file_url`` is an internal key: /media/files requires a
        signature, so read models derive the capability here instead of
        exposing an unsigned, indefinitely reusable link.
        """
        from common.storage import signed_media_url

        return signed_media_url(self.media_id, self.school_id, self.file_url)

    __table_args__ = (
        Index("idx_gallery_media_school_published", "school_id", "is_active", "created_at"),
        Index("idx_gallery_media_album", "album_id"),
        CheckConstraint(
            "visibility IN ('parents', 'private', 'staff')",
            name="ck_gallery_media_visibility",
        ),
        CheckConstraint(
            "publication_status IN ('published', 'draft', 'archived')",
            name="ck_gallery_media_publication",
        ),
    )


class GalleryCategory(AuditColumnsMixin, Base):
    """A school-managed gallery category, never a hardcoded frontend list."""

    __tablename__ = "gallery_categories"

    category_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(80), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        UniqueConstraint("school_id", "name", name="uq_gallery_category_school_name"),
        Index("idx_gallery_category_school", "school_id", "is_active"),
    )


class GalleryAlbum(AuditColumnsMixin, Base):
    """A real album record; replaces the old client-side title grouping."""

    __tablename__ = "gallery_albums"

    album_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    title = Column(String(150), nullable=False)
    description = Column(String(500))
    # cover_media_id is intentionally not an FK: media points back to albums,
    # and a cycle would break create_all on the SQLite test schema.
    cover_media_id = Column(Integer)
    category_id = Column(
        Integer, ForeignKey("gallery_categories.category_id", ondelete="SET NULL")
    )
    event_date = Column(Date)
    academic_year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="SET NULL"))
    visibility = Column(String(20), nullable=False, default="parents", server_default="parents")
    publication_status = Column(
        String(20), nullable=False, default="published", server_default="published"
    )
    created_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    published_at = Column(DateTime)
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        Index("idx_gallery_album_school_published", "school_id", "is_active", "event_date"),
        CheckConstraint(
            "visibility IN ('parents', 'private', 'staff')",
            name="ck_gallery_album_visibility",
        ),
        CheckConstraint(
            "publication_status IN ('published', 'draft', 'archived')",
            name="ck_gallery_album_publication",
        ),
    )


class GalleryMediaStudent(AuditColumnsMixin, Base):
    """Explicit, school-verified student appearance — never inferred from names."""

    __tablename__ = "gallery_media_students"

    id = Column(Integer, primary_key=True)
    media_id = Column(Integer, ForeignKey("media.media_id", ondelete="CASCADE"), nullable=False)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("media_id", "student_id", name="uq_gallery_media_student"),
        Index("idx_gallery_media_student_school", "school_id", "student_id"),
    )


class LearningResource(AuditColumnsMixin, Base):
    """Teacher-uploaded learning material, scoped to one school/class."""

    __tablename__ = "learning_resources"

    resource_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    uploader_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    title = Column(String(150), nullable=False)
    description = Column(String(500))
    category = Column(String(80), nullable=False)
    subject_id = Column(Integer, ForeignKey("subjects.subject_id", ondelete="SET NULL"))
    class_id = Column(Integer, ForeignKey("classes.class_id", ondelete="SET NULL"))
    academic_year_id = Column(Integer, ForeignKey("academic_years.year_id", ondelete="SET NULL"))
    visibility = Column(String(20), nullable=False, default="class", server_default="class")
    original_filename = Column(String(255), nullable=False)
    content_type = Column(String(100), nullable=False)
    file_size = Column(Integer, nullable=False)
    file_url = Column(String(255), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("idx_learning_resources_school_created", "school_id", "is_active", "created_at"),
        Index("idx_learning_resources_class", "school_id", "class_id", "is_active"),
        CheckConstraint("visibility IN ('class', 'private')", name="ck_learning_resource_visibility"),
        CheckConstraint("file_size > 0", name="ck_learning_resource_file_size"),
    )


class GalleryMediaReport(AuditColumnsMixin, Base):
    """Parent report queue for school administrators; parents cannot moderate."""

    __tablename__ = "gallery_media_reports"

    report_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    media_id = Column(Integer, ForeignKey("media.media_id", ondelete="CASCADE"), nullable=False)
    # ON DELETE SET NULL requires a nullable column: deleting a user must not
    # cascade away a report that staff still need to review.
    reported_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    reason = Column(String(40), nullable=False)
    description = Column(String(1000))
    status = Column(String(20), nullable=False, default="open", server_default="open")
    reviewed_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    reviewed_at = Column(DateTime)
    resolution = Column(String(500))
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("idx_gallery_report_school_status", "school_id", "status", "created_at"),
        Index(
            "idx_gallery_report_active",
            "school_id", "media_id", "reported_by",
            unique=True,
            sqlite_where=text("status IN ('open', 'in_review')"),
            postgresql_where=text("status IN ('open', 'in_review')"),
        ),
        CheckConstraint(
            "status IN ('open', 'in_review', 'resolved', 'dismissed')",
            name="ck_gallery_report_status",
        ),
    )


class BarterListing(AuditColumnsMixin, Base):
    """A school-scoped marketplace listing.

    `price` stays as the original display string for backwards compatibility
    with seeded listings; `price_amount` is the numeric value used for range
    filters and sorting. `is_active` is kept in sync with `status` so old
    callers that only know the flag keep working.
    """
    __tablename__ = "barter_listings"

    listing_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    # Identity is derived from the authenticated parent, never from the form.
    seller_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    title = Column(String(150), nullable=False)
    price = Column(String(20), nullable=False)
    icon = Column(String(10))
    listed_by = Column(String(100), nullable=False)
    description = Column(Text)
    category = Column(String(40))
    listing_type = Column(String(10), nullable=False, default="sale", server_default="sale")
    condition = Column(String(20))
    price_amount = Column(Numeric(12, 2))
    negotiable = Column(Boolean, nullable=False, default=False, server_default="false")
    exchange_item = Column(String(150))
    exchange_preferences = Column(Text)
    pickup_location = Column(String(120))
    availability_notes = Column(Text)
    status = Column(String(12), nullable=False, default="active", server_default="active")
    expires_at = Column(DateTime)
    views = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        CheckConstraint(
            "listing_type IN ('sale', 'exchange', 'free')",
            name="barter_listings_type_check",
        ),
        CheckConstraint(
            "status IN ('draft', 'active', 'reserved', 'completed', 'withdrawn', 'expired')",
            name="barter_listings_status_check",
        ),
        Index("ix_barter_listings_school_status", "school_id", "status"),
    )


class BarterRequest(AuditColumnsMixin, Base):
    """An offer, purchase request or exchange proposal on a listing."""

    __tablename__ = "barter_requests"

    request_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    listing_id = Column(Integer, ForeignKey("barter_listings.listing_id", ondelete="CASCADE"), nullable=False)
    # Participant FKs are nullable to match ON DELETE SET NULL: history is
    # retained after a user is removed, and application checks still require a
    # verified participant on every write.
    requester_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    owner_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    request_type = Column(String(12), nullable=False, default="purchase", server_default="purchase")
    offered_price = Column(Numeric(12, 2))
    exchange_listing_id = Column(Integer, ForeignKey("barter_listings.listing_id", ondelete="SET NULL"))
    message = Column(Text)
    counter_price = Column(Numeric(12, 2))
    # Incremented on each counter-offer so acceptance can be bound to the
    # revision the requester reviewed, even under a concurrent re-counter.
    revision = Column(Integer, nullable=False, default=0, server_default="0")
    status = Column(String(12), nullable=False, default="pending", server_default="pending")
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint(
            "request_type IN ('purchase', 'offer', 'exchange', 'request')",
            name="barter_requests_type_check",
        ),
        CheckConstraint(
            "status IN ('pending', 'accepted', 'rejected', 'countered', 'withdrawn', 'completed')",
            name="barter_requests_status_check",
        ),
        Index("ix_barter_requests_school_listing", "school_id", "listing_id"),
        Index("ix_barter_requests_school_requester", "school_id", "requester_user_id"),
        # One live request per buyer/listing, including pending and countered
        # offers. The partial index lets terminal requests remain as history.
        Index(
            "idx_barter_requests_one_active",
            "school_id", "listing_id", "requester_user_id",
            unique=True,
            sqlite_where=text("status IN ('pending', 'countered', 'accepted')"),
            postgresql_where=text("status IN ('pending', 'countered', 'accepted')"),
        ),
        Index(
            "idx_barter_requests_one_accepted",
            "listing_id",
            unique=True,
            sqlite_where=text("status = 'accepted'"),
            postgresql_where=text("status = 'accepted'"),
        ),
        Index(
            "idx_barter_requests_one_accepted_offer",
            "exchange_listing_id",
            unique=True,
            sqlite_where=text("status = 'accepted' AND exchange_listing_id IS NOT NULL"),
            postgresql_where=text("status = 'accepted' AND exchange_listing_id IS NOT NULL"),
        ),
    )


class BarterTransaction(AuditColumnsMixin, Base):
    """Historical record of a completed or in-progress barter deal."""

    __tablename__ = "barter_transactions"

    transaction_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    listing_id = Column(Integer, ForeignKey("barter_listings.listing_id", ondelete="SET NULL"))
    request_id = Column(Integer, ForeignKey("barter_requests.request_id", ondelete="SET NULL"))
    seller_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    buyer_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    transaction_type = Column(String(12), nullable=False)
    final_price = Column(Numeric(12, 2))
    status = Column(String(12), nullable=False, default="pending", server_default="pending")
    seller_confirmed_at = Column(DateTime)
    buyer_confirmed_at = Column(DateTime)
    completed_at = Column(DateTime)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "transaction_type IN ('sale', 'exchange', 'free')",
            name="barter_transactions_type_check",
        ),
        CheckConstraint(
            "status IN ('pending', 'completed', 'cancelled')",
            name="barter_transactions_status_check",
        ),
        Index("ix_barter_transactions_school", "school_id", "created_at"),
    )


class BarterFavourite(AuditColumnsMixin, Base):
    __tablename__ = "barter_favourites"

    favourite_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False)
    listing_id = Column(Integer, ForeignKey("barter_listings.listing_id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("user_id", "listing_id", name="barter_favourites_user_listing_unique"),
        Index("ix_barter_favourites_school_user", "school_id", "user_id"),
    )


class BarterImage(AuditColumnsMixin, Base):
    """Reference to a file in the shared storage, scoped to a school.

    Listing images are attached only after the uploader and the school have
    been re-checked, and serving goes through an authenticated barter endpoint.
    """
    __tablename__ = "barter_images"

    image_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    listing_id = Column(Integer, ForeignKey("barter_listings.listing_id", ondelete="CASCADE"))
    uploader_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    file_url = Column(String(255), nullable=False)
    file_name = Column(String(255), nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        Index("ix_barter_images_school_listing", "school_id", "listing_id"),
    )


class BarterInquiry(AuditColumnsMixin, Base):
    """A listing-specific conversation between two parents in one school."""

    __tablename__ = "barter_inquiries"

    inquiry_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    listing_id = Column(Integer, ForeignKey("barter_listings.listing_id", ondelete="CASCADE"), nullable=False)
    sender_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    recipient_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    status = Column(String(10), nullable=False, default="open", server_default="open")
    messages = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("status IN ('open', 'closed')", name="barter_inquiries_status_check"),
        Index("ix_barter_inquiries_school", "school_id", "updated_at"),
    )


class BarterReport(AuditColumnsMixin, Base):
    __tablename__ = "barter_reports"

    report_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    listing_id = Column(Integer, ForeignKey("barter_listings.listing_id", ondelete="CASCADE"), nullable=False)
    reporter_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    reason = Column(String(40), nullable=False)
    details = Column(Text)
    status = Column(String(12), nullable=False, default="open", server_default="open")
    created_at = Column(DateTime, server_default=func.now())


class Activity(AuditColumnsMixin, Base):
    __tablename__ = "activities"

    activity_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    tag = Column(String(30), nullable=False)
    title = Column(String(150), nullable=False)
    description = Column(Text)
    published_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")


# ============================================================================
# 9. SCHOOL WEBSITE BUILDER
# ============================================================================

class WebsiteBuilderSite(AuditColumnsMixin, Base):
    __tablename__ = "website_builder_sites"

    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), primary_key=True)
    draft = Column(JSONB, nullable=False)
    published = Column(JSONB)
    published_at = Column(DateTime)

class WebsiteQuery(AuditColumnsMixin, Base):
    __tablename__ = "website_queries"

    query_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(120), nullable=False)
    email = Column(String(254), nullable=False)
    message = Column(Text, nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    # Admin review state for the contact-form workflow. 'open' until the
    # school responds (then 'responded') or marks it done ('resolved'); the
    # school's reply text lives alongside so the admin list can show it.
    review_status = Column(String(12), nullable=False, default="open", server_default="open")
    response_body = Column(Text)
    responded_at = Column(DateTime)

    __table_args__ = (
        CheckConstraint("review_status IN ('open', 'responded', 'resolved')"),
        Index("ix_website_queries_school_status", "school_id", "review_status"),
    )


class WebsiteVersion(AuditColumnsMixin, Base):
    """Immutable snapshot of a school website at the moment of publication.

    The builder's working draft lives on `website_builder_sites.draft`; every
    `POST /builder/publish` freezes the current draft into its own numbered
    row here. Versions are numbered per school (1, 2, 3, ...) in deploy order,
    so the admin "version history" panel can list, preview and restore
    deployments server-side instead of in per-browser localStorage.
    """
    __tablename__ = "website_versions"

    version_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    version_number = Column(Integer, nullable=False)
    content = Column(JSON, nullable=False)
    published_at = Column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("school_id", "version_number"),
        Index("ix_website_versions_school_number", "school_id", "version_number"),
    )


# ============================================================================
# 12. ACCOUNTS
# ============================================================================
# One row per person per calendar month. `month` is a 'YYYY-MM' string rather
# than a date because the admin view is a six-column month grid, and a month
# bucket has no meaningful day. The unique constraints make a second payment
# for the same month an overwrite rather than a duplicate row, which is what
# the grid expects: one figure per cell.
#
# Both tables keep their own school_id even though staff and students are
# already school-scoped. It is denormalised on purpose: the accounts read is a
# single grouped query filtered by school, and it makes the ownership check on
# write explicit rather than something a join has to be trusted for.

class StaffSalary(AuditColumnsMixin, Base):
    __tablename__ = "staff_salaries"

    salary_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    staff_id = Column(Integer, ForeignKey("staff.staff_id", ondelete="CASCADE"), nullable=False)
    month = Column(String(7), nullable=False)
    # Numeric, not Float: money does not belong in binary floating point.
    # `amount` remains the net figure the accounts grid has always written.
    amount = Column(Numeric(12, 2), nullable=False)
    # Optional payslip breakdown. These are NULL for rows recorded before the
    # My Reports redesign and for schools that only track a net figure. The
    # report shows them only when present and never invents a split.
    basic_salary = Column(Numeric(12, 2))
    allowances = Column(Numeric(12, 2))
    deductions = Column(Numeric(12, 2))
    gross_salary = Column(Numeric(12, 2))
    paid_on = Column(Date)
    note = Column(String(200))

    __table_args__ = (
        UniqueConstraint("staff_id", "month"),
        Index("ix_staff_salaries_school_staff_month", "school_id", "staff_id", "month"),
    )


class StudentFee(AuditColumnsMixin, Base):
    __tablename__ = "student_fees"

    fee_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    student_id = Column(Integer, ForeignKey("students.student_id", ondelete="CASCADE"), nullable=False)
    month = Column(String(7), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    paid_on = Column(Date)
    note = Column(String(200))

    __table_args__ = (
        UniqueConstraint("student_id", "month"),
    )


# ============================================================================
# 13. PLATFORM USERS / AUTH
# ============================================================================

class User(AuditColumnsMixin, Base):
    __tablename__ = "users"

    user_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"))
    role = Column(String(10), nullable=False)
    username = Column(String(100), unique=True, nullable=False)
    email = Column(String(255))
    # Profile photo URL for the account itself. Person-specific photos do not
    # exist on staff/parents, and master/submaster have no person row at all,
    # so the avatar belongs to the login row. NULL means "no photo": the UI
    # falls back to the account's initials.
    avatar_url = Column(String(255))
    password_hash = Column(String(255), nullable=False)
    linked_person_id = Column(Integer)
    password_reset_token = Column(String(255))
    password_reset_token_expires_at = Column(DateTime)
    last_login = Column(DateTime)
    created_at = Column(DateTime, server_default=func.now())
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    admin_credentials_pending = Column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    __table_args__ = (
        Index("users_lower_username_idx", func.lower(username)),
        Index("users_lower_email_idx", func.lower(email)),
    )


class Pilot(AuditColumnsMixin, Base):
    """Driver-specific extension of a staff member.

    A pilot row exists only for staff who drive, and holds just the fields a
    generic staff row should not carry. Every personal detail (name, phone,
    addresses, aadhaar) lives on the linked staff row. Because each row holds
    at most one route_id, the driver<->route relationship is 1:1.
    """

    __tablename__ = "pilots"

    pilot_id = Column(Integer, primary_key=True)
    staff_id = Column(Integer, ForeignKey("staff.staff_id", ondelete="CASCADE"), nullable=False, unique=True)
    license_expiry = Column(Date)
    route_id = Column(
        Integer, ForeignKey("routes.route_id", ondelete="SET NULL"), unique=True
    )
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    staff = relationship("Staff", uselist=False, viewonly=True)
    route = relationship(
        "Route", uselist=False, viewonly=True, back_populates="pilot"
    )


class StaffAttendance(AuditColumnsMixin, Base):
    """Dated attendance for any staff member (teacher, pilot, admin, staff).

    Replaces the denormalised teachers.attendance_status column, which could
    only ever hold one current value per teacher.
    """

    __tablename__ = "staff_attendance"

    attendance_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    staff_id = Column(Integer, ForeignKey("staff.staff_id", ondelete="CASCADE"), nullable=False)
    date = Column(Date, nullable=False)
    status = Column(String(10), nullable=False)
    check_in = Column(Time)
    check_out = Column(Time)
    remarks = Column(String(255))
    # Whoever marked the row. An admin accounts for staff attendance, so this
    # points at the login rather than at a teacher record.
    marked_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    modified_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))

    __table_args__ = (
        UniqueConstraint("staff_id", "date"),
        CheckConstraint(
            "status IN ('Present','Absent','On leave','Half day')",
            name="staff_attendance_status_check",
        ),
    )


# ============================================================================
# SUPPORT / HELP DESK
# ============================================================================

class SupportTicket(AuditColumnsMixin, Base):
    """An issue a school admin raises for the master admin to handle.

    A ticket belongs to exactly one school and is opened by an admin of that
    school. The master admin sees every school's tickets; an admin only ever
    sees their own school's. The conversation itself lives on
    SupportTicketMessage, so the ticket row stays a small, listable summary.

    `created_by_name` is denormalised at open time (matching leave_requests):
    the display name is resolved from the linked staff row server-side, so a
    ticket keeps reading sensibly even if the account is later removed.
    """

    __tablename__ = "support_tickets"

    ticket_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    created_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    created_by_name = Column(String(100), nullable=False)
    subject = Column(String(200), nullable=False)
    category = Column(String(60), nullable=True)
    status = Column(String(20), nullable=False, default="Open", server_default="Open")
    created_at = Column(DateTime, server_default=func.now())

    messages = relationship(
        "SupportTicketMessage",
        back_populates="ticket",
        cascade="all, delete-orphan",
        order_by="SupportTicketMessage.created_at",
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('Open','In progress','Assigned','Completed','Cancelled')",
            name="support_tickets_status_check",
        ),
    )


class SupportTicketMessage(AuditColumnsMixin, Base):
    """One turn in a ticket's conversation, including the opening message.

    `author_role` is the account role that wrote it ('admin', 'master' or
    'submaster'), so the thread reads as two parties rather than as a pile of
    bodies. The name is denormalised for the same reason as the ticket's
    `created_by_name`.

    `attachments` is a JSON list of URL strings minted by the existing upload
    endpoints; support stores references only and never owns the files.
    """

    __tablename__ = "support_ticket_messages"

    message_id = Column(Integer, primary_key=True)
    ticket_id = Column(Integer, ForeignKey("support_tickets.ticket_id", ondelete="CASCADE"), nullable=False)
    author_user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    author_role = Column(String(20), nullable=False)
    author_name = Column(String(100), nullable=False)
    body = Column(Text, nullable=False)
    attachments = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime, server_default=func.now())

    ticket = relationship("SupportTicket", back_populates="messages")

    __table_args__ = (
        CheckConstraint(
            "author_role IN ('admin','master','submaster','subadmin')",
            name="support_ticket_messages_role_check",
        ),
    )


class EmailDelivery(AuditColumnsMixin, Base):
    """Durable record of one logical outbound email.

    One row per logical message (keyed by payload hash within the
    idempotency window), so a retry after an ambiguous failure reuses the row
    instead of creating a duplicate, and every send ends in an explicit state
    the platform is allowed to report:

    - ``Pending``: recorded and waiting for an SMTP attempt.
    - ``Sending``: claimed by one sender; a stale claim can be recovered.
    - ``Sent``: accepted by the SMTP server; never re-sent automatically.
    - ``Failed``: rejected; kept for bounded opportunistic retry and audit.

    The body is stored so retries resend the exact same message; flows whose
    bodies carry live secrets (password-reset OTPs, temporary credentials)
    deliberately bypass the outbox and send directly.
    """

    __tablename__ = "email_deliveries"

    delivery_id = Column(Integer, primary_key=True)
    idempotency_key = Column(String(64), nullable=False, unique=True)
    recipients = Column(String(512), nullable=False)
    subject = Column(String(512), nullable=False)
    body_text = Column(Text, nullable=False)
    body_html = Column(Text)
    state = Column(String(16), nullable=False, default="Pending")
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(String(256))
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now())
    sent_at = Column(DateTime)

    __table_args__ = (
        CheckConstraint(
            "state IN ('Pending', 'Sending', 'Sent', 'Failed')",
            name="email_deliveries_state_check",
        ),
    )


# Register the audit stamper so every process importing the models configures
# the modified_by/modified_at listener before the first flush.
import common.audit  # noqa: E402,F401


# ============================================================================
# BILLING — platform invoices and immutable snapshots
# ============================================================================

class SchoolBillingConfig(AuditColumnsMixin, Base):
    __tablename__ = "school_billing_configs"

    config_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"), nullable=False)
    billing_cycle = Column(String(12), nullable=False, default="monthly", server_default="monthly")
    billing_months = Column(Integer, nullable=False, default=1, server_default="1")
    per_student_monthly_rate = Column(Numeric(12, 2), nullable=False, default=10, server_default="10")
    minimum_monthly_charge = Column(Numeric(12, 2), nullable=False, default=1000, server_default="1000")
    gst_rate = Column(Numeric(6, 3))
    is_enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    effective_from = Column(Date, nullable=False, server_default=func.current_date())
    created_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    updated_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("school_id", "effective_from", name="uq_school_billing_configs_school_effective"),
        CheckConstraint("billing_cycle IN ('monthly', 'quarterly', 'yearly')", name="school_billing_cycle_check"),
        CheckConstraint("billing_months IN (1, 3, 12)", name="school_billing_months_check"),
        CheckConstraint("(billing_cycle = 'monthly' AND billing_months = 1) OR (billing_cycle = 'quarterly' AND billing_months = 3) OR (billing_cycle = 'yearly' AND billing_months = 12)", name="school_billing_cycle_duration_check"),
        CheckConstraint("per_student_monthly_rate >= 10", name="school_billing_rate_min_check"),
        CheckConstraint("minimum_monthly_charge >= 1000", name="school_billing_min_charge_check"),
        CheckConstraint("gst_rate IS NULL OR gst_rate >= 0", name="school_billing_gst_nonnegative_check"),
    )


class BillingSupplierConfig(AuditColumnsMixin, Base):
    __tablename__ = "billing_supplier_config"

    config_id = Column(Integer, primary_key=True, default=1)
    supplier_name = Column(String(180), nullable=False)
    supplier_address = Column(String(500), nullable=False)
    supplier_state = Column(String(80), nullable=False)
    supplier_state_code = Column(String(2))
    supplier_gstin = Column(String(15))
    default_gst_rate = Column(Numeric(6, 3), nullable=False, default=18, server_default="18")
    updated_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("config_id = 1", name="billing_supplier_singleton_check"),
        CheckConstraint("default_gst_rate >= 0", name="billing_supplier_gst_nonnegative_check"),
    )


class BillingInvoice(AuditColumnsMixin, Base):
    __tablename__ = "billing_invoices"

    invoice_id = Column(Integer, primary_key=True)
    invoice_number = Column(String(40), nullable=False, unique=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="RESTRICT"), nullable=False)
    invoice_date = Column(Date, nullable=False)
    due_date = Column(Date, nullable=False)
    period_start = Column(Date, nullable=False)
    period_end = Column(Date, nullable=False)
    billing_cycle = Column(String(12), nullable=False)
    billing_months = Column(Integer, nullable=False)
    student_count_snapshot = Column(Integer, nullable=False)
    per_student_rate_snapshot = Column(Numeric(12, 2), nullable=False)
    student_charge_snapshot = Column(Numeric(12, 2), nullable=False)
    minimum_monthly_charge_snapshot = Column(Numeric(12, 2), nullable=False)
    monthly_charge_snapshot = Column(Numeric(12, 2), nullable=False)
    taxable_amount = Column(Numeric(14, 2), nullable=False)
    gst_rate_snapshot = Column(Numeric(6, 3), nullable=False)
    gst_type = Column(String(8), nullable=False)
    cgst_rate = Column(Numeric(6, 3), nullable=False, default=0, server_default="0")
    cgst_amount = Column(Numeric(14, 2), nullable=False, default=0, server_default="0")
    sgst_rate = Column(Numeric(6, 3), nullable=False, default=0, server_default="0")
    sgst_amount = Column(Numeric(14, 2), nullable=False, default=0, server_default="0")
    igst_rate = Column(Numeric(6, 3), nullable=False, default=0, server_default="0")
    igst_amount = Column(Numeric(14, 2), nullable=False, default=0, server_default="0")
    total_gst = Column(Numeric(14, 2), nullable=False)
    total_amount = Column(Numeric(14, 2), nullable=False)
    school_snapshot = Column(JSON, nullable=False)
    supplier_snapshot = Column(JSON, nullable=False)
    created_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("school_id", "period_start", "period_end", name="billing_invoice_school_period_unique"),
        CheckConstraint("period_end >= period_start", name="billing_invoice_period_check"),
        CheckConstraint("student_count_snapshot >= 0", name="billing_invoice_student_count_check"),
        CheckConstraint("total_amount = taxable_amount + total_gst", name="billing_invoice_total_check"),
        Index("idx_billing_invoice_school_due", "school_id", "due_date"),
        Index("idx_billing_invoice_period", "period_start", "period_end"),
    )


class BillingPayment(AuditColumnsMixin, Base):
    __tablename__ = "billing_payments"

    payment_id = Column(Integer, primary_key=True)
    invoice_id = Column(Integer, ForeignKey("billing_invoices.invoice_id", ondelete="RESTRICT"), nullable=False)
    amount = Column(Numeric(14, 2), nullable=False)
    payment_date = Column(Date, nullable=False)
    payment_reference = Column(String(120))
    remarks = Column(String(500))
    recorded_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("amount > 0", name="billing_payment_amount_positive_check"),
        Index("idx_billing_payment_invoice", "invoice_id"),
        # A payment reference identifies a submission, so only referenced
        # payments can be duplicates: two unreferenced cash payments of the same
        # amount on the same day are separate receipts and must both persist.
        Index(
            "uq_billing_payment_reference", "invoice_id", "payment_date", "amount", "payment_reference",
            unique=True,
            postgresql_where=text("payment_reference IS NOT NULL"),
            sqlite_where=text("payment_reference IS NOT NULL"),
        ),
    )


class BillingInvoiceSequence(AuditColumnsMixin, Base):
    __tablename__ = "billing_invoice_sequences"

    financial_year = Column(String(7), primary_key=True)
    last_number = Column(Integer, nullable=False, default=0, server_default="0")


class BillingAuditLog(AuditColumnsMixin, Base):
    __tablename__ = "billing_audit_logs"

    audit_id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.school_id", ondelete="CASCADE"))
    invoice_id = Column(Integer, ForeignKey("billing_invoices.invoice_id", ondelete="SET NULL"))
    action = Column(String(40), nullable=False)
    old_value = Column(JSON)
    new_value = Column(JSON)
    performed_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"))
    performed_role = Column(String(20), nullable=False)
    performed_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (Index("idx_billing_audit_school_time", "school_id", "performed_at"),)
