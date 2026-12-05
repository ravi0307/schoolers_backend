from __future__ import annotations
from datetime import date, datetime, time

from pydantic import BaseModel


class SchoolOverview(BaseModel):
    school_id: int
    teachers: int
    staff: int
    students: int
    parents: int
    classes: int
    pending_leave_requests: int
    active_routes: int


class ClassAttendanceTrendPoint(BaseModel):
    date: str
    present: int
    absent: int


# ---- Per-student report ----
#
# There are no exam, grade or result tables anywhere in the system. `marks`
# stores one raw 0-100 score per subject per term, and `term` is free text
# rather than a foreign key to a term table. So this report reports what is
# actually stored -- scores, and an average computed from them -- and
# deliberately offers no grade letter, pass/fail or rank. Those would be
# invented thresholds, and a report card that disagrees with the school's own
# grading is worse than one that admits there are no grades in the system.


class Guardian(BaseModel):
    parent_id: int
    name: str
    relationship: str | None = None
    phone: str | None = None
    email: str | None = None
    address: str | None = None
    emergency_number: str | None = None


class ReportStudent(BaseModel):
    student_id: int
    name: str
    admission_no: str
    roll_number: str | None = None
    class_id: int
    class_name: str | None = None
    date_of_birth: str | None = None
    gender: str | None = None
    photo_url: str | None = None
    # The source module owns document uploads; the report only lists what is
    # already attached, never accepts new files.
    documents: list[str] = []
    # `created_at` is the only admission-ish date in the schema; there is no
    # admission_date column. Exposed as recorded_on rather than pretending.
    recorded_on: str | None = None
    guardians: list[Guardian] = []


class SubjectMark(BaseModel):
    subject_id: int
    subject_name: str | None = None
    # A subject nobody has scored yet has no mark; it is not a zero.
    score: int | None = None
    # Session rows carry the paper's maximum; legacy rows were scored out of
    # 100. Null only when the source row genuinely has no maximum.
    max_marks: int | None = None
    percentage: float | None = None


class TermMarks(BaseModel):
    term: str
    subjects: list[SubjectMark] = []
    # Mean of the recorded scores. Null when the term has no marks at all,
    # which is different from an average of zero.
    average: float | None = None
    graded_subjects: int = 0
    # How many active subjects the school teaches, so the report can say
    # "3 of 6 subjects graded" instead of implying six straight As.
    total_subjects: int = 0
    # Sums over marks that carry a maximum; null when no row can be totalled.
    total_obtained: float | None = None
    total_max: int | None = None
    percentage: float | None = None


class AttendanceDay(BaseModel):
    date: str
    status: str


class ReportAttendance(BaseModel):
    present: int = 0
    absent: int = 0
    marked_days: int = 0
    # Null when nothing was ever marked, so the UI can say "no records" rather
    # than dividing by zero and reporting a perfect 100%.
    percentage: float | None = None
    from_date: str | None = None
    to_date: str | None = None
    recent: list[AttendanceDay] = []
    # The full day list for the selected reporting period, so the preview can
    # draw a calendar without a second request. Student attendance has no
    # leave/half-day statuses; they are always zero.
    days: list[AttendanceDay] = []
    on_leave: int = 0
    half_day: int = 0


class ReportGrade(BaseModel):
    label: str
    description: str | None = None


class ReportExamSubject(BaseModel):
    subject_id: int
    subject_name: str
    score: int | None = None
    max_marks: int | None = None
    percentage: float | None = None
    assessment_status: str = "present"
    # Only present when the examination pins a grade scale that defines a
    # matching band (or the row carries a configured grade level).
    grade: ReportGrade | None = None


class ReportExam(BaseModel):
    """One examination as it appears in a student's report.

    Session marks are the only rows that belong to an examination; legacy
    term marks have no exam to attach to and stay in `marks_by_term`.
    """
    exam_id: int
    name: str
    year_id: int
    year_name: str | None = None
    type_name: str | None = None
    result_format: str = "marks"
    status: str = "published"
    start_date: str | None = None
    end_date: str | None = None
    subjects: list[ReportExamSubject] = []
    obtained: float | None = None
    possible: int | None = None
    percentage: float | None = None
    subjects_counted: int = 0
    subjects_total: int = 0
    incomplete: bool = False
    # Resolved from the exam's configured scale; never invented.
    grade: ReportGrade | None = None


class StudentReport(BaseModel):
    student: ReportStudent
    terms: list[str] = []
    marks_by_term: list[TermMarks] = []
    examinations: list[ReportExam] = []
    attendance: ReportAttendance


# ---- Per-staff report ----
#
# The mirror of the student report for the people who get paid. There is no
# designation field, no hire date and no payroll abstract anywhere; `role_title`
# (or `role`) is the closest thing to a designation, `created_at` is the only
# join-ish date, and salary is whatever StaffSalary rows exist. So the report
# reports that: a designation, a recorded-on date, and the actual amounts with
# their paid dates -- and it never invents a title, an enrolment date or a
# "salary band".


class ReportStaff(BaseModel):
    staff_id: int
    name: str
    role: str
    role_title: str | None = None
    person_type: str
    designation: str | None = None
    phone: str | None = None
    email: str | None = None
    date_of_birth: str | None = None
    gender: str | None = None
    marital_status: str | None = None
    present_address: str | None = None
    permanent_address: str | None = None
    aadhaar_card: str | None = None
    emergency_number: str | None = None
    driving_license: str | None = None
    is_active: bool = True
    # `created_at` is the closest thing to an admission date the staff table
    # has; exposed as recorded_on rather than pretending it is a hire date.
    recorded_on: str | None = None


class SalaryRecord(BaseModel):
    month: str
    amount: float
    # The date the figure was actually paid, which the accounts grid shows too.
    paid_on: str | None = None
    note: str | None = None


class ReportSalary(BaseModel):
    # The rolling window the grid calls "the last six months"; every slot
    # without a payment is an outstanding month.
    window: list[str] = []
    window_size: int = 0
    records: list[SalaryRecord] = []
    months_paid: int = 0
    outstanding_months: int = 0
    total_paid: float = 0.0
    # Null when no payment is on record, which is different from 0.
    average_monthly: float | None = None
    from_month: str | None = None
    to_month: str | None = None


class StaffAttendanceDay(BaseModel):
    date: str
    status: str
    check_in: str | None = None
    check_out: str | None = None
    # The note whoever marked the day left against it, when there was one.
    remarks: str | None = None


class StaffReportAttendance(BaseModel):
    present: int = 0
    absent: int = 0
    on_leave: int = 0
    half_day: int = 0
    marked_days: int = 0
    # Null when nothing was ever marked, never a fake 100%.
    percentage: float | None = None
    from_date: str | None = None
    to_date: str | None = None
    recent: list[StaffAttendanceDay] = []
    # Every marked day in the selected period, for the preview's calendar.
    days: list[StaffAttendanceDay] = []


class StaffSelfAttendance(StaffReportAttendance):
    """The same counters, plus an uncapped day list.

    `days` is every marked day rather than the admin report's 30-day `recent`,
    narrowed to `month` when one is given. Because the counters are scoped the
    same way as the list, the percentage always describes the rows on screen --
    with no filter that is the whole register, and with one it is that month.
    """
    month: str | None = None
    days: list[StaffAttendanceDay] = []


class StaffSelfStaff(BaseModel):
    """Just enough identity to label the section; the profile already shows
    the caller's own name, role and email from /auth/me."""
    staff_id: int
    name: str
    role: str
    role_title: str | None = None
    person_type: str
    designation: str | None = None


class StaffSelfSummary(BaseModel):
    staff: StaffSelfStaff
    salary: ReportSalary
    attendance: StaffSelfAttendance


class StaffReport(BaseModel):
    staff: ReportStaff
    salary: ReportSalary
    attendance: StaffReportAttendance


# ---- Reporting dashboard and paginated lists ------------------------------
#
# Everything below is derived server-side from rows the source modules already
# own (students, staff, classes, marks, attendance, fees, payroll). Nothing
# here is a new record or a separate reporting store; the models exist so the
# dashboard and the tables agree on one response shape.


class ReportYearOption(BaseModel):
    year_id: int
    name: str
    start_date: str
    end_date: str
    is_active: bool = True


class ReportClassOption(BaseModel):
    class_id: int
    name: str
    student_count: int = 0


class ReportExamOption(BaseModel):
    exam_id: int
    name: str
    year_id: int
    year_name: str | None = None
    status: str
    result_format: str
    grade_scale_id: int | None = None
    start_date: str | None = None
    end_date: str | None = None


class DashboardAttendance(BaseModel):
    percentage: float | None = None
    present: int = 0
    absent: int = 0
    marked_days: int = 0
    from_date: str | None = None
    to_date: str | None = None


class DashboardAcademic(BaseModel):
    percentage: float | None = None
    obtained: float | None = None
    possible: int | None = None
    marks_counted: int = 0
    students_assessed: int = 0
    exams_counted: int = 0
    incomplete_rows: int = 0
    from_date: str | None = None
    to_date: str | None = None


class ClassStrengthRow(BaseModel):
    class_id: int
    class_name: str
    students: int = 0
    male: int = 0
    female: int = 0
    other: int = 0


class GenderCount(BaseModel):
    gender: str
    count: int


class MonthlyCount(BaseModel):
    month: str
    count: int


class ClassAttendanceRow(BaseModel):
    class_id: int
    class_name: str
    present: int = 0
    absent: int = 0
    marked_days: int = 0
    percentage: float | None = None


class StudentAnalytics(BaseModel):
    by_class: list[ClassStrengthRow] = []
    gender: list[GenderCount] = []
    admissions_by_month: list[MonthlyCount] = []
    attendance_by_class: list[ClassAttendanceRow] = []


class ClassPerformanceRow(BaseModel):
    class_id: int
    class_name: str
    percentage: float | None = None
    obtained: float | None = None
    possible: int | None = None
    students_assessed: int = 0
    marks_counted: int = 0


class SubjectPerformanceRow(BaseModel):
    subject_id: int
    subject_name: str
    percentage: float | None = None
    obtained: float | None = None
    possible: int | None = None
    students_count: int = 0
    marks_counted: int = 0


class ExamPerformanceRow(BaseModel):
    exam_id: int
    exam_name: str
    year_id: int
    year_name: str | None = None
    result_format: str
    percentage: float | None = None
    obtained: float | None = None
    possible: int | None = None
    students_assessed: int = 0
    subjects_counted: int = 0


class AcademicAnalytics(BaseModel):
    by_class: list[ClassPerformanceRow] = []
    by_subject: list[SubjectPerformanceRow] = []
    by_exam: list[ExamPerformanceRow] = []


class DesignationCount(BaseModel):
    value: str
    count: int


class StaffAttendanceSummary(BaseModel):
    percentage: float | None = None
    present: int = 0
    absent: int = 0
    on_leave: int = 0
    half_day: int = 0
    marked_days: int = 0
    from_date: str | None = None
    to_date: str | None = None


class MonthlyAmount(BaseModel):
    month: str
    amount: float = 0.0
    payments: int = 0


class FeeSummary(BaseModel):
    total_recorded: float = 0.0
    payments_count: int = 0
    students_paid: int = 0
    from_month: str | None = None
    to_month: str | None = None
    monthly: list[MonthlyAmount] = []


class PayrollSummary(BaseModel):
    total_recorded: float = 0.0
    payments_count: int = 0
    staff_paid: int = 0
    from_month: str | None = None
    to_month: str | None = None
    monthly: list[MonthlyAmount] = []


class StaffAnalytics(BaseModel):
    total: int = 0
    active: int = 0
    by_designation: list[DesignationCount] = []
    attendance: StaffAttendanceSummary
    payroll: PayrollSummary


class DailyAttendanceRow(BaseModel):
    date: str
    present: int = 0
    absent: int = 0
    marked_days: int = 0
    percentage: float | None = None


class MonthlyAttendanceRow(BaseModel):
    month: str
    present: int = 0
    absent: int = 0
    marked_days: int = 0
    percentage: float | None = None


class AttendanceAnalytics(BaseModel):
    by_class: list[ClassAttendanceRow] = []
    daily: list[DailyAttendanceRow] = []
    monthly: list[MonthlyAttendanceRow] = []


class PaymentRow(BaseModel):
    kind: str
    person_id: int
    person_name: str
    month: str
    amount: float
    paid_on: str | None = None
    note: str | None = None


class FinancialAnalytics(BaseModel):
    fees: FeeSummary
    payroll: PayrollSummary
    recent_payments: list[PaymentRow] = []


class ReportDashboard(BaseModel):
    school_id: int
    students: int
    staff: int
    classes: int
    attendance: DashboardAttendance
    academic: DashboardAcademic
    academic_years: list[ReportYearOption] = []
    class_options: list[ReportClassOption] = []
    examinations: list[ReportExamOption] = []
    student_analytics: StudentAnalytics
    academic_analytics: AcademicAnalytics
    staff_analytics: StaffAnalytics
    attendance_analytics: AttendanceAnalytics
    financial_analytics: FinancialAnalytics


class StudentAcademicSummary(BaseModel):
    percentage: float | None = None
    obtained: float | None = None
    possible: int | None = None
    subjects_counted: int = 0
    subjects_total: int = 0
    exams_counted: int = 0
    incomplete: bool = False


class StudentReportRow(BaseModel):
    student_id: int
    name: str
    admission_no: str
    roll_number: str | None = None
    class_id: int
    class_name: str | None = None
    gender: str | None = None
    photo_url: str | None = None
    attendance: ReportAttendance
    academic: StudentAcademicSummary


class StudentReportPage(BaseModel):
    items: list[StudentReportRow] = []
    total: int = 0
    page: int = 1
    page_size: int = 20
    pages: int = 1


class StaffSalarySummary(BaseModel):
    window: list[str] = []
    window_size: int = 0
    months_paid: int = 0
    months_without_record: int = 0
    total_paid: float = 0.0
    average_monthly: float | None = None
    from_month: str | None = None
    to_month: str | None = None


class StaffReportRow(BaseModel):
    staff_id: int
    name: str
    role: str
    role_title: str | None = None
    designation: str
    person_type: str
    phone: str | None = None
    email: str | None = None
    is_active: bool = True
    attendance: StaffReportAttendance
    salary: StaffSalarySummary


class StaffReportPage(BaseModel):
    items: list[StaffReportRow] = []
    total: int = 0
    page: int = 1
    page_size: int = 20
    pages: int = 1


# ---- Teacher dashboard ----------------------------------------------------
#
# One read-only, teacher-scoped snapshot. Every figure is derived from the
# source modules' own rows; the endpoint never accepts a teacher id, class id
# or school id from the caller.


class TeacherDashboardSubjectRead(BaseModel):
    subject_id: int
    subject_name: str | None = None


class TeacherDashboardAttendanceRead(BaseModel):
    present: int = 0
    absent: int = 0
    leave: int = 0
    total: int = 0
    marked: int = 0
    percent: float | None = None


class TeacherDashboardClassRead(BaseModel):
    class_id: int
    class_name: str
    is_class_teacher: bool = False
    student_count: int = 0
    subjects: list[TeacherDashboardSubjectRead] = []
    attendance: TeacherDashboardAttendanceRead


class TeacherDashboardPeriodRead(BaseModel):
    date: date
    entry_id: int
    period_id: int
    period_no: int | None = None
    start_time: time | None = None
    end_time: time | None = None
    subject_id: int | None = None
    subject_name: str | None = None
    class_id: int
    class_name: str
    is_current: bool = False
    is_upcoming: bool = False


class TeacherDashboardTimetableRead(BaseModel):
    date: date
    day_of_week: str
    is_holiday: bool = False
    holiday_name: str | None = None
    periods: list[TeacherDashboardPeriodRead] = []


class TeacherPendingAttendanceItem(BaseModel):
    session_id: int | None = None
    class_id: int
    class_name: str
    subject_id: int | None = None
    subject_name: str | None = None
    date: date
    workflow_status: str
    marked: int = 0
    total: int = 0
    missing: int = 0


class TeacherPendingAttendanceRead(BaseModel):
    count: int = 0
    items: list[TeacherPendingAttendanceItem] = []


class TeacherPendingMarksItem(BaseModel):
    session_id: int
    exam_id: int
    exam_name: str
    class_id: int
    class_name: str
    subject_id: int
    subject_name: str | None = None
    date: date
    total: int = 0
    entered: int = 0
    missing: int = 0
    status: str


class TeacherPendingMarksRead(BaseModel):
    count: int = 0
    items: list[TeacherPendingMarksItem] = []


class TeacherAttendanceTrendPoint(BaseModel):
    date: date
    present: int = 0
    absent: int = 0


class TeacherRepeatedAbsenceRead(BaseModel):
    student_id: int
    student_name: str
    absences: int


class TeacherSubjectPerformanceRead(BaseModel):
    subject_id: int
    subject_name: str | None = None
    average: float | None = None
    entered: int = 0
    total: int = 0


class TeacherAttentionStudentRead(BaseModel):
    student_id: int
    student_name: str
    reason: str


class TeacherClassInsightRead(BaseModel):
    class_id: int
    class_name: str
    total_students: int = 0
    present: int = 0
    absent: int = 0
    leave: int = 0
    attendance_percent: float | None = None
    trend: list[TeacherAttendanceTrendPoint] = []
    repeated_absences: list[TeacherRepeatedAbsenceRead] = []
    subject_performance: list[TeacherSubjectPerformanceRead] = []
    attention_students: list[TeacherAttentionStudentRead] = []
    missing_marks: int = 0


class TeacherSubjectInsightRead(BaseModel):
    class_id: int
    class_name: str
    subject_id: int
    subject_name: str | None = None
    next_period: TeacherDashboardPeriodRead | None = None
    pending_marks: int = 0
    incomplete_sessions: int = 0
    performance: TeacherSubjectPerformanceRead | None = None


class TeacherLeaveVisibilityItem(BaseModel):
    student_id: int
    student_name: str
    from_date: date
    to_date: date
    status: str
    leave_type: str | None = None


class TeacherLeaveVisibilityClass(BaseModel):
    class_id: int
    class_name: str
    items: list[TeacherLeaveVisibilityItem] = []


class TeacherUpcomingActivityRead(BaseModel):
    activity_id: str
    activity_type: str
    title: str
    date: date
    end_date: date | None = None
    class_id: int | None = None
    class_name: str | None = None
    subject_name: str | None = None
    venue: str | None = None
    status: str | None = None


class TeacherRecentBroadcastRead(BaseModel):
    broadcast_id: int
    title: str
    message: str
    category: str | None = None
    priority: str | None = None
    sender_name: str | None = None
    scope: str
    published_at: datetime | None = None
    created_at: datetime | None = None


class TeacherDashboardRead(BaseModel):
    staff_id: int
    name: str
    role_title: str | None = None
    marking_system: str
    today: date
    classes: list[TeacherDashboardClassRead] = []
    timetable: TeacherDashboardTimetableRead
    pending_attendance: TeacherPendingAttendanceRead
    pending_marks: TeacherPendingMarksRead
    class_insights: list[TeacherClassInsightRead] = []
    subject_insights: list[TeacherSubjectInsightRead] = []
    leave_visibility: list[TeacherLeaveVisibilityClass] = []
    upcoming_activities: list[TeacherUpcomingActivityRead] = []
    recent_broadcasts: list[TeacherRecentBroadcastRead] = []


# ---- My Reports teacher-scoped reports ----------------------------------
#
# Each endpoint below returns the authenticated teacher's own personal records
# only. Identity is resolved from current_user.linked_person_id -- no staff id
# is ever accepted from the caller -- so these cannot be pointed at a colleague.


class MyReportDashboardRead(BaseModel):
    """Aggregated view of teacher's personal reports - KPI cards and summary data."""
    staff_id: int
    name: str
    role_title: str | None = None
    employee_id: str | None = None
    designation: str | None = None
    department: str | None = None
    email: str | None = None
    phone: str | None = None
    today: date
    # The summaries are composed dicts that evolve with the source modules;
    # typing them as models here would silently drop newly-added keys.
    attendance_summary: dict | None = None
    salary_summary: dict | None = None
    leave_summary: dict | None = None
    teaching_summary: dict | None = None
    recent_reports: list[dict] = []


class MyReportAttendanceSummary(BaseModel):
    """Summary cards for attendance report."""
    total_working_days: int = 0
    present_days: int = 0
    absent_days: int = 0
    approved_leave_days: int = 0
    half_days: int = 0
    attendance_percentage: float | None = None
    trend_data: list[dict] = []
    days: list[dict] = []


class MyReportTrendPoint(BaseModel):
    """Monthly attendance trend point."""
    month: str | None = None
    label: str | None = None
    present: int = 0
    absent: int = 0
    leave: int = 0
    marked: int = 0
    percentage: float | None = None


class MyReportSalarySummary(BaseModel):
    """Summary cards for salary report."""
    latest_salary: MyReportSalaryRecord | None = None
    salary_history: list[MyReportSalaryRecord] = []
    total_paid: float = 0.0
    outstanding_months: int = 0


class MyReportSalaryRecord(BaseModel):
    """Single salary record. Breakdown fields are None when not recorded."""
    salary_id: int | None = None
    month: str
    amount: float
    net_salary: float | None = None
    basic_salary: float | None = None
    allowances: float | None = None
    deductions: float | None = None
    gross_salary: float | None = None
    paid_on: date | None = None
    status: str  # Paid, Pending, etc.
    note: str | None = None
    generated_on: date | None = None


class MyReportLeaveSummary(BaseModel):
    """Summary cards for leave report.

    Allocated/remaining leave are left null: leave entitlement is school
    policy and not stored in any table, so we never invent a balance.
    """
    used_leave_days: int = 0
    pending_requests: int = 0
    approved_requests: int = 0
    rejected_requests: int = 0
    total_allocation: int | None = None
    remaining_leave: int | None = None


class MyReportTeachingSummary(BaseModel):
    """Summary cards for teaching activity report."""
    assigned_classes: int = 0
    assigned_subjects: int = 0
    weekly_periods: int = 0
    estimated_hours_week: float = 0.0


class MyReportRecentReport(BaseModel):
    """Single row in the Recent Reports table."""
    report: str
    period: str
    generated_date: date
    action: str


class MyReportLeaveRecord(BaseModel):
    """Single leave record row."""
    leave_id: int
    leave_type: str
    from_date: date
    to_date: date
    days: int
    applied_on: date | None = None
    status: str
    reason: str | None = None
    review_remark: str | None = None


class MyReportTeachingRow(BaseModel):
    """Single teaching activity row."""
    class_id: int
    class_name: str
    subject_id: int | None = None
    subject_name: str | None = None
    weekly_periods: int = 0
    scheduled_hours: float = 0.0


class MyReportAttendanceDay(BaseModel):
    """Single attendance day record."""
    date: date
    status: str
    check_in: time | None = None
    check_out: time | None = None
    working_hours: float | None = None
    remarks: str | None = None


class MyReportSalaryDetail(BaseModel):
    """Single salary detail record."""
    record_id: int
    month: str
    amount: float
    paid_on: date | None = None
    status: str
    generated_on: date | None = None


class MyReportLeaveDetail(BaseModel):
    """Single leave detail record."""
    request_id: int
    request_type: str
    from_date: date
    to_date: date
    days: int
    status: str
    reason: str | None = None
    application_date: date | None = None
    reviewer: str | None = None


class MyReportTeachingDetail(BaseModel):
    """Single teaching activity detail."""
    class_id: int
    class_name: str
    subject_id: int | None = None
    subject_name: str | None = None
    period_id: int | None = None
    period_start_time: time | None = None
    period_end_time: time | None = None
    teacher_id: int | None = None
    teacher_name: str | None = None
    day_of_week: str
    date: date
    is_active_on_date: bool = False
