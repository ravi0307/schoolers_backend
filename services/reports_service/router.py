from datetime import date

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from common.database import get_db
from common.authz import is_school_admin
from common.dependencies import require_role, require_school_scope, CurrentUser
from common.exceptions import ForbiddenError, NotFoundError
from common import teacher_scope
import repository as repo
from schemas import (
    SchoolOverview,
    ClassAttendanceTrendPoint,
    StudentReport,
    StaffReport,
    StaffSelfSummary,
    ReportDashboard,
    StudentReportPage,
    StaffReportPage,
    TeacherDashboardRead,
    MyReportDashboardRead,
)

router = APIRouter(prefix="/reports", tags=["reports"])

# Roles whose account links to a Staff row, so a "my own" report exists for
# them. Parent and master are absent on purpose: a parent links to a Parent row
# and a master to nothing, so neither has attendance or salary to read.
SELF_ROLES = ("admin", "teacher", "staff", "pilot")

MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


@router.get("/dashboard", response_model=ReportDashboard)
def reporting_dashboard(
    year_id: int | None = Query(None, description="Academic year to report on"),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    class_id: int | None = Query(None),
    exam_id: int | None = Query(None),
    period_id: int | None = Query(None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """School-wide figures derived from the source modules, tenant-scoped.

    Read-only. Selection defaults to the academic year, then a narrower date
    range, and every figure is computed from rows the caller's school owns.
    """
    return repo.dashboard(
        db, school_id, year_id, date_from, date_to, class_id, exam_id, period_id
    )


@router.get("/students", response_model=StudentReportPage)
def student_report_list(
    q: str | None = Query(None, max_length=100),
    class_id: int | None = Query(None),
    year_id: int | None = Query(None),
    exam_id: int | None = Query(None),
    period_id: int | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort: str | None = Query(None),
    order: str | None = Query(None, pattern=r"^(asc|desc)$"),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Searchable, sortable, paginated student report table (admin only)."""
    return repo.student_report_page(
        db, school_id, q, class_id, year_id, exam_id, period_id,
        date_from, date_to, page, page_size, sort, order,
    )


@router.get("/staff", response_model=StaffReportPage)
def staff_report_list(
    q: str | None = Query(None, max_length=100),
    designation: str | None = Query(None, max_length=100),
    year_id: int | None = Query(None),
    salary_from: str | None = Query(None, pattern=MONTH_PATTERN),
    salary_to: str | None = Query(None, pattern=MONTH_PATTERN),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort: str | None = Query(None),
    order: str | None = Query(None, pattern=r"^(asc|desc)$"),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Searchable, sortable, paginated staff report table (admin only)."""
    try:
        return repo.staff_report_page(
            db, school_id, q, designation, year_id, salary_from, salary_to,
            date_from, date_to, page, page_size, sort, order,
        )
    except ValueError as e:
        if "salary_from cannot be after salary_to" in str(e):
            raise NotFoundError("Invalid salary range: salary_from cannot be after salary_to")
        raise


@router.get("/school/{school_id}/overview", response_model=SchoolOverview)
def school_overview(
    school_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin", "master")),
):
    if is_school_admin(current_user.role) and current_user.school_id != school_id:
        raise ForbiddenError("Not allowed to view another school's report")
    return repo.school_overview(db, school_id)


@router.get("/teachers/me/dashboard", response_model=TeacherDashboardRead)
def teacher_dashboard(
    response: Response,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """The signed-in teacher's complete dashboard snapshot.

    Identity and scope come only from the JWT: there is no teacher id, class
    id or school id in the path or query, so this cannot be pointed at another
    teacher's responsibilities. Every sub-query is school-scoped and every
    class/subject is resolved through the teacher's own assignments.
    """
    if not current_user.linked_person_id:
        raise ForbiddenError("This teacher account isn't linked to a teacher record")
    snapshot = repo.teacher_dashboard(
        db, school_id, current_user.linked_person_id
    )
    if snapshot is None:
        raise ForbiddenError("This account isn't linked to an active teacher record")
    # Student-linked data is served from one URL for every teacher: never let
    # a shared browser keep one teacher's snapshot for the next sign-in.
    response.headers["Cache-Control"] = "no-store"
    return snapshot


@router.get("/class/{class_id}/attendance-trend", response_model=list[ClassAttendanceTrendPoint])
def class_attendance_trend(
    class_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "teacher")),
):
    """Class trend for the caller's own school only.

    Admins may read any class in their school. Teachers must additionally hold
    a current responsibility for that class; unknown, foreign and unassigned
    classes share a uniform 404 where identity must not be disclosed.
    """
    if not repo.class_in_school(db, class_id, school_id):
        raise NotFoundError("Class not found")
    if not is_school_admin(current_user.role):
        actor = teacher_scope.require_teacher_actor(current_user)
        if not teacher_scope.can_monitor_class(db, actor, class_id):
            raise NotFoundError("Class not found")
    return repo.class_attendance_trend(db, class_id, school_id=school_id)


# The router already carries prefix="/reports", so the path must not repeat it
# or the endpoint mounts at /api/v1/reports/reports/student/...
@router.get("/student/{student_id}", response_model=StudentReport)
def student_report(
    student_id: int,
    year_id: int | None = Query(None),
    exam_id: int | None = Query(None),
    period_id: int | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """One student's details, marks and attendance, in a single read.

    Admin only, and scoped to the caller's own school. A student belonging to
    another school raises the same NotFound as one who does not exist, so this
    cannot be used to discover which student ids another school holds.

    Academic filters narrow the examination sections; attendance filters
    narrow the heatmap and its counters. Neither changes the student's
    profile, so the report still identifies itself after filtering.
    """
    report = repo.student_report(
        db, school_id, student_id, year_id, exam_id, period_id,
        date_from, date_to,
    )
    if report is None:
        raise NotFoundError("Student not found")
    return report


@router.get("/staff/me", response_model=StaffSelfSummary)
def my_staff_summary(
    months: int = Query(repo.DEFAULT_SALARY_MONTHS, ge=1, le=24),
    salary_end: str | None = Query(
        None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="Anchor month for the salary window, YYYY-MM. Defaults to the current month.",
    ),
    attendance_month: str | None = Query(
        None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="Narrow the attendance history to one month, YYYY-MM. Omit for the whole register.",
    ),
    salary_all: bool = Query(
        False,
        description="Return every payment on record instead of the rolling salary window.",
    ),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role(*SELF_ROLES)),
):
    """The caller's own salary and attendance, for their profile page.

    There is no staff id in the path or the query, so this cannot be pointed at
    anyone else: the row is resolved from current_user.linked_person_id, the
    same scoping the staff attendance endpoint already applies. GET
    /reports/staff/{staff_id} stays admin-only for reading other people.

    An account with no linked staff row is refused rather than answered with an
    empty summary, since a blank panel would read as "you have no attendance"
    when the truth is that there is no staff record to read.
    """
    if current_user.school_id is None:
        raise ForbiddenError("No school is associated with this account")
    if not current_user.linked_person_id:
        raise ForbiddenError("This account isn't linked to a staff record")

    summary = repo.staff_self_summary(
        db, current_user.school_id, current_user.linked_person_id,
        months, salary_end, attendance_month, salary_all,
    )
    if summary is None:
        # The session points at a staff row that is not in this school, which
        # means the record moved. Answering 403 keeps it as "not yours" rather
        # than a 404 that invites probing for ids.
        raise ForbiddenError("This account isn't linked to a staff record")
    return summary


@router.get("/staff/{staff_id}", response_model=StaffReport)
def staff_report(
    staff_id: int,
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    year_id: int | None = Query(None),
    salary_from: str | None = Query(None, pattern=MONTH_PATTERN),
    salary_to: str | None = Query(None, pattern=MONTH_PATTERN),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """One staff member's details, salary and attendance, in a single read.

    Admin only, and scoped to the caller's own school. A staff member of
    another school raises the same 404 as one who does not exist, matching the
    student report so foreign ids stay un-discoverable.

    `year_id` (or an explicit `salary_from`/`salary_to` month pair) sets the
    financial-year window for salary history; `date_from`/`date_to` narrow the
    attendance section. Both default to the source modules' own windows.
    """
    try:
        report = repo.staff_report(
            db, school_id, staff_id, date_from=date_from, date_to=date_to,
            salary_from=salary_from, salary_to=salary_to, year_id=year_id,
        )
    except ValueError as e:
        if "salary_from cannot be after salary_to" in str(e):
            raise NotFoundError("Invalid salary range: salary_from cannot be after salary_to")
        raise
    if report is None:
        raise NotFoundError("Staff not found")
    return report


# ---- My Reports teacher-scoped report endpoints ---------------------------
#
# Identity is resolved from current_user.linked_person_id only. No staff id,
# class id or school id is accepted from the caller, so these cannot be pointed
# at a colleague's records.


@router.get("/teacher/dashboard", response_model=MyReportDashboardRead)
def my_report_dashboard(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """Aggregated My Reports dashboard for the signed-in teacher.

    Returns attendance, salary, leave and teaching summaries composed from the
    same source tables the existing staff self-service endpoints already read.
    """
    if not current_user.linked_person_id:
        raise ForbiddenError("This account isn't linked to a teacher record")
    summary = repo.my_report_dashboard(
        db, school_id, current_user.linked_person_id
    )
    if summary is None:
        raise ForbiddenError("This account isn't linked to an active teacher record")
    return summary


def _resolve_teacher(db: Session, school_id: int, linked_person_id: int):
    """Resolve the staff record for the linked person. Raises 403 if not found."""
    staff = repo._staff_or_none(db, school_id, linked_person_id)
    if staff is None:
        raise ForbiddenError("This account isn't linked to an active teacher record in this school")
    return staff


@router.get("/teacher/attendance")
def my_report_attendance(
    month: str | None = Query(None, pattern=MONTH_PATTERN),
    year: int | None = Query(None, ge=1900, le=2200),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """Teacher's personal attendance summary and daily rows.

    The month/year/date filters narrow the caller's own register. Identity is
    still resolved from the session, so no filter can point the query at a
    colleague.
    """
    if not current_user.linked_person_id:
        raise ForbiddenError("This account isn't linked to a teacher record")
    _resolve_teacher(db, school_id, current_user.linked_person_id)
    try:
        return repo.my_report_attendance_summary(
            db, school_id, current_user.linked_person_id,
            month=month, year=year, date_from=date_from, date_to=date_to,
        )
    except ValueError as e:
        raise ForbiddenError(str(e))


@router.get("/teacher/salary/history")
def my_report_salary_history(
    year: int | None = Query(None, ge=1900, le=2200),
    month: str | None = Query(None, pattern=MONTH_PATTERN),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """Teacher's salary history records, optionally narrowed to a period."""
    if not current_user.linked_person_id:
        raise ForbiddenError("This account isn't linked to a teacher record")
    _resolve_teacher(db, school_id, current_user.linked_person_id)
    try:
        return repo.my_report_salary_history(
            db, school_id, current_user.linked_person_id, year=year, month=month,
        )
    except ValueError as e:
        raise ForbiddenError(str(e))


@router.get("/teacher/leave")
def my_report_leave(
    year: int | None = Query(None, ge=1900, le=2200),
    leave_type: str | None = Query(None, max_length=30),
    status: str | None = Query(None, max_length=10),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """Teacher's leave summary and history.

    DISABLED: LeaveRequest lacks staff_id, so ownership cannot be enforced
    when teachers share a name. This endpoint is disabled until a schema
    migration adds staff_id to LeaveRequest and backfills verified rows.
    """
    raise ForbiddenError(
        "Leave report is temporarily disabled: ownership cannot be "
        "reliably enforced without staff_id on LeaveRequest. "
        "A schema migration is required."
    )


@router.get("/teacher/teaching")
def my_report_teaching(
    academic_year: str | None = Query(None, max_length=20),
    term: str | None = Query(None, max_length=40),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """Teacher's teaching activity and workload summary."""
    if not current_user.linked_person_id:
        raise ForbiddenError("This account isn't linked to a teacher record")
    _resolve_teacher(db, school_id, current_user.linked_person_id)
    return repo.my_report_teaching_summary(
        db, school_id, current_user.linked_person_id,
        academic_year=academic_year, term=term,
    )
    """Teacher's teaching activity and workload summary."""
    if not current_user.linked_person_id:
        raise ForbiddenError("This account isn't linked to a teacher record")
    return repo.my_report_teaching_summary(
        db, school_id, current_user.linked_person_id,
        academic_year=academic_year, term=term,
    )
