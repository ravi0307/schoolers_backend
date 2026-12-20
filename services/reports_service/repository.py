"""Read-only reporting queries.

Every function here reads rows owned by another module: students, staff,
classes, marks, attendance, fees and payroll. Nothing is written, no reporting
table exists, and no figure is invented. When a source has no rows the answer is
None / an empty list -- never a confident zero.

The reporting endpoints aggregate server-side so the tables and the dashboard
cannot disagree about a percentage, and every query is scoped by school_id at
the point where the rows are read.
"""
import calendar
from datetime import date, datetime, time, timedelta
from math import ceil

from sqlalchemy import case, func, distinct, or_
from sqlalchemy.orm import Session

from common import teacher_scope, marks_policy
from common.exceptions import ForbiddenError
from common.models import (
    AcademicEvent, AcademicYear, Attendance, AttendanceSession, Broadcast,
    Examination, ExaminationSession, ExaminationType, GradeLevel, Holiday, Mark,
    Parent, ParentStudent, Period, Route, School, SchoolClass, Staff,
    StaffAttendance, StaffSalary, Student, StudentFee, Subject, LeaveRequest,
    TimetableEntry,
)
from services.communication_service.repository import (
    _published_filter,
    _teacher_visible_filter,
)


# ---- Shared helpers --------------------------------------------------------


def _date_range(query, column, date_from, date_to):
    if date_from is not None:
        query = query.filter(column >= date_from)
    if date_to is not None:
        query = query.filter(column <= date_to)
    return query


def _class_name(db: Session, school_id: int, class_id: int) -> str | None:
    if not class_id:
        return None
    return (
        db.query(SchoolClass.name)
        .filter(SchoolClass.class_id == class_id, SchoolClass.school_id == school_id)
        .scalar()
    )


def class_in_school(db: Session, class_id: int, school_id: int) -> bool:
    return (
        db.query(SchoolClass.class_id)
        .filter(SchoolClass.class_id == class_id, SchoolClass.school_id == school_id)
        .first()
        is not None
    )


def _academic_year(db: Session, school_id: int, year_id: int | None):
    if year_id is None:
        return None
    return (
        db.query(AcademicYear)
        .filter(AcademicYear.year_id == year_id, AcademicYear.school_id == school_id)
        .first()
    )


def _year_options(db: Session, school_id: int) -> list[dict]:
    rows = (
        db.query(AcademicYear)
        .filter(AcademicYear.school_id == school_id)
        .order_by(AcademicYear.start_date.desc(), AcademicYear.year_id.desc())
        .all()
    )
    return [
        {
            "year_id": year.year_id,
            "name": year.name,
            "start_date": str(year.start_date),
            "end_date": str(year.end_date),
            "is_active": bool(year.is_active),
        }
        for year in rows
    ]


def _class_options(db: Session, school_id: int) -> list[dict]:
    classes = (
        db.query(SchoolClass)
        .filter(SchoolClass.school_id == school_id, SchoolClass.is_active.is_(True))
        .order_by(SchoolClass.name)
        .all()
    )
    counts = dict(
        db.query(Student.class_id, func.count(Student.student_id))
        .filter(Student.school_id == school_id, Student.is_active.is_(True))
        .group_by(Student.class_id)
        .all()
    )
    return [
        {
            "class_id": row.class_id,
            "name": row.name,
            "student_count": counts.get(row.class_id, 0),
        }
        for row in classes
    ]


def _exam_options(db: Session, school_id: int) -> list[dict]:
    exams = (
        db.query(Examination)
        .filter(Examination.school_id == school_id)
        .order_by(Examination.year_id.desc(), Examination.name)
        .all()
    )
    year_names = dict(
        db.query(AcademicYear.year_id, AcademicYear.name)
        .filter(AcademicYear.school_id == school_id)
        .all()
    )
    dates = dict(
        (
            exam_id,
            (str(first), str(last)),
        )
        for exam_id, first, last in (
            db.query(
                ExaminationSession.exam_id,
                func.min(ExaminationSession.date),
                func.max(ExaminationSession.date),
            )
            .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
            .filter(Examination.school_id == school_id)
            .group_by(ExaminationSession.exam_id)
            .all()
        )
    )
    return [
        {
            "exam_id": exam.exam_id,
            "name": exam.name,
            "year_id": exam.year_id,
            "year_name": year_names.get(exam.year_id),
            "status": exam.status,
            "result_format": exam.result_format_expectation,
            "grade_scale_id": exam.grade_scale_id,
            "start_date": dates.get(exam.exam_id, (None, None))[0],
            "end_date": dates.get(exam.exam_id, (None, None))[1],
        }
        for exam in exams
    ]


def _month_span(start: str, end: str) -> list[str]:
    """Every 'YYYY-MM' from start to end inclusive, oldest first."""
    start_year, start_month = int(start[:4]), int(start[5:7])
    end_year, end_month = int(end[:4]), int(end[5:7])
    months = []
    year, month = start_year, start_month
    while (year, month) <= (end_year, end_month):
        months.append(f"{year:04d}-{month:02d}")
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return months


def _year_months(year) -> list[str]:
    if year is None:
        return []
    return _month_span(str(year.start_date)[:7], str(year.end_date)[:7])


def _recent_months(count: int, today: date | None = None) -> list[str]:
    """`count` calendar months ending at `today` (or now), oldest first."""
    if today is None:
        today = date.today()
    year, month = today.year, today.month
    months = []
    for _ in range(count):
        months.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(months))


def _month_anchor(end: str | None) -> date | None:
    """Turn a 'YYYY-MM' page anchor into the date _recent_months counts back
    from, or None to mean "the current month"."""
    if not end:
        return None
    return date(int(end[:4]), int(end[5:7]), 1)


def _percentage(present: int, marked: int) -> float | None:
    # None, not 0 and not 100, when nothing was ever marked.
    return round(present * 100.0 / marked, 1) if marked else None


def _term_sort_key(term: str):
    """Sort 'Term 2' before 'Term 10', and keep unrecognised labels stable."""
    digits = "".join(ch for ch in term if ch.isdigit())
    if digits:
        return (0, int(digits), term)
    return (1, 0, term)


def school_overview(db: Session, school_id: int) -> dict:
    # Teachers are staff rows, so "staff" counts the non-teaching employees to
    # keep the two figures disjoint rather than double counting.
    teachers = db.query(func.count(Staff.staff_id)).filter(
        Staff.school_id == school_id,
        Staff.person_type == "teacher",
        Staff.is_active.is_(True),
    ).scalar()
    staff = db.query(func.count(Staff.staff_id)).filter(
        Staff.school_id == school_id,
        Staff.person_type != "teacher",
        Staff.is_active.is_(True),
    ).scalar()
    students = db.query(func.count(Student.student_id)).filter(
        Student.school_id == school_id, Student.is_active.is_(True)
    ).scalar()
    parents = db.query(func.count(distinct(Parent.parent_id))).filter(
        Parent.school_id == school_id, Parent.is_active.is_(True)
    ).scalar()
    classes = db.query(func.count(SchoolClass.class_id)).filter(
        SchoolClass.school_id == school_id, SchoolClass.is_active.is_(True)
    ).scalar()
    pending_leave = db.query(func.count(LeaveRequest.leave_id)).filter(
        LeaveRequest.school_id == school_id,
        LeaveRequest.status == "Pending",
        LeaveRequest.is_active.is_(True),
    ).scalar()
    # "Active" means configured for the school, not a journey state.
    # Route.status moves through Scheduled / Running / At Stop / Completed and
    # the legacy "On route" value is no longer written by the transport
    # service, so filtering on it reported zero active routes for every school
    # whose routes were not mid-journey.
    active_routes = db.query(func.count(Route.route_id)).filter(
        Route.school_id == school_id,
        Route.is_active.is_(True),
    ).scalar()
    return {
        "school_id": school_id,
        "teachers": teachers,
        "staff": staff,
        "students": students,
        "parents": parents,
        "classes": classes,
        "pending_leave_requests": pending_leave,
        "active_routes": active_routes,
    }


def class_attendance_trend(
    db: Session, class_id: int, days: int = 14, school_id: int | None = None
) -> list[dict]:
    """Daily attendance trend for one class, optionally bound to a school.

    Callers that know the caller's tenancy must pass ``school_id``; the join
    makes a guessed class id from another school return no rows even if a
    router-level check is ever bypassed.
    """
    q = (
        db.query(Attendance.date, Attendance.status, func.count())
        .join(SchoolClass, SchoolClass.class_id == Attendance.class_id)
        .filter(Attendance.class_id == class_id)
    )
    if school_id is not None:
        q = q.filter(SchoolClass.school_id == school_id)
    rows = (
        q.group_by(Attendance.date, Attendance.status)
        .order_by(Attendance.date.desc())
        .limit(days * 2)
        .all()
    )
    by_date: dict[str, dict] = {}
    for the_date, status, count in rows:
        key = str(the_date)
        by_date.setdefault(key, {"date": key, "present": 0, "absent": 0})
        by_date[key]["present" if status == "Present" else "absent"] = count
    return sorted(by_date.values(), key=lambda r: r["date"])


# ---- Marks and attendance aggregation -------------------------------------


def _mark_rows(db: Session, school_id: int, student_ids: list[int],
               year_id: int | None = None, exam_id: int | None = None,
               period_id: int | None = None):
    """Published, non-withheld marks for one school, with exam context.

    Legacy (session-less) rows carry no examination and are therefore only
    included when no examination filter is active. The examination tables are
    only read when at least one mark actually points at a session, which keeps
    this usable in a legacy-only database/test fixture that never created the
    examination schema.
    """
    if not student_ids:
        return []
    query = db.query(Mark).filter(
        Mark.student_id.in_(student_ids),
        Mark.workflow_status == "published",
        Mark.is_withheld.is_(False),
    )
    filtered = (
        year_id is not None or exam_id is not None or period_id is not None
    )
    if filtered:
        query = (
            query
            .join(
                ExaminationSession,
                Mark.examination_session_id == ExaminationSession.session_id,
            )
            .join(Examination, ExaminationSession.exam_id == Examination.exam_id)
            .filter(
                Mark.examination_session_id.is_not(None),
                Examination.school_id == school_id,
            )
        )
        if year_id is not None:
            query = query.filter(Examination.year_id == year_id)
        if exam_id is not None:
            query = query.filter(Examination.exam_id == exam_id)
        if period_id is not None:
            query = query.filter(Examination.period_id == period_id)
    marks = query.order_by(Mark.term, Mark.subject_id).all()
    if not marks:
        return []

    session_ids = {
        mark.examination_session_id for mark in marks
        if mark.examination_session_id is not None
    }
    if not session_ids:
        return [(mark, None, None) for mark in marks]

    sessions = (
        db.query(ExaminationSession)
        .filter(ExaminationSession.session_id.in_(session_ids))
        .all()
    )
    session_map = {session.session_id: session for session in sessions}
    exam_ids = {session.exam_id for session in sessions}
    exams = (
        db.query(Examination)
        .filter(
            Examination.exam_id.in_(exam_ids),
            Examination.school_id == school_id,
        )
        .all()
    ) if exam_ids else []
    exam_map = {exam.exam_id: exam for exam in exams}
    rows = []
    for mark in marks:
        session = session_map.get(mark.examination_session_id)
        exam = exam_map.get(session.exam_id) if session is not None else None
        # A session from another school is not part of this report.
        if mark.examination_session_id is not None and exam is None:
            continue
        rows.append((mark, session, exam))
    return rows


def _row_max(mark) -> int | None:
    """The captured maximum, or 100 for a legacy row.

    Legacy marks were always scored out of 100 by contract; session rows carry
    their own paper maximum and must never be assumed to be out of 100.
    """
    if mark.max_marks is not None:
        return mark.max_marks
    return 100 if mark.examination_session_id is None else None


def _summarize_marks(rows) -> dict:
    # Students who sat the assessment (present), regardless of score/grade format.
    assessed = [
        mark for mark in rows
        if mark.assessment_status == "present"
    ]
    # Only marks with numeric scores contribute to obtained/possible/percentage.
    scored = [
        mark for mark in assessed
        if mark.score is not None
    ]
    obtained = sum(mark.score for mark in scored)
    possible = sum(_row_max(mark) or 0 for mark in scored)
    percentage = marks_policy.round_percentage(obtained, possible)
    return {
        "obtained": obtained if scored else None,
        "possible": possible if possible else None,
        "percentage": percentage,
        "subjects_counted": len(scored),
        "subjects_total": len(rows),
        "subjects_assessed": len(assessed),
        "incomplete": (not rows) or any(
            mark.assessment_status != "present" for mark in rows
        ),
    }


def _student_academic_map(db: Session, school_id: int, student_ids: list[int],
                          year_id=None, exam_id=None, period_id=None) -> dict:
    """Per-student performance from published rows, in one read."""
    rows = _mark_rows(db, school_id, student_ids, year_id, exam_id, period_id)
    by_student: dict[int, list] = {}
    exams_by_student: dict[int, set] = {}
    for mark, _session, exam in rows:
        by_student.setdefault(mark.student_id, []).append(mark)
        if exam is not None:
            exams_by_student.setdefault(mark.student_id, set()).add(exam.exam_id)
    out = {}
    for student_id in student_ids:
        summary = _summarize_marks(by_student.get(student_id, []))
        summary["exams_counted"] = len(exams_by_student.get(student_id, set()))
        out[student_id] = summary
    return out


def _student_attendance_map(db: Session, school_id: int, student_ids: list[int],
                            date_from=None, date_to=None) -> dict:
    if not student_ids:
        return {}
    query = (
        db.query(Attendance.student_id, Attendance.status, func.count())
        .join(Student, Student.student_id == Attendance.student_id)
        .filter(Student.school_id == school_id,
                Attendance.student_id.in_(student_ids))
    )
    query = _date_range(query, Attendance.date, date_from, date_to)
    counts: dict[int, dict] = {}
    for student_id, status, count in query.group_by(
        Attendance.student_id, Attendance.status
    ).all():
        counts.setdefault(student_id, {})[status] = count

    # Per-student date ranges, not combined across all students.
    span_query = (
        db.query(
            Attendance.student_id,
            func.min(Attendance.date),
            func.max(Attendance.date),
        )
        .join(Student, Student.student_id == Attendance.student_id)
        .filter(Student.school_id == school_id,
                Attendance.student_id.in_(student_ids))
    )
    span_query = _date_range(span_query, Attendance.date, date_from, date_to)
    spans = {
        student_id: (first_day, last_day)
        for student_id, first_day, last_day in span_query.group_by(
            Attendance.student_id
        ).all()
    }

    out = {}
    for student_id in student_ids:
        status_counts = counts.get(student_id, {})
        present = status_counts.get("Present", 0)
        absent = sum(n for status, n in status_counts.items() if status != "Present")
        marked = present + absent
        first_day, last_day = spans.get(student_id, (None, None))
        out[student_id] = {
            "present": present,
            "absent": absent,
            "marked_days": marked,
            "percentage": _percentage(present, marked),
            "from_date": str(first_day) if first_day else None,
            "to_date": str(last_day) if last_day else None,
            "recent": [],
            "days": [],
            "on_leave": 0,
            "half_day": 0,
        }
    return out


# ---- Per-student report ----------------------------------------------------


RECENT_ATTENDANCE_DAYS = 30


def _student_or_none(db: Session, school_id: int, student_id: int):
    """The student, but only if they belong to the caller's school."""
    return (
        db.query(Student)
        .filter(Student.student_id == student_id, Student.school_id == school_id)
        .first()
    )


def _guardians(db: Session, school_id: int, student_id: int) -> list[dict]:
    """Every guardian linked to the student, not just the first."""
    rows = (
        db.query(Parent, ParentStudent.relationship_)
        .join(ParentStudent, ParentStudent.parent_id == Parent.parent_id)
        .filter(
            ParentStudent.student_id == student_id,
            Parent.school_id == school_id,
        )
        .order_by(Parent.parent_id)
        .all()
    )
    return [
        {
            "parent_id": parent.parent_id,
            "name": parent.name,
            "relationship": relationship,
            "phone": parent.phone,
            "email": parent.email,
            "address": parent.address,
            "emergency_number": parent.emergency_number,
        }
        for parent, relationship in rows
    ]


def _documents(value) -> list[str]:
    """A student's uploaded documents as display strings.

    The column is free-form JSON written by the people module. The report only
    lists what is already attached; it never uploads or edits anything.
    """
    if not value:
        return []
    items = value if isinstance(value, list) else [value]
    out = []
    for item in items:
        if isinstance(item, str):
            if item:
                out.append(item)
        elif isinstance(item, dict):
            label = (
                item.get("name") or item.get("file_name")
                or item.get("url") or item.get("path")
            )
            if label:
                out.append(str(label))
    return out


def _marks_by_term(db: Session, school_id: int, student_id: int,
                   year_id=None, exam_id=None, period_id=None) -> list[dict]:
    """Scores grouped by term, with subject names and an average per term."""
    subject_names = dict(
        db.query(Subject.subject_id, Subject.name)
        .filter(Subject.school_id == school_id)
        .all()
    )
    total_subjects = db.query(func.count(Subject.subject_id)).filter(
        Subject.school_id == school_id,
        Subject.is_active.is_(True),
    ).scalar() or 0

    rows = _mark_rows(db, school_id, [student_id], year_id, exam_id, period_id)

    by_term: dict[str, list[dict]] = {}
    for mark, _session, _exam in sorted(
        rows, key=lambda row: (row[0].term, row[0].subject_id)
    ):
        maximum = _row_max(mark)
        by_term.setdefault(mark.term, []).append(
            {
                "subject_id": mark.subject_id,
                # A subject deleted after marks were entered leaves a dangling
                # id. Show the id rather than dropping the score silently.
                "subject_name": subject_names.get(
                    mark.subject_id, f"Subject {mark.subject_id}"
                ),
                "score": mark.score,
                "max_marks": maximum,
                "percentage": (
                    marks_policy.round_percentage(mark.score, maximum)
                    if mark.score is not None and maximum else None
                ),
            }
        )

    terms = sorted(by_term, key=_term_sort_key)
    out = []
    for term in terms:
        subjects = by_term[term]
        scores = [s["score"] for s in subjects if s["score"] is not None]
        graded = len(scores)
        total_obtained = sum(
            s["score"] for s in subjects
            if s["score"] is not None and s["max_marks"] is not None
        )
        total_max = sum(
            s["max_marks"] for s in subjects
            if s["score"] is not None and s["max_marks"] is not None
        )
        out.append(
            {
                "term": term,
                "subjects": subjects,
                "average": round(sum(scores) / len(scores), 1) if scores else None,
                "graded_subjects": graded,
                "total_subjects": total_subjects,
                "total_obtained": total_obtained if graded else None,
                "total_max": total_max if total_max else None,
                "percentage": (
                    marks_policy.round_percentage(total_obtained, total_max)
                    if total_max else None
                ),
            }
        )
    return out


def _grade_level_map(db: Session, level_ids: set[int]) -> dict:
    if not level_ids:
        return {}
    rows = db.query(GradeLevel).filter(GradeLevel.level_id.in_(level_ids)).all()
    return {
        row.level_id: {"label": row.label, "description": row.description}
        for row in rows
    }


def _grade_band_map(db: Session, scale_ids: set[int]) -> dict:
    if not scale_ids:
        return {}
    rows = (
        db.query(GradeLevel)
        .filter(
            GradeLevel.scale_id.in_(scale_ids),
            GradeLevel.min_score.is_not(None),
            GradeLevel.max_score.is_not(None),
        )
        .order_by(GradeLevel.rank)
        .all()
    )
    out: dict[int, list] = {}
    for row in rows:
        out.setdefault(row.scale_id, []).append(row)
    return out


def _grade_for_percentage(bands: dict, scale_id: int | None, percentage):
    """A grade only when the exam's configured scale defines numeric bands.

    No thresholds are invented here; without bands the answer is None.
    """
    if scale_id is None or percentage is None:
        return None
    for level in bands.get(scale_id, []):
        if level.min_score <= percentage <= level.max_score:
            return {"label": level.label, "description": level.description}
    return None


def _examinations(db: Session, school_id: int, student_id: int,
                  year_id=None, exam_id=None, period_id=None) -> list[dict]:
    """Session marks grouped by examination, with configured grades only."""
    rows = _mark_rows(db, school_id, [student_id], year_id, exam_id, period_id)
    grouped: dict[int, dict] = {}
    for mark, session, exam in rows:
        if session is None or exam is None:
            continue
        holder = grouped.setdefault(
            exam.exam_id,
            {"exam": exam, "sessions": [], "rows": []},
        )
        holder["sessions"].append(session)
        holder["rows"].append(mark)
    if not grouped:
        return []

    year_names = dict(
        db.query(AcademicYear.year_id, AcademicYear.name)
        .filter(AcademicYear.school_id == school_id)
        .all()
    )
    type_names = dict(
        db.query(ExaminationType.type_id, ExaminationType.name)
        .filter(ExaminationType.school_id == school_id)
        .all()
    )
    subject_names = dict(
        db.query(Subject.subject_id, Subject.name)
        .filter(Subject.school_id == school_id)
        .all()
    )
    level_ids = {
        mark.grade_level_id for holder in grouped.values()
        for mark in holder["rows"] if mark.grade_level_id is not None
    }
    level_map = _grade_level_map(db, level_ids)
    scale_ids = {
        holder["exam"].grade_scale_id for holder in grouped.values()
        if holder["exam"].grade_scale_id is not None
    }
    bands = _grade_band_map(db, scale_ids)

    out = []
    for exam_id_value, holder in grouped.items():
        exam = holder["exam"]
        summary = _summarize_marks(holder["rows"])
        subjects = []
        for mark in sorted(holder["rows"], key=lambda row: row.subject_id):
            maximum = _row_max(mark)
            percentage = (
                marks_policy.round_percentage(mark.score, maximum)
                if mark.score is not None and maximum else None
            )
            if mark.grade_level_id is not None:
                grade = level_map.get(mark.grade_level_id)
            else:
                grade = _grade_for_percentage(
                    bands, exam.grade_scale_id, percentage
                )
            subjects.append(
                {
                    "subject_id": mark.subject_id,
                    "subject_name": subject_names.get(
                        mark.subject_id, f"Subject {mark.subject_id}"
                    ),
                    "score": mark.score,
                    "max_marks": maximum,
                    "percentage": percentage,
                    "assessment_status": mark.assessment_status,
                    "grade": grade,
                }
            )
        dates = sorted(s.date for s in holder["sessions"] if s.date is not None)
        overall_grade = _grade_for_percentage(
            bands, exam.grade_scale_id, summary["percentage"]
        ) if exam.result_format_expectation == "marks" else None
        out.append(
            {
                "exam_id": exam.exam_id,
                "name": exam.name,
                "year_id": exam.year_id,
                "year_name": year_names.get(exam.year_id),
                "type_name": type_names.get(exam.type_id),
                "result_format": exam.result_format_expectation,
                "status": exam.status,
                "start_date": str(dates[0]) if dates else None,
                "end_date": str(dates[-1]) if dates else None,
                "subjects": subjects,
                **summary,
                "grade": overall_grade,
            }
        )
    return sorted(out, key=lambda row: (row["start_date"] or "", row["name"]))


def _attendance(db: Session, student_id: int,
                date_from=None, date_to=None) -> dict:
    """Counts over the student's attendance record, plus every marked day."""
    counts_query = db.query(Attendance.status, func.count()).filter(
        Attendance.student_id == student_id
    )
    counts_query = _date_range(counts_query, Attendance.date, date_from, date_to)
    counts = dict(counts_query.group_by(Attendance.status).all())
    present = counts.get("Present", 0)
    # The column is constrained to Present/Absent, but an older row with any
    # other status must still be counted as a marked day rather than vanish.
    absent = sum(n for status, n in counts.items() if status != "Present")
    marked = present + absent

    day_query = db.query(Attendance.date, Attendance.status).filter(
        Attendance.student_id == student_id
    )
    day_query = _date_range(day_query, Attendance.date, date_from, date_to)
    rows = day_query.order_by(Attendance.date.desc()).all()
    first_day = rows[-1][0] if rows else None
    last_day = rows[0][0] if rows else None

    return {
        "present": present,
        "absent": absent,
        "marked_days": marked,
        "percentage": _percentage(present, marked),
        "from_date": str(first_day) if first_day else None,
        "to_date": str(last_day) if last_day else None,
        "recent": [
            {"date": str(day), "status": status}
            for day, status in rows[:RECENT_ATTENDANCE_DAYS]
        ],
        "days": [
            {"date": str(day), "status": status}
            for day, status in rows
        ],
        "on_leave": 0,
        "half_day": 0,
    }


def student_report(db: Session, school_id: int, student_id: int,
                   year_id: int | None = None, exam_id: int | None = None,
                   period_id: int | None = None,
                   date_from=None, date_to=None) -> dict | None:
    student = _student_or_none(db, school_id, student_id)
    if student is None:
        return None

    marks_by_term = _marks_by_term(
        db, school_id, student_id, year_id, exam_id, period_id
    )
    return {
        "student": {
            "student_id": student.student_id,
            "name": student.name,
            "admission_no": student.admission_no,
            "roll_number": student.roll_number,
            "class_id": student.class_id,
            "class_name": _class_name(db, school_id, student.class_id),
            "date_of_birth": str(student.date_of_birth) if student.date_of_birth else None,
            "gender": student.gender,
            "photo_url": student.photo_url,
            "documents": _documents(student.documents),
            "recorded_on": str(student.created_at) if student.created_at else None,
            "guardians": _guardians(db, school_id, student.student_id),
        },
        "terms": [t["term"] for t in marks_by_term],
        "marks_by_term": marks_by_term,
        "examinations": _examinations(
            db, school_id, student_id, year_id, exam_id, period_id
        ),
        "attendance": _attendance(db, student.student_id, date_from, date_to),
    }


# ---- Per-staff report -------------------------------------------------------


DEFAULT_SALARY_MONTHS = 6


def _staff_or_none(db: Session, school_id: int, staff_id: int):
    """The staff member, but only if they belong to the caller's school."""
    return (
        db.query(Staff)
        .filter(Staff.staff_id == staff_id, Staff.school_id == school_id)
        .first()
    )


def _attendance_days(db: Session, school_id: int, staff_id: int,
                     month: str | None) -> list[dict]:
    """Every marked day, newest first, optionally narrowed to one 'YYYY-MM'."""
    q = db.query(
        StaffAttendance.date, StaffAttendance.status,
        StaffAttendance.check_in, StaffAttendance.check_out,
        StaffAttendance.remarks,
    ).filter(
        StaffAttendance.staff_id == staff_id,
        StaffAttendance.school_id == school_id,
    )
    if month:
        bounds = _month_bounds(month)
        if bounds is not None:
            q = q.filter(
                StaffAttendance.date >= bounds[0],
                StaffAttendance.date <= bounds[1],
            )
    return [
        {
            "date": str(day),
            "status": status,
            "check_in": str(check_in) if check_in else None,
            "check_out": str(check_out) if check_out else None,
            "remarks": remarks,
        }
        for day, status, check_in, check_out, remarks in (
            q.order_by(StaffAttendance.date.desc()).all()
        )
    ]


def _attendance_counts(db: Session, school_id: int, staff_id: int,
                       month: str | None) -> dict:
    """Present/absent/leave/half-day tallies over the whole register, or one
    month when `month` is given."""
    q = db.query(StaffAttendance.status, func.count()).filter(
        StaffAttendance.staff_id == staff_id,
        StaffAttendance.school_id == school_id,
    )
    if month:
        bounds = _month_bounds(month)
        if bounds is not None:
            q = q.filter(
                StaffAttendance.date >= bounds[0],
                StaffAttendance.date <= bounds[1],
            )
    counts = dict(q.group_by(StaffAttendance.status).all())
    return _staff_status_counts(counts)


def _staff_status_counts(counts: dict) -> dict:
    present = counts.get("Present", 0)
    absent = counts.get("Absent", 0)
    on_leave = counts.get("On leave", 0)
    half_day = counts.get("Half day", 0)
    # The column is constrained to those four statuses, but an older row with
    # anything else still counts as a marked day rather than vanishing.
    marked = present + absent + on_leave + half_day + sum(
        n for status, n in counts.items()
        if status not in ("Present", "Absent", "On leave", "Half day")
    )
    return {
        "present": present,
        "absent": absent,
        "on_leave": on_leave,
        "half_day": half_day,
        "marked_days": marked,
        "percentage": _percentage(present, marked),
    }


def _staff_attendance(db: Session, staff_id: int,
                      date_from=None, date_to=None,
                      school_id: int | None = None) -> dict:
    """Counts over the whole register, plus recent days and the day list."""
    count_query = db.query(
        StaffAttendance.status, func.count()
    ).filter(StaffAttendance.staff_id == staff_id)
    if school_id is not None:
        count_query = count_query.filter(StaffAttendance.school_id == school_id)
    count_query = _date_range(count_query, StaffAttendance.date, date_from, date_to)
    counts = dict(count_query.group_by(StaffAttendance.status).all())
    summary = _staff_status_counts(counts)

    day_query = db.query(
        StaffAttendance.date, StaffAttendance.status,
        StaffAttendance.check_in, StaffAttendance.check_out,
        StaffAttendance.remarks,
    ).filter(StaffAttendance.staff_id == staff_id)
    if school_id is not None:
        day_query = day_query.filter(StaffAttendance.school_id == school_id)
    day_query = _date_range(day_query, StaffAttendance.date, date_from, date_to)
    rows = day_query.order_by(StaffAttendance.date.desc()).all()

    days = [
        {
            "date": str(day),
            "status": status,
            "check_in": str(check_in) if check_in else None,
            "check_out": str(check_out) if check_out else None,
            "remarks": remarks,
        }
        for day, status, check_in, check_out, remarks in rows
    ]
    summary.update({
        "from_date": days[-1]["date"] if days else None,
        "to_date": days[0]["date"] if days else None,
        "recent": days[:RECENT_ATTENDANCE_DAYS],
        "days": days,
    })
    return summary


def _salary(db: Session, school_id: int, staff_id: int,
            months: int, today: date | None,
            window: list[str] | None = None,
            all_months: bool = False) -> dict:
    """The staff member's salary across a month window.

    The default window mirrors the accounts grid -- the same "last N months"
    the admin just used -- so the report and the grid cannot disagree about an
    unpaid month. An explicit window is used for a financial year.

    `all_months` returns every payment on record instead of a rolling window.
    The window is then the recorded months themselves, so an all-time history
    never invents a dash for a month that predates the account.
    """
    query = db.query(StaffSalary).filter(
        StaffSalary.staff_id == staff_id,
        StaffSalary.school_id == school_id,
    )
    if all_months:
        rows = query.order_by(StaffSalary.month).all()
        window = [row.month for row in rows]
    else:
        if window is None:
            window = _recent_months(months, today)
        # An explicit window (even empty) restricts results; None means no window filter.
        if window is not None:
            query = query.filter(StaffSalary.month.in_(window))
        rows = query.order_by(StaffSalary.month).all()
    records = [
        {
            "salary_id": row.salary_id,
            "month": row.month,
            "amount": float(row.amount),
            "paid_on": row.paid_on.isoformat() if row.paid_on else None,
            "note": row.note,
            "basic_salary": float(row.basic_salary) if row.basic_salary is not None else None,
            "allowances": float(row.allowances) if row.allowances is not None else None,
            "deductions": float(row.deductions) if row.deductions is not None else None,
            "gross_salary": float(row.gross_salary) if row.gross_salary is not None else None,
        }
        for row in rows
    ]
    months_paid = len(records)
    total_paid = sum(r["amount"] for r in records)
    return {
        "window": window,
        "window_size": len(window),
        "records": records,
        "months_paid": months_paid,
        # Every window slot without a payment is a month with no record. The
        # label is deliberately neutral: there is no salary-obligation table.
        "outstanding_months": len(window) - months_paid,
        "total_paid": round(total_paid, 2),
        "average_monthly": round(total_paid / months_paid, 2) if months_paid else None,
        "from_month": records[0]["month"] if records else None,
        "to_month": records[-1]["month"] if records else None,
    }


def staff_self_summary(
    db: Session,
    school_id: int,
    staff_id: int,
    months: int = DEFAULT_SALARY_MONTHS,
    salary_end: str | None = None,
    attendance_month: str | None = None,
    salary_all: bool = False,
) -> dict | None:
    """One staff member's own salary and attendance, for their profile page."""
    staff = _staff_or_none(db, school_id, staff_id)
    if staff is None:
        return None

    salary = _salary(
        db, school_id, staff_id, months, _month_anchor(salary_end),
        all_months=salary_all,
    )
    attendance = _attendance_counts(db, school_id, staff.staff_id, attendance_month)
    days = _attendance_days(db, school_id, staff.staff_id, attendance_month)

    span = (
        db.query(func.min(StaffAttendance.date), func.max(StaffAttendance.date))
        .filter(
            StaffAttendance.staff_id == staff.staff_id,
            StaffAttendance.school_id == school_id,
        )
        .one()
    )
    first_day, last_day = span

    attendance.update({
        "from_date": str(first_day) if first_day else None,
        "to_date": str(last_day) if last_day else None,
        "month": attendance_month,
        "days": days,
    })

    return {
        "staff": {
            "staff_id": staff.staff_id,
            "name": staff.name,
            "role": staff.role,
            "role_title": staff.role_title,
            "person_type": staff.person_type,
            "designation": staff.role_title or staff.role,
        },
        "salary": salary,
        "attendance": attendance,
    }


def _salary_window(db: Session, school_id: int, year_id: int | None,
                   salary_from: str | None, salary_to: str | None,
                   default_months: int = DEFAULT_SALARY_MONTHS) -> list[str] | None:
    year = _academic_year(db, school_id, year_id)
    months = _year_months(year)
    if months:
        return months
    if salary_from and salary_to:
        if salary_from > salary_to:
            # Reversed explicit range — signal to caller to reject the request.
            return None
        return _month_span(salary_from, salary_to)
    return _recent_months(default_months)


def staff_report(
    db: Session,
    school_id: int,
    staff_id: int,
    months: int = DEFAULT_SALARY_MONTHS,
    today: date | None = None,
    date_from=None,
    date_to=None,
    salary_from: str | None = None,
    salary_to: str | None = None,
    year_id: int | None = None,
) -> dict | None:
    staff = _staff_or_none(db, school_id, staff_id)
    if staff is None:
        return None

    window = None
    if year_id is not None or (salary_from and salary_to):
        window = _salary_window(
            db, school_id, year_id, salary_from, salary_to, months
        )
        if window is None:
            # Reversed explicit salary range — reject the request.
            raise ValueError("salary_from cannot be after salary_to")

    return {
        "staff": {
            "staff_id": staff.staff_id,
            "name": staff.name,
            "role": staff.role,
            "role_title": staff.role_title,
            "person_type": staff.person_type,
            # role_title is the refined label; role is the plain one.
            "designation": staff.role_title or staff.role,
            "phone": staff.phone,
            "email": staff.email,
            "date_of_birth": str(staff.date_of_birth) if staff.date_of_birth else None,
            "gender": staff.gender,
            "marital_status": staff.marital_status,
            "present_address": staff.present_address,
            "permanent_address": staff.permanent_address,
            "aadhaar_card": staff.aadhaar_card,
            "emergency_number": staff.emergency_number,
            "driving_license": staff.driving_license,
            "is_active": staff.is_active,
            "recorded_on": str(staff.created_at) if staff.created_at else None,
        },
        "salary": _salary(
            db, school_id, staff_id, months, today, window=window
        ),
        "attendance": _staff_attendance(
            db, staff.staff_id, date_from, date_to, school_id=school_id
        ),
    }


# ---- Paginated report tables ----------------------------------------------


def _paginate(rows: list, page: int, page_size: int) -> dict:
    total = len(rows)
    pages = max(1, ceil(total / page_size)) if page_size else 1
    page = max(1, min(page, pages))
    start = (page - 1) * page_size
    return {
        "items": rows[start:start + page_size],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
    }


def _sort_rows(rows: list, sort: str | None, order: str | None,
               keys: dict) -> list:
    key_fn = keys.get(sort or "", keys["default"])
    reverse = (order or "asc").lower() == "desc"
    # None sorts last in either direction: a missing percentage is not a low
    # percentage, so it should not lead a "worst first" list.
    present = [row for row in rows if key_fn(row) is not None]
    missing = [row for row in rows if key_fn(row) is None]
    return sorted(present, key=key_fn, reverse=reverse) + missing


def student_report_page(
    db: Session, school_id: int, q: str | None = None,
    class_id: int | None = None, year_id: int | None = None,
    exam_id: int | None = None, period_id: int | None = None,
    date_from=None, date_to=None, page: int = 1, page_size: int = 20,
    sort: str | None = None, order: str | None = None,
) -> dict:
    query = db.query(Student).filter(
        Student.school_id == school_id,
        Student.is_active.is_(True),
    )
    if class_id is not None:
        query = query.filter(Student.class_id == class_id)
    if q:
        like = f"%{q.strip()}%"
        query = query.filter(or_(
            Student.name.ilike(like),
            Student.admission_no.ilike(like),
            Student.roll_number.ilike(like),
        ))
    students = query.order_by(Student.name).all()
    if not students:
        return _paginate([], page, page_size)

    ids = [student.student_id for student in students]
    class_names = dict(
        db.query(SchoolClass.class_id, SchoolClass.name)
        .filter(SchoolClass.school_id == school_id)
        .all()
    )
    attendance = _student_attendance_map(
        db, school_id, ids, date_from, date_to
    )
    academic = _student_academic_map(
        db, school_id, ids, year_id, exam_id, period_id
    )

    rows = []
    for student in students:
        rows.append({
            "student_id": student.student_id,
            "name": student.name,
            "admission_no": student.admission_no,
            "roll_number": student.roll_number,
            "class_id": student.class_id,
            "class_name": class_names.get(student.class_id),
            "gender": student.gender,
            "photo_url": student.photo_url,
            "attendance": attendance.get(student.student_id) or {
                "present": 0, "absent": 0, "marked_days": 0, "percentage": None,
                "from_date": None, "to_date": None, "recent": [], "days": [],
                "on_leave": 0, "half_day": 0,
            },
            "academic": academic.get(student.student_id) or {
                "percentage": None, "obtained": None, "possible": None,
                "subjects_counted": 0, "subjects_total": 0,
                "exams_counted": 0, "incomplete": True,
            },
        })

    keys = {
        "default": lambda row: (row["class_name"] or "", row["name"].lower()),
        "name": lambda row: row["name"].lower(),
        "admission_no": lambda row: row["admission_no"].lower(),
        "class": lambda row: (row["class_name"] or "", row["name"].lower()),
        "attendance": lambda row: row["attendance"]["percentage"],
        "academic": lambda row: row["academic"]["percentage"],
        "gender": lambda row: row["gender"] or "",
    }
    rows = _sort_rows(rows, sort, order, keys)
    return _paginate(rows, page, page_size)


def _salary_row_map(db: Session, school_id: int, staff_ids: list[int],
                    window: list[str] | None) -> dict:
    if not staff_ids:
        return {}
    query = db.query(StaffSalary).filter(
        StaffSalary.school_id == school_id,
        StaffSalary.staff_id.in_(staff_ids),
    )
    # An explicit window (even empty) restricts results; None means no window filter.
    if window is not None:
        query = query.filter(StaffSalary.month.in_(window))
    rows = query.all()
    by_staff: dict[int, list] = {}
    for row in rows:
        by_staff.setdefault(row.staff_id, []).append(row)

    out = {}
    for staff_id in staff_ids:
        records = sorted(by_staff.get(staff_id, []), key=lambda row: row.month)
        total = sum(float(row.amount) for row in records)
        out[staff_id] = {
            "window": window,
            "window_size": len(window),
            "months_paid": len(records),
            "months_without_record": max(0, len(window) - len(records)),
            "total_paid": round(total, 2),
            "average_monthly": round(total / len(records), 2) if records else None,
            "from_month": records[0].month if records else None,
            "to_month": records[-1].month if records else None,
        }
    return out


def staff_report_page(
    db: Session, school_id: int, q: str | None = None,
    designation: str | None = None, year_id: int | None = None,
    salary_from: str | None = None, salary_to: str | None = None,
    date_from=None, date_to=None, page: int = 1, page_size: int = 20,
    sort: str | None = None, order: str | None = None,
) -> dict:
    query = db.query(Staff).filter(Staff.school_id == school_id)
    if designation:
        query = query.filter(
            func.coalesce(func.nullif(Staff.role_title, ""), Staff.role) == designation
        )
    if q:
        like = f"%{q.strip()}%"
        query = query.filter(or_(
            Staff.name.ilike(like),
            Staff.phone.ilike(like),
            Staff.email.ilike(like),
            Staff.role.ilike(like),
            Staff.role_title.ilike(like),
        ))
    staff_rows = query.order_by(Staff.name).all()
    if not staff_rows:
        return _paginate([], page, page_size)

    ids = [row.staff_id for row in staff_rows]
    window = _salary_window(
        db, school_id, year_id, salary_from, salary_to
    )
    if window is None:
        # Reversed explicit salary range — reject the request.
        raise ValueError("salary_from cannot be after salary_to")
    salary = _salary_row_map(db, school_id, ids, window)

    attendance_query = db.query(
        StaffAttendance.staff_id, StaffAttendance.status, func.count()
    ).filter(
        StaffAttendance.school_id == school_id,
        StaffAttendance.staff_id.in_(ids),
    )
    attendance_query = _date_range(
        attendance_query, StaffAttendance.date, date_from, date_to
    )
    counts: dict[int, dict] = {}
    for staff_id, status, count in attendance_query.group_by(
        StaffAttendance.staff_id, StaffAttendance.status
    ).all():
        counts.setdefault(staff_id, {})[status] = count

    # Per-staff date ranges, not combined across all staff.
    span_query = db.query(
        StaffAttendance.staff_id,
        func.min(StaffAttendance.date),
        func.max(StaffAttendance.date),
    ).filter(
        StaffAttendance.school_id == school_id,
        StaffAttendance.staff_id.in_(ids),
    )
    span_query = _date_range(
        span_query, StaffAttendance.date, date_from, date_to
    )
    spans = {
        staff_id: (first_day, last_day)
        for staff_id, first_day, last_day in span_query.group_by(
            StaffAttendance.staff_id
        ).all()
    }

    rows = []
    for staff in staff_rows:
        summary = _staff_status_counts(counts.get(staff.staff_id, {}))
        first_day, last_day = spans.get(staff.staff_id, (None, None))
        summary.update({
            "from_date": str(first_day) if first_day else None,
            "to_date": str(last_day) if last_day else None,
            "recent": [],
            "days": [],
        })
        rows.append({
            "staff_id": staff.staff_id,
            "name": staff.name,
            "role": staff.role,
            "role_title": staff.role_title,
            "designation": staff.role_title or staff.role,
            "person_type": staff.person_type,
            "phone": staff.phone,
            "email": staff.email,
            "is_active": bool(staff.is_active),
            "attendance": summary,
            "salary": salary.get(staff.staff_id) or {
                "window": window, "window_size": len(window),
                "months_paid": 0, "months_without_record": len(window),
                "total_paid": 0.0, "average_monthly": None,
                "from_month": None, "to_month": None,
            },
        })

    keys = {
        "default": lambda row: row["name"].lower(),
        "name": lambda row: row["name"].lower(),
        "designation": lambda row: (row["designation"] or "", row["name"].lower()),
        "attendance": lambda row: row["attendance"]["percentage"],
        "salary": lambda row: row["salary"]["months_paid"],
        "person_type": lambda row: row["person_type"],
    }
    rows = _sort_rows(rows, sort, order, keys)
    return _paginate(rows, page, page_size)


# ---- Dashboard -------------------------------------------------------------


def _class_attendance_rows(db: Session, school_id: int,
                           class_id: int | None, date_from, date_to) -> list[dict]:
    query = (
        db.query(
            Student.class_id,
            Attendance.status,
            func.count(Attendance.attendance_id),
        )
        .join(Student, Student.student_id == Attendance.student_id)
        .filter(Student.school_id == school_id, Student.is_active.is_(True))
    )
    if class_id is not None:
        query = query.filter(Student.class_id == class_id)
    query = _date_range(query, Attendance.date, date_from, date_to)
    counts: dict[int, dict] = {}
    for class_id_value, status, count in query.group_by(
        Student.class_id, Attendance.status
    ).all():
        counts.setdefault(class_id_value, {})[status] = count

    classes = (
        db.query(SchoolClass)
        .filter(SchoolClass.school_id == school_id, SchoolClass.is_active.is_(True))
        .order_by(SchoolClass.name)
        .all()
    )
    if class_id is not None:
        classes = [row for row in classes if row.class_id == class_id]
    rows = []
    for school_class in classes:
        status_counts = counts.get(school_class.class_id, {})
        present = status_counts.get("Present", 0)
        absent = sum(
            n for status, n in status_counts.items() if status != "Present"
        )
        marked = present + absent
        rows.append({
            "class_id": school_class.class_id,
            "class_name": school_class.name,
            "present": present,
            "absent": absent,
            "marked_days": marked,
            "percentage": _percentage(present, marked),
        })
    return rows


def _daily_attendance_rows(db: Session, school_id: int,
                           class_id: int | None, date_from, date_to,
                           limit: int = 60) -> list[dict]:
    query = (
        db.query(Attendance.date, Attendance.status, func.count())
        .join(Student, Student.student_id == Attendance.student_id)
        .filter(Student.school_id == school_id, Student.is_active.is_(True))
    )
    if class_id is not None:
        query = query.filter(Student.class_id == class_id)
    query = _date_range(query, Attendance.date, date_from, date_to)
    rows = query.group_by(Attendance.date, Attendance.status).all()
    by_date: dict[str, dict] = {}
    for day, status, count in rows:
        key = str(day)
        by_date.setdefault(key, {"date": key, "present": 0, "absent": 0})
        if status == "Present":
            by_date[key]["present"] = count
        else:
            by_date[key]["absent"] += count
    daily = sorted(by_date.values(), key=lambda row: row["date"])
    daily = daily[-limit:]
    for row in daily:
        marked = row["present"] + row["absent"]
        row["marked_days"] = marked
        row["percentage"] = _percentage(row["present"], marked)
    return daily


def _monthly_attendance_rows(daily: list[dict]) -> list[dict]:
    by_month: dict[str, dict] = {}
    for row in daily:
        month = row["date"][:7]
        holder = by_month.setdefault(
            month, {"month": month, "present": 0, "absent": 0}
        )
        holder["present"] += row["present"]
        holder["absent"] += row["absent"]
    monthly = sorted(by_month.values(), key=lambda row: row["month"])
    for row in monthly:
        marked = row["present"] + row["absent"]
        row["marked_days"] = marked
        row["percentage"] = _percentage(row["present"], marked)
    return monthly


def _financial_rows(db: Session, model, school_id: int,
                    window: list[str], person_field: str) -> list[dict]:
    query = db.query(model).filter(model.school_id == school_id)
    if window:
        query = query.filter(model.month.in_(window))
    rows = query.all()
    return rows


def _monthly_amounts(rows: list[dict]) -> list[dict]:
    by_month: dict[str, dict] = {}
    for row in rows:
        holder = by_month.setdefault(
            row["month"], {"month": row["month"], "amount": 0.0, "payments": 0}
        )
        holder["amount"] = round(holder["amount"] + row["amount"], 2)
        holder["payments"] += 1
    return sorted(by_month.values(), key=lambda row: row["month"])


def _fee_summary(rows) -> dict:
    amounts = [
        {
            "month": row.month,
            "amount": float(row.amount),
        }
        for row in rows
    ]
    total = sum(row["amount"] for row in amounts)
    return {
        "total_recorded": round(total, 2),
        "payments_count": len(rows),
        "students_paid": len({row.student_id for row in rows}),
        "from_month": min((row["month"] for row in amounts), default=None),
        "to_month": max((row["month"] for row in amounts), default=None),
        "monthly": _monthly_amounts(amounts),
    }


def _payroll_summary(rows) -> dict:
    amounts = [
        {
            "month": row.month,
            "amount": float(row.amount),
        }
        for row in rows
    ]
    total = sum(row["amount"] for row in amounts)
    return {
        "total_recorded": round(total, 2),
        "payments_count": len(rows),
        "staff_paid": len({row.staff_id for row in rows}),
        "from_month": min((row["month"] for row in amounts), default=None),
        "to_month": max((row["month"] for row in amounts), default=None),
        "monthly": _monthly_amounts(amounts),
    }


def _recent_payments(db: Session, school_id: int,
                     fee_rows: list, salary_rows: list) -> list[dict]:
    fee_names = dict(
        db.query(Student.student_id, Student.name)
        .filter(Student.school_id == school_id)
        .all()
    ) if fee_rows else {}
    staff_names = dict(
        db.query(Staff.staff_id, Staff.name)
        .filter(Staff.school_id == school_id)
        .all()
    ) if salary_rows else {}
    payments = []
    for row in fee_rows:
        payments.append({
            "kind": "fee",
            "person_id": row.student_id,
            "person_name": fee_names.get(row.student_id, f"Student {row.student_id}"),
            "month": row.month,
            "amount": float(row.amount),
            "paid_on": row.paid_on.isoformat() if row.paid_on else None,
            "note": row.note,
        })
    for row in salary_rows:
        payments.append({
            "kind": "salary",
            "person_id": row.staff_id,
            "person_name": staff_names.get(row.staff_id, f"Staff {row.staff_id}"),
            "month": row.month,
            "amount": float(row.amount),
            "paid_on": row.paid_on.isoformat() if row.paid_on else None,
            "note": row.note,
        })
    payments.sort(
        key=lambda row: (row["paid_on"] or "", row["month"]),
        reverse=True,
    )
    return payments[:12]


def _academic_group_rows(rows, student_class: dict) -> tuple[list, list, list]:
    """Class, subject and examination performance from one mark read."""
    class_groups: dict[int, dict] = {}
    subject_groups: dict[int, dict] = {}
    exam_groups: dict[int, dict] = {}
    for mark, session, exam in rows:
        assessed = mark.assessment_status == "present"
        scored = assessed and mark.score is not None
        maximum = _row_max(mark)
        if scored and maximum:
            obtained, possible = mark.score, maximum
        else:
            obtained, possible = 0, 0

        class_id = student_class.get(mark.student_id)
        if class_id is not None:
            holder = class_groups.setdefault(
                class_id, {"obtained": 0, "possible": 0, "students": set(), "marks": 0}
            )
            holder["obtained"] += obtained
            holder["possible"] += possible
            holder["marks"] += 1 if scored else 0
            if assessed:
                holder["students"].add(mark.student_id)

        holder = subject_groups.setdefault(
            mark.subject_id,
            {"obtained": 0, "possible": 0, "students": set(), "marks": 0},
        )
        holder["obtained"] += obtained
        holder["possible"] += possible
        holder["marks"] += 1 if scored else 0
        if assessed:
            holder["students"].add(mark.student_id)

        if exam is not None:
            holder = exam_groups.setdefault(
                exam.exam_id,
                {
                    "exam": exam,
                    "obtained": 0,
                    "possible": 0,
                    "students": set(),
                    "subjects": set(),
                    "marks": 0,
                },
            )
            holder["obtained"] += obtained
            holder["possible"] += possible
            holder["subjects"].add(mark.subject_id)
            holder["marks"] += 1 if scored else 0
            if assessed:
                holder["students"].add(mark.student_id)
    return class_groups, subject_groups, exam_groups


def dashboard(
    db: Session, school_id: int, year_id: int | None = None,
    date_from=None, date_to=None, class_id: int | None = None,
    exam_id: int | None = None, period_id: int | None = None,
) -> dict:
    year = _academic_year(db, school_id, year_id)
    # The academic year is the default reporting period: selecting it without
    # a narrower range should describe that year, not all history.
    from_date = date_from or (year.start_date if year else None)
    to_date = date_to or (year.end_date if year else None)

    student_query = db.query(Student).filter(
        Student.school_id == school_id,
        Student.is_active.is_(True),
    )
    if class_id is not None:
        student_query = student_query.filter(Student.class_id == class_id)
    students = student_query.order_by(Student.name).all()
    student_ids = [student.student_id for student in students]
    student_class = {student.student_id: student.class_id for student in students}

    class_rows = (
        db.query(SchoolClass)
        .filter(SchoolClass.school_id == school_id, SchoolClass.is_active.is_(True))
        .order_by(SchoolClass.name)
        .all()
    )
    class_names = {row.class_id: row.name for row in class_rows}
    if class_id is not None:
        class_names = {
            key: value for key, value in class_names.items() if key == class_id
        }

    attendance_map = _student_attendance_map(
        db, school_id, student_ids, from_date, to_date
    )
    total_present = sum(row["present"] for row in attendance_map.values())
    total_absent = sum(row["absent"] for row in attendance_map.values())
    total_marked = total_present + total_absent

    academic_map = _student_academic_map(
        db, school_id, student_ids, year_id, exam_id, period_id
    )
    academic_rows = _mark_rows(
        db, school_id, student_ids, year_id, exam_id, period_id
    )
    # Students who sat assessments (present), regardless of score/grade format.
    assessed_academic = [
        mark for mark, _session, _exam in academic_rows
        if mark.assessment_status == "present"
    ]
    # Only marks with numeric scores contribute to obtained/possible/percentage.
    scored_academic = [
        mark for mark in assessed_academic
        if mark.score is not None
    ]
    obtained = sum(mark.score for mark in scored_academic)
    possible = sum(_row_max(mark) or 0 for mark in scored_academic)
    session_dates = sorted(
        session.date for _mark, session, _exam in academic_rows
        if session is not None and session.date is not None
    )
    exam_ids = {
        exam.exam_id for _mark, _session, exam in academic_rows
        if exam is not None
    }

    staff_rows = (
        db.query(Staff)
        .filter(Staff.school_id == school_id)
        .order_by(Staff.name)
        .all()
    )

    # ---- student analytics ----
    strength: dict[int, dict] = {}
    for student in students:
        holder = strength.setdefault(
            student.class_id,
            {"class_id": student.class_id,
             "class_name": class_names.get(student.class_id, "Unassigned"),
             "students": 0, "male": 0, "female": 0, "other": 0},
        )
        holder["students"] += 1
        gender = (student.gender or "").lower()
        if gender == "male":
            holder["male"] += 1
        elif gender == "female":
            holder["female"] += 1
        else:
            holder["other"] += 1
    by_class = sorted(strength.values(), key=lambda row: row["class_name"])

    gender_counts: dict[str, int] = {}
    for student in students:
        label = student.gender or "Not recorded"
        gender_counts[label] = gender_counts.get(label, 0) + 1
    gender_rows = [
        {"gender": label, "count": count}
        for label, count in sorted(gender_counts.items())
    ]

    admissions: dict[str, int] = {}
    for student in students:
        created = student.created_at
        if created is None:
            continue
        month = created.strftime("%Y-%m") if hasattr(created, "strftime") else str(created)[:7]
        admissions[month] = admissions.get(month, 0) + 1
    admission_rows = [
        {"month": month, "count": count}
        for month, count in sorted(admissions.items())
    ]

    class_attendance = _class_attendance_rows(
        db, school_id, class_id, from_date, to_date
    )
    daily_attendance = _daily_attendance_rows(
        db, school_id, class_id, from_date, to_date
    )
    monthly_attendance = _monthly_attendance_rows(daily_attendance)

    # ---- academic analytics ----
    class_groups, subject_groups, exam_groups = _academic_group_rows(
        academic_rows, student_class
    )
    subject_names = dict(
        db.query(Subject.subject_id, Subject.name)
        .filter(Subject.school_id == school_id)
        .all()
    )
    year_names = dict(
        db.query(AcademicYear.year_id, AcademicYear.name)
        .filter(AcademicYear.school_id == school_id)
        .all()
    )
    by_class_perf = []
    for class_id_value, holder in class_groups.items():
        by_class_perf.append({
            "class_id": class_id_value,
            "class_name": class_names.get(class_id_value, "Unassigned"),
            "obtained": holder["obtained"] if holder["possible"] else None,
            "possible": holder["possible"] or None,
            "percentage": (
                marks_policy.round_percentage(
                    holder["obtained"], holder["possible"]
                )
            ),
            "students_assessed": len(holder["students"]),
            "marks_counted": holder["marks"],
        })
    by_class_perf.sort(key=lambda row: row["class_name"])

    subject_perf = []
    for subject_id_value, holder in subject_groups.items():
        subject_perf.append({
            "subject_id": subject_id_value,
            "subject_name": subject_names.get(
                subject_id_value, f"Subject {subject_id_value}"
            ),
            "obtained": holder["obtained"] if holder["possible"] else None,
            "possible": holder["possible"] or None,
            "percentage": (
                marks_policy.round_percentage(
                    holder["obtained"], holder["possible"]
                )
            ),
            "students_count": len(holder["students"]),
            "marks_counted": holder["marks"],
        })
    subject_perf.sort(key=lambda row: row["subject_name"])

    exam_perf = []
    for exam_id_value, holder in exam_groups.items():
        exam = holder["exam"]
        exam_perf.append({
            "exam_id": exam_id_value,
            "exam_name": exam.name,
            "year_id": exam.year_id,
            "year_name": year_names.get(exam.year_id),
            "result_format": exam.result_format_expectation,
            "obtained": holder["obtained"] if holder["possible"] else None,
            "possible": holder["possible"] or None,
            "percentage": (
                marks_policy.round_percentage(
                    holder["obtained"], holder["possible"]
                )
            ),
            "students_assessed": len(holder["students"]),
            "subjects_counted": len(holder["subjects"]),
        })
    exam_perf.sort(key=lambda row: (row["year_name"] or "", row["exam_name"]))

    # ---- staff analytics ----
    designation_counts: dict[str, int] = {}
    for staff in staff_rows:
        label = staff.role_title or staff.role or "Unspecified"
        designation_counts[label] = designation_counts.get(label, 0) + 1
    designation_rows = [
        {"value": label, "count": count}
        for label, count in sorted(designation_counts.items())
    ]

    staff_attendance_query = db.query(
        StaffAttendance.status, func.count()
    ).filter(StaffAttendance.school_id == school_id)
    staff_attendance_query = _date_range(
        staff_attendance_query, StaffAttendance.date, from_date, to_date
    )
    staff_attendance = _staff_status_counts(dict(
        staff_attendance_query.group_by(StaffAttendance.status).all()
    ))
    staff_span_query = db.query(
        func.min(StaffAttendance.date), func.max(StaffAttendance.date)
    ).filter(StaffAttendance.school_id == school_id)
    staff_span_query = _date_range(
        staff_span_query, StaffAttendance.date, from_date, to_date
    )
    staff_first, staff_last = staff_span_query.one()
    staff_attendance.update({
        "from_date": str(staff_first) if staff_first else None,
        "to_date": str(staff_last) if staff_last else None,
    })

    salary_window = _salary_window(db, school_id, year_id, None, None)
    salary_rows = _financial_rows(db, StaffSalary, school_id, salary_window, "staff_id")
    payroll = _payroll_summary(salary_rows)

    fee_window = _year_months(year)
    if not fee_window and from_date and to_date:
        fee_window = _month_span(str(from_date)[:7], str(to_date)[:7])
    fee_rows = _financial_rows(db, StudentFee, school_id, fee_window, "student_id")
    fees = _fee_summary(fee_rows)

    return {
        "school_id": school_id,
        "students": len(students),
        "staff": len(staff_rows),
        "classes": len(class_names),
        "attendance": {
            "percentage": _percentage(total_present, total_marked),
            "present": total_present,
            "absent": total_absent,
            "marked_days": total_marked,
            "from_date": (
                min((row["from_date"] for row in attendance_map.values()
                     if row["from_date"]), default=None)
            ),
            "to_date": (
                max((row["to_date"] for row in attendance_map.values()
                     if row["to_date"]), default=None)
            ),
        },
        "academic": {
            "percentage": marks_policy.round_percentage(obtained, possible),
            "obtained": obtained if scored_academic else None,
            "possible": possible or None,
            "marks_counted": len(scored_academic),
            "students_assessed": len({
                mark.student_id for mark in assessed_academic
            }),
            "exams_counted": len(exam_ids),
            "incomplete_rows": sum(
                1 for mark, _session, _exam in academic_rows
                if mark.assessment_status != "present"
            ),
            "from_date": str(session_dates[0]) if session_dates else None,
            "to_date": str(session_dates[-1]) if session_dates else None,
        },
        "academic_years": _year_options(db, school_id),
        "class_options": _class_options(db, school_id),
        "examinations": _exam_options(db, school_id),
        "student_analytics": {
            "by_class": by_class,
            "gender": gender_rows,
            "admissions_by_month": admission_rows,
            "attendance_by_class": class_attendance,
        },
        "academic_analytics": {
            "by_class": by_class_perf,
            "by_subject": subject_perf,
            "by_exam": exam_perf,
        },
        "staff_analytics": {
            "total": len(staff_rows),
            "active": sum(1 for staff in staff_rows if staff.is_active),
            "by_designation": designation_rows,
            "attendance": staff_attendance,
            "payroll": payroll,
        },
        "attendance_analytics": {
            "by_class": class_attendance,
            "daily": daily_attendance,
            "monthly": monthly_attendance,
        },
        "financial_analytics": {
            "fees": fees,
            "payroll": payroll,
            "recent_payments": _recent_payments(
                db, school_id, fee_rows, salary_rows
            ),
        },
    }


# ---- Teacher dashboard ----------------------------------------------------
#
# Read-only composition for the signed-in teacher. The caller never supplies a
# staff id, class id or school id; all of them are resolved from the JWT-backed
# CurrentUser in the router. Each sub-query is school-scoped at the point where
# rows are read, so a teacher cannot widen the dashboard by guessing ids.

_TEACHER_ATTENDANCE_LOOKBACK_DAYS = 30
_TEACHER_TREND_DAYS = 14
_TEACHER_REPEAT_ABSENCE_THRESHOLD = 3
_TEACHER_ATTENTION_ATTENDANCE_THRESHOLD = 75.0
_TEACHER_ATTENTION_MARK_THRESHOLD = 40.0
_TEACHER_LEAVE_HORIZON_DAYS = 30


def _parse_period_bounds(period_time: str | None) -> tuple[time | None, time | None]:
    if not period_time:
        return None, None
    parts = [part.strip() for part in period_time.split("-", 1)]
    if len(parts) != 2:
        return None, None
    try:
        return tuple(datetime.strptime(part, "%I:%M %p").time() for part in parts)
    except ValueError:
        return None, None


def _attendance_percent(present: int, marked: int) -> float | None:
    return round(present * 100.0 / marked, 1) if marked else None


def _mark_percent_expression():
    """Normalize a mark to a percentage using its captured maximum.

    Legacy rows have no ``max_marks`` and are already out of 100. Session rows
    keep the maximum that was captured at publish time, so 30/50 is 60% rather
    than being reported as 30%.
    """
    return case(
        (Mark.max_marks.isnot(None), Mark.score * 100.0 / Mark.max_marks),
        else_=Mark.score,
    )


def _holiday_for_date(db: Session, school_id: int, day: date):
    return (
        db.query(Holiday)
        .filter(Holiday.school_id == school_id, Holiday.holiday_date == day)
        .order_by(Holiday.holiday_id)
        .first()
    )


def _subject_map(db: Session, school_id: int, subject_ids: set[int]) -> dict[int, str]:
    if not subject_ids:
        return {}
    return dict(
        db.query(Subject.subject_id, Subject.name)
        .filter(Subject.school_id == school_id, Subject.subject_id.in_(subject_ids))
        .all()
    )


def _class_map(db: Session, school_id: int, class_ids: set[int]) -> dict[int, str]:
    if not class_ids:
        return {}
    return dict(
        db.query(SchoolClass.class_id, SchoolClass.name)
        .filter(SchoolClass.school_id == school_id, SchoolClass.class_id.in_(class_ids))
        .all()
    )


def _student_counts(db: Session, class_ids: set[int]) -> dict[int, int]:
    if not class_ids:
        return {}
    return dict(
        db.query(Student.class_id, func.count(Student.student_id))
        .filter(Student.class_id.in_(class_ids), Student.is_active.is_(True))
        .group_by(Student.class_id)
        .all()
    )


def _attendance_today(db: Session, class_ids: set[int], today: date) -> dict[int, dict]:
    result = {
        class_id: {"present": 0, "absent": 0, "total": 0, "marked": 0, "percent": None}
        for class_id in class_ids
    }
    if not class_ids:
        return result
    rows = (
        db.query(Student.class_id, Attendance.status, func.count(Attendance.attendance_id))
        .join(Student, Student.student_id == Attendance.student_id)
        .filter(
            Attendance.class_id.in_(class_ids),
            Student.class_id.in_(class_ids),
            Student.class_id == Attendance.class_id,
            Student.is_active.is_(True),
            Attendance.date == today,
        )
        .group_by(Student.class_id, Attendance.status)
        .all()
    )
    for class_id, status, count in rows:
        bucket = result.setdefault(
            class_id, {"present": 0, "absent": 0, "total": 0, "marked": 0, "percent": None}
        )
        if status == "Present":
            bucket["present"] = count
        elif status == "Absent":
            bucket["absent"] = count
    for bucket in result.values():
        bucket["marked"] = bucket["present"] + bucket["absent"]
        bucket["percent"] = _attendance_percent(bucket["present"], bucket["marked"])
    return result


def _approved_leave_today(db: Session, class_ids: set[int], today: date) -> dict[int, int]:
    if not class_ids:
        return {}
    rows = (
        db.query(Student.class_id, func.count(distinct(Student.student_id)))
        .select_from(LeaveRequest)
        .join(Student, Student.student_id == LeaveRequest.student_id)
        .filter(
            Student.class_id.in_(class_ids),
            Student.is_active.is_(True),
            LeaveRequest.status == "Approved",
            LeaveRequest.from_date <= today,
            LeaveRequest.to_date >= today,
        )
        .group_by(Student.class_id)
        .all()
    )
    return {class_id: count for class_id, count in rows}


def _timetable_today(
    db: Session,
    school_id: int,
    staff_id: int,
    class_ids: set[int],
    class_names: dict[int, str],
    today: date,
) -> dict:
    day_of_week = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[today.weekday()]
    holiday = _holiday_for_date(db, school_id, today)
    entries: list[TimetableEntry] = []
    if class_ids:
        query = db.query(TimetableEntry).filter(
            TimetableEntry.school_id == school_id,
            TimetableEntry.class_id.in_(class_ids),
            TimetableEntry.day_of_week == day_of_week,
            TimetableEntry.staff_id == staff_id,
        )
        if holiday is not None:
            query = query.filter(TimetableEntry.is_holiday_override.is_(True))
        entries = query.all()

    period_ids = {entry.period_id for entry in entries if entry.period_id is not None}
    periods = {
        row.period_id: row
        for row in db.query(Period).filter(Period.period_id.in_(period_ids)).all()
    } if period_ids else {}
    subject_ids = {entry.subject_id for entry in entries if entry.subject_id is not None}
    subject_names = _subject_map(db, school_id, subject_ids)
    now = datetime.now().time()
    rows = []
    for entry in entries:
        period = periods.get(entry.period_id)
        start = entry.period_start_time
        end = entry.period_end_time
        if period is not None:
            period_start, period_end = _parse_period_bounds(period.period_time)
            start = start or period_start
            end = end or period_end
        is_current = bool(start and end and start <= now <= end)
        is_upcoming = bool(start and start > now)
        rows.append({
            "date": today,
            "entry_id": entry.entry_id,
            "period_id": entry.period_id,
            "period_no": period.period_no if period is not None else None,
            "start_time": start,
            "end_time": end,
            "subject_id": entry.subject_id,
            "subject_name": subject_names.get(entry.subject_id),
            "class_id": entry.class_id,
            "class_name": class_names.get(entry.class_id, f"Class #{entry.class_id}"),
            "is_current": is_current,
            "is_upcoming": is_upcoming,
        })
    rows.sort(key=lambda row: (row["start_time"] is None, row["start_time"] or time.max, row["period_no"] or 0))
    return {
        "date": today,
        "day_of_week": day_of_week,
        "is_holiday": holiday is not None,
        "holiday_name": holiday.occasion if holiday is not None else None,
        "periods": rows,
    }


def _pending_attendance(
    db: Session,
    school_id: int,
    staff_id: int,
    assignments: list[dict],
    class_names: dict[int, str],
    subject_names: dict[int, str],
    student_counts: dict[int, int],
    today: date,
) -> dict:
    items = []
    seen = set()
    for assignment in assignments:
        class_id = assignment["class_id"]
        subject_id = assignment["subject_id"]
        key = (class_id, subject_id)
        if key in seen:
            continue
        seen.add(key)
        session = (
            db.query(AttendanceSession)
            .filter(
                AttendanceSession.school_id == school_id,
                AttendanceSession.class_id == class_id,
                AttendanceSession.subject_id == subject_id,
                AttendanceSession.attendance_date == today,
            )
            .first()
        )
        total = student_counts.get(class_id, 0)
        if session is not None:
            # The attendance service refuses to open a draft owned by another
            # teacher. Mirror that rule here so one teacher's dashboard cannot
            # disclose a colleague's draft sheet id and counts.
            if session.responsible_staff_id not in (None, staff_id):
                continue
            if session.workflow_status != "draft":
                continue
            marked = (
                db.query(func.count(Attendance.attendance_id))
                .select_from(Attendance)
                .join(Student, Student.student_id == Attendance.student_id)
                .filter(
                    Attendance.session_id == session.session_id,
                    Attendance.status.in_(("Present", "Absent")),
                    Attendance.class_id == class_id,
                    Student.class_id == class_id,
                    Student.is_active.is_(True),
                )
                .scalar()
            ) or 0
            items.append({
                "session_id": session.session_id,
                "class_id": class_id,
                "class_name": class_names.get(class_id, f"Class #{class_id}"),
                "subject_id": subject_id,
                "subject_name": subject_names.get(subject_id),
                "date": today,
                "workflow_status": session.workflow_status,
                "marked": marked,
                "total": total,
                "missing": max(total - marked, 0),
            })
            continue
        already_submitted = (
            db.query(Attendance.attendance_id)
            .filter(
                Attendance.class_id == class_id,
                Attendance.date == today,
                Attendance.marked_by == staff_id,
                Attendance.workflow_status.in_(("submitted", "locked")),
            )
            .first()
        )
        if already_submitted is not None:
            continue
        items.append({
            "session_id": None,
            "class_id": class_id,
            "class_name": class_names.get(class_id, f"Class #{class_id}"),
            "subject_id": subject_id,
            "subject_name": subject_names.get(subject_id),
            "date": today,
            "workflow_status": "not_started",
            "marked": 0,
            "total": total,
            "missing": total,
        })
    items.sort(key=lambda row: (row["class_name"], row["subject_name"] or ""))
    return {"count": len(items), "items": items}


def _pending_marks(
    db: Session,
    school_id: int,
    assignments: list[dict],
    class_names: dict[int, str],
    subject_names: dict[int, str],
    student_counts: dict[int, int],
    today: date,
    examinations_enabled: bool,
) -> dict:
    if not examinations_enabled:
        return {"count": 0, "items": []}
    items = []
    seen = set()
    for assignment in assignments:
        class_id = assignment["class_id"]
        subject_id = assignment["subject_id"]
        key = (class_id, subject_id)
        if key in seen:
            continue
        seen.add(key)
        rows = (
            db.query(ExaminationSession, Examination)
            .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
            .filter(
                Examination.school_id == school_id,
                ExaminationSession.class_id == class_id,
                ExaminationSession.subject_id == subject_id,
                ExaminationSession.date <= today,
                ExaminationSession.status != "cancelled",
                Examination.status != "cancelled",
            )
            .order_by(ExaminationSession.date.desc(), ExaminationSession.session_id.desc())
            .all()
        )
        total = student_counts.get(class_id, 0)
        session_ids = [session.session_id for session, _ in rows]
        entered_by_session = {}
        if session_ids:
            # One aggregate per class/subject keeps the denominator and the
            # numerator on the same active roster, without a query per session.
            entered_by_session = dict(
                db.query(Mark.examination_session_id, func.count(Mark.mark_id))
                .join(Student, Student.student_id == Mark.student_id)
                .filter(
                    Mark.examination_session_id.in_(session_ids),
                    Student.class_id == class_id,
                    Student.is_active.is_(True),
                )
                .group_by(Mark.examination_session_id)
                .all()
            )
        for session, exam in rows:
            entered = entered_by_session.get(session.session_id, 0)
            missing = max(total - entered, 0)
            if missing <= 0:
                continue
            items.append({
                "session_id": session.session_id,
                "exam_id": exam.exam_id,
                "exam_name": exam.name,
                "class_id": class_id,
                "class_name": class_names.get(class_id, f"Class #{class_id}"),
                "subject_id": subject_id,
                "subject_name": subject_names.get(subject_id),
                "date": session.date,
                "total": total,
                "entered": entered,
                "missing": missing,
                "status": session.status,
            })
    items.sort(key=lambda row: (row["date"], row["class_name"], row["subject_name"] or ""))
    return {"count": len(items), "items": items}


def _attendance_trend(db: Session, class_id: int, today: date) -> list[dict]:
    start = today - timedelta(days=_TEACHER_TREND_DAYS - 1)
    rows = (
        db.query(Attendance.date, Attendance.status, func.count())
        .filter(
            Attendance.class_id == class_id,
            Attendance.date >= start,
            Attendance.date <= today,
        )
        .group_by(Attendance.date, Attendance.status)
        .all()
    )
    by_date = {
        start + timedelta(days=offset): {"date": start + timedelta(days=offset), "present": 0, "absent": 0}
        for offset in range(_TEACHER_TREND_DAYS)
    }
    for day, status, count in rows:
        if day in by_date and status in ("Present", "Absent"):
            by_date[day][status.lower()] = count
    return list(by_date.values())


def _subject_performance(
    db: Session,
    class_id: int,
    total: int,
    subject_id: int | None = None,
    examinations_enabled: bool = True,
) -> list[dict]:
    query = (
        db.query(
            Mark.subject_id,
            Subject.name,
            func.avg(_mark_percent_expression()),
            func.count(Mark.mark_id),
        )
        .join(Student, Student.student_id == Mark.student_id)
        .join(Subject, Subject.subject_id == Mark.subject_id)
        .filter(
            Student.class_id == class_id,
            Student.is_active.is_(True),
            Mark.score.isnot(None),
        )
    )
    if not examinations_enabled:
        query = query.filter(Mark.examination_session_id.is_(None))
    if subject_id is not None:
        query = query.filter(Mark.subject_id == subject_id)
    rows = query.group_by(Mark.subject_id, Subject.name).order_by(Subject.name).all()
    return [
        {
            "subject_id": subject_id_value,
            "subject_name": subject_name,
            "average": round(float(average), 1) if average is not None else None,
            "entered": entered,
            "total": total,
        }
        for subject_id_value, subject_name, average, entered in rows
    ]


def _repeated_absences(db: Session, class_id: int, today: date) -> list[dict]:
    start = today - timedelta(days=_TEACHER_ATTENDANCE_LOOKBACK_DAYS)
    rows = (
        db.query(Student.student_id, Student.name, func.count(Attendance.attendance_id))
        .join(Attendance, Attendance.student_id == Student.student_id)
        .filter(
            Student.class_id == class_id,
            Student.is_active.is_(True),
            Attendance.status == "Absent",
            Attendance.date >= start,
            Attendance.date <= today,
        )
        .group_by(Student.student_id, Student.name)
        .having(func.count(Attendance.attendance_id) >= _TEACHER_REPEAT_ABSENCE_THRESHOLD)
        .order_by(func.count(Attendance.attendance_id).desc(), Student.name)
        .limit(5)
        .all()
    )
    return [
        {"student_id": student_id, "student_name": name, "absences": count}
        for student_id, name, count in rows
    ]


def _attention_students(
    db: Session, class_id: int, today: date, examinations_enabled: bool = True
) -> list[dict]:
    start = today - timedelta(days=_TEACHER_ATTENDANCE_LOOKBACK_DAYS)
    attendance_rows = (
        db.query(
            Student.student_id,
            Student.name,
            func.count(Attendance.attendance_id),
            func.sum(case((Attendance.status == "Absent", 1), else_=0)),
        )
        .join(Attendance, Attendance.student_id == Student.student_id)
        .filter(
            Student.class_id == class_id,
            Student.is_active.is_(True),
            Attendance.date >= start,
            Attendance.date <= today,
            Attendance.status.in_(("Present", "Absent")),
        )
        .group_by(Student.student_id, Student.name)
        .all()
    )
    marks_query = (
        db.query(Mark.student_id, Student.name, func.avg(_mark_percent_expression()))
        .join(Student, Student.student_id == Mark.student_id)
        .filter(
            Student.class_id == class_id,
            Student.is_active.is_(True),
            Mark.score.isnot(None),
        )
    )
    if not examinations_enabled:
        marks_query = marks_query.filter(Mark.examination_session_id.is_(None))
    mark_rows = marks_query.group_by(Mark.student_id, Student.name).all()

    attendance_by_student = {}
    student_names = {}
    for student_id, name, marked, absent in attendance_rows:
        student_names[student_id] = name
        attendance_by_student[student_id] = (int(marked or 0), int(absent or 0))
    marks = {}
    for student_id, name, average in mark_rows:
        student_names.setdefault(student_id, name)
        marks[student_id] = average

    results = []
    # A student can qualify on marks alone, so evaluate the union of both
    # populations instead of only students with recent attendance rows.
    for student_id in set(attendance_by_student) | set(marks):
        marked_count, absent_count = attendance_by_student.get(student_id, (0, 0))
        present = max(marked_count - absent_count, 0)
        percent = _attendance_percent(present, marked_count)
        average = marks.get(student_id)
        reasons = []
        if percent is not None and percent < _TEACHER_ATTENTION_ATTENDANCE_THRESHOLD:
            reasons.append(f"Attendance {percent:g}%")
        if average is not None and float(average) < _TEACHER_ATTENTION_MARK_THRESHOLD:
            reasons.append(f"Average {round(float(average), 1):g}%")
        if reasons:
            results.append({
                "student_id": student_id,
                "student_name": student_names[student_id],
                "reason": " · ".join(reasons),
                "_sort": percent if percent is not None else 100,
            })
    results.sort(key=lambda row: (row["_sort"], row["student_name"]))
    for row in results:
        row.pop("_sort", None)
    return results[:5]


def _next_period(
    db: Session,
    school_id: int,
    staff_id: int,
    class_id: int,
    subject_id: int,
    class_name: str,
    subject_name: str | None,
    today: date,
) -> dict | None:
    entries = (
        db.query(TimetableEntry)
        .filter(
            TimetableEntry.school_id == school_id,
            TimetableEntry.class_id == class_id,
            TimetableEntry.subject_id == subject_id,
            TimetableEntry.staff_id == staff_id,
        )
        .all()
    )
    if not entries:
        return None
    period_ids = {entry.period_id for entry in entries}
    periods = {
        row.period_id: row
        for row in db.query(Period).filter(Period.period_id.in_(period_ids)).all()
    }
    now = datetime.now().time()
    best = None
    for offset in range(7):
        day = today + timedelta(days=offset)
        day_of_week = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[day.weekday()]
        is_holiday = _holiday_for_date(db, school_id, day) is not None
        for entry in entries:
            if entry.day_of_week != day_of_week:
                continue
            if is_holiday and not entry.is_holiday_override:
                continue
            period = periods.get(entry.period_id)
            start = entry.period_start_time
            end = entry.period_end_time
            if period is not None:
                period_start, period_end = _parse_period_bounds(period.period_time)
                start = start or period_start
                end = end or period_end
            if offset == 0 and start is not None and start <= now:
                continue
            candidate = (day, start or time.max, entry, period, start, end)
            if best is None or candidate[:2] < best[:2]:
                best = candidate
    if best is None:
        return None
    day, _, entry, period, start, end = best
    return {
        "date": day,
        "entry_id": entry.entry_id,
        "period_id": entry.period_id,
        "period_no": period.period_no if period is not None else None,
        "start_time": start,
        "end_time": end,
        "subject_id": subject_id,
        "subject_name": subject_name,
        "class_id": class_id,
        "class_name": class_name,
        "is_current": False,
        "is_upcoming": day == today,
    }


def _leave_visibility(
    db: Session,
    class_teacher_ids: set[int],
    class_names: dict[int, str],
    today: date,
) -> list[dict]:
    if not class_teacher_ids:
        return []
    rows = (
        db.query(LeaveRequest, Student)
        .join(Student, Student.student_id == LeaveRequest.student_id)
        .filter(
            Student.class_id.in_(class_teacher_ids),
            LeaveRequest.status.in_(("Pending", "Approved")),
            LeaveRequest.to_date >= today,
            LeaveRequest.from_date <= today + timedelta(days=_TEACHER_LEAVE_HORIZON_DAYS),
        )
        .order_by(LeaveRequest.from_date, Student.name)
        .all()
    )
    grouped = {class_id: [] for class_id in class_teacher_ids}
    for leave, student in rows:
        grouped.setdefault(student.class_id, []).append({
            "student_id": student.student_id,
            "student_name": student.name,
            "from_date": leave.from_date,
            "to_date": leave.to_date,
            "status": leave.status,
            "leave_type": leave.leave_type,
        })
    return [
        {
            "class_id": class_id,
            "class_name": class_names.get(class_id, f"Class #{class_id}"),
            "items": grouped.get(class_id, [])[:10],
        }
        for class_id in sorted(class_teacher_ids)
        if grouped.get(class_id)
    ]


def _upcoming_activities(
    db: Session,
    school_id: int,
    assignments: list[dict],
    class_names: dict[int, str],
    subject_names: dict[int, str],
    class_ids: set[int],
    subject_ids: set[int],
    today: date,
    examinations_enabled: bool,
) -> list[dict]:
    activities = []
    assignment_pairs = {(row["class_id"], row["subject_id"]) for row in assignments}
    # Examination data only exists for opted-in schools. Holidays and academic
    # events are independent of that flag and still appear for every school.
    if assignment_pairs and examinations_enabled:
        exam_rows = (
            db.query(ExaminationSession, Examination, SchoolClass, Subject)
            .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
            .join(SchoolClass, SchoolClass.class_id == ExaminationSession.class_id)
            .join(Subject, Subject.subject_id == ExaminationSession.subject_id)
            .filter(
                Examination.school_id == school_id,
                ExaminationSession.date >= today,
                ExaminationSession.status != "cancelled",
                Examination.status != "cancelled",
            )
            .order_by(ExaminationSession.date, ExaminationSession.start_time)
            .all()
        )
        for session, exam, school_class, subject in exam_rows:
            if (session.class_id, session.subject_id) not in assignment_pairs:
                continue
            activities.append({
                "activity_id": f"exam-{session.session_id}",
                "activity_type": "exam",
                "title": exam.name,
                "date": session.date,
                "end_date": None,
                "class_id": session.class_id,
                "class_name": school_class.name,
                "subject_name": subject.name,
                "venue": session.venue,
                "status": session.status,
            })
    holidays = (
        db.query(Holiday)
        .filter(Holiday.school_id == school_id, Holiday.holiday_date >= today)
        .order_by(Holiday.holiday_date)
        .limit(10)
        .all()
    )
    for holiday in holidays:
        activities.append({
            "activity_id": f"holiday-{holiday.holiday_id}",
            "activity_type": "holiday",
            "title": holiday.occasion,
            "date": holiday.holiday_date,
            "end_date": holiday.holiday_date,
            "class_id": None,
            "class_name": None,
            "subject_name": None,
            "venue": None,
            "status": None,
        })
    events_query = db.query(AcademicEvent).filter(
        AcademicEvent.school_id == school_id,
        AcademicEvent.is_active.is_(True),
        AcademicEvent.end_date >= today,
    )
    if not examinations_enabled:
        events_query = events_query.filter(
            AcademicEvent.event_type.notin_(("exam_period", "result_date"))
        )
    events_query = events_query.order_by(AcademicEvent.start_date, AcademicEvent.title)
    matched_events = 0
    # Read ordered batches instead of limiting the SQL result first: events for
    # other classes must not consume this teacher's ten-event allowance.
    for event in events_query.yield_per(50):
        applicable_classes = set(event.applicable_class_ids or [])
        applicable_subjects = set(event.subject_ids or [])
        if applicable_classes and not (applicable_classes & class_ids):
            continue
        if applicable_subjects and not (applicable_subjects & subject_ids):
            continue
        activities.append({
            "activity_id": f"event-{event.event_id}",
            "activity_type": event.event_type,
            "title": event.title,
            "date": event.start_date,
            "end_date": event.end_date,
            "class_id": None,
            "class_name": None,
            "subject_name": None,
            "venue": None,
            "status": None,
        })
        matched_events += 1
        if matched_events >= 10:
            break
    activities.sort(key=lambda row: (row["date"], row["activity_type"], row["title"]))
    return activities[:12]


def _recent_broadcasts(db: Session, school_id: int, staff_id: int) -> list[dict]:
    """Broadcasts visible to this teacher, using the communication service's
    own teacher visibility rule (school, taught classes and their routes)."""
    rows = (
        db.query(Broadcast)
        .filter(
            Broadcast.school_id == school_id,
            Broadcast.is_active.is_(True),
            _published_filter(),
            _teacher_visible_filter(db, staff_id),
        )
        .order_by(Broadcast.created_at.desc(), Broadcast.broadcast_id.desc())
        .limit(4)
        .all()
    )
    return [
        {
            "broadcast_id": row.broadcast_id,
            "title": row.title or (row.message.splitlines() or ["Broadcast"])[0][:200],
            "message": row.message,
            "category": row.category,
            "priority": row.priority,
            "sender_name": row.sender_name or row.role_name,
            "scope": row.scope,
            "published_at": row.published_at,
            "created_at": row.created_at,
        }
        for row in rows
    ]


def teacher_dashboard(
    db: Session,
    school_id: int,
    staff_id: int,
    today: date | None = None,
) -> dict | None:
    """One teacher-scoped dashboard snapshot, or None when the staff row is
    not an active teacher in this school.

    This is a read-only composition: no reporting table, no cached aggregate,
    no client-supplied teacher/class/school ids. A teacher with no assignments
    gets a valid empty snapshot rather than a 404, so the UI can show an
    honest "no responsibilities yet" state.
    """
    today = today or date.today()
    school = db.query(School).filter(School.school_id == school_id).first()
    staff = (
        db.query(Staff)
        .filter(
            Staff.staff_id == staff_id,
            Staff.school_id == school_id,
            Staff.person_type == "teacher",
            Staff.is_active.is_(True),
        )
        .first()
    )
    if school is None or staff is None:
        return None
    examinations_enabled = bool(school.examinations_enabled)

    snapshot = teacher_scope.responsibilities(db, staff_id, school_id)
    class_teacher_ids = {
        row["class_id"] for row in snapshot["class_teacher_classes"] if row.get("class_id") is not None
    }
    assignments = [
        row for row in snapshot["subject_assignments"] if row.get("class_id") is not None and row.get("subject_id") is not None
    ]
    class_ids = class_teacher_ids | {row["class_id"] for row in assignments}
    subject_ids = {row["subject_id"] for row in assignments}
    class_names = _class_map(db, school_id, class_ids)
    subject_names = _subject_map(db, school_id, subject_ids)
    student_counts = _student_counts(db, class_ids)
    attendance = _attendance_today(db, class_ids, today)
    leave_today = _approved_leave_today(db, class_ids, today)

    class_subjects: dict[int, set[int]] = {class_id: set() for class_id in class_ids}
    for row in assignments:
        class_subjects.setdefault(row["class_id"], set()).add(row["subject_id"])

    classes = []
    for class_id in sorted(class_ids, key=lambda value: class_names.get(value, "")):
        attendance_row = attendance.get(class_id, {})
        total = student_counts.get(class_id, 0)
        classes.append({
            "class_id": class_id,
            "class_name": class_names.get(class_id, f"Class #{class_id}"),
            "is_class_teacher": class_id in class_teacher_ids,
            "student_count": total,
            "subjects": [
                {"subject_id": subject_id, "subject_name": subject_names.get(subject_id)}
                for subject_id in sorted(class_subjects.get(class_id, set()), key=lambda value: subject_names.get(value, ""))
            ],
            "attendance": {
                "present": attendance_row.get("present", 0),
                "absent": attendance_row.get("absent", 0),
                "leave": leave_today.get(class_id, 0),
                "total": total,
                "marked": attendance_row.get("marked", 0),
                "percent": attendance_row.get("percent"),
            },
        })

    timetable = _timetable_today(db, school_id, staff_id, class_ids, class_names, today)
    pending_attendance = _pending_attendance(
        db, school_id, staff_id, assignments, class_names, subject_names, student_counts, today
    )
    pending_marks = _pending_marks(
        db, school_id, assignments, class_names, subject_names, student_counts,
        today, examinations_enabled,
    )

    class_insights = []
    for class_id in sorted(class_teacher_ids, key=lambda value: class_names.get(value, "")):
        total = student_counts.get(class_id, 0)
        attendance_row = attendance.get(class_id, {})
        class_insights.append({
            "class_id": class_id,
            "class_name": class_names.get(class_id, f"Class #{class_id}"),
            "total_students": total,
            "present": attendance_row.get("present", 0),
            "absent": attendance_row.get("absent", 0),
            "leave": leave_today.get(class_id, 0),
            "attendance_percent": attendance_row.get("percent"),
            "trend": _attendance_trend(db, class_id, today),
            "repeated_absences": _repeated_absences(db, class_id, today),
            "subject_performance": _subject_performance(
                db, class_id, total, examinations_enabled=examinations_enabled
            ),
            "attention_students": _attention_students(
                db, class_id, today, examinations_enabled=examinations_enabled
            ),
            "missing_marks": sum(
                1 for item in pending_marks["items"] if item["class_id"] == class_id
            ),
        })

    subject_insights = []
    for row in sorted(assignments, key=lambda item: (class_names.get(item["class_id"], ""), subject_names.get(item["subject_id"], ""))):
        class_id = row["class_id"]
        subject_id = row["subject_id"]
        performance_rows = _subject_performance(
            db, class_id, student_counts.get(class_id, 0), subject_id,
            examinations_enabled=examinations_enabled,
        )
        subject_insights.append({
            "class_id": class_id,
            "class_name": class_names.get(class_id, f"Class #{class_id}"),
            "subject_id": subject_id,
            "subject_name": subject_names.get(subject_id),
            "next_period": _next_period(
                db, school_id, staff_id, class_id, subject_id,
                class_names.get(class_id, f"Class #{class_id}"),
                subject_names.get(subject_id), today,
            ),
            "pending_marks": sum(
                1 for item in pending_marks["items"]
                if item["class_id"] == class_id and item["subject_id"] == subject_id
            ),
            "incomplete_sessions": sum(
                1 for item in pending_marks["items"]
                if item["class_id"] == class_id and item["subject_id"] == subject_id
            ),
            "performance": performance_rows[0] if performance_rows else None,
        })

    return {
        "staff_id": staff_id,
        "name": staff.name,
        "role_title": staff.role_title,
        "marking_system": school.marking_system,
        "today": today,
        "classes": classes,
        "timetable": timetable,
        "pending_attendance": pending_attendance,
        "pending_marks": pending_marks,
        "class_insights": class_insights,
        "subject_insights": subject_insights,
        "leave_visibility": _leave_visibility(db, class_teacher_ids, class_names, today),
        "upcoming_activities": _upcoming_activities(
            db, school_id, assignments, class_names, subject_names,
            class_ids, subject_ids, today, examinations_enabled,
        ),
        "recent_broadcasts": _recent_broadcasts(db, school_id, staff_id),
    }


# ---- My Reports teacher-scoped reports ----------------------------------

# These are new composition helpers that build the per-report aggregates the
# teacher dashboard consumes. They reuse the same source tables as the existing
# staff_self_summary / leave / timetable endpoints and never accept a staff id
# from the caller -- only current_user.linked_person_id.

MONTH_LABELS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


def _month_label(month: str) -> str:
    """"2025-01" -> "Jan 2025". A malformed value is returned untouched."""
    try:
        return f"{MONTH_LABELS[int(month[5:7]) - 1]} {month[:4]}"
    except (ValueError, IndexError):
        return month


def _period_month(month: str | None) -> date | None:
    """The first day of a "YYYY-MM" bucket, or None when it is absent/invalid."""
    if not month:
        return None
    try:
        year, month_num = int(month[:4]), int(month[5:7])
    except (ValueError, TypeError):
        return None
    # Reject a non-month (13, 00) and years Python's date cannot represent.
    # Any representable calendar month is accepted: the attendance helpers are
    # also used by the staff self-report, whose route already allows 4-digit
    # years outside the payroll window.
    if not (1 <= month_num <= 12) or not (1 <= year <= 9999):
        return None
    try:
        return date(year, month_num, 1)
    except (ValueError, TypeError):
        return None


def _month_bounds(month: str | None) -> tuple[date, date] | None:
    """First and last day of a valid "YYYY-MM", or None when absent/invalid.

    The last day is computed directly instead of building the first day of the
    following month, which would overflow for December 9999.
    """
    first = _period_month(month)
    if first is None:
        return None
    last = date(
        first.year, first.month,
        calendar.monthrange(first.year, first.month)[1],
    )
    return first, last


def _validate_month(month: str | None) -> None:
    """Raise ValueError if month is present but invalid (out of bounds)."""
    if month is not None:
        if _period_month(month) is None:
            raise ValueError(f"Invalid month: {month}. Must be YYYY-MM with month 01-12 and year 0001-9999.")


def _time_minutes(value) -> int | None:
    """Minutes since midnight for a datetime.time or "HH:MM[:SS]" string."""
    if value is None:
        return None
    if isinstance(value, time):
        return value.hour * 60 + value.minute
    try:
        h, m = str(value).split(":")[:2]
        return int(h) * 60 + int(m)
    except (ValueError, TypeError):
        return None


def _working_hours(check_in, check_out) -> float | None:
    """Elapsed hours between two clock times, or None when either is missing.

    This is a subtraction of two recorded times -- it is not a payroll or
    attendance rule, and a missing punch is never guessed at.
    """
    start = _time_minutes(check_in)
    end = _time_minutes(check_out)
    if start is None or end is None or end < start:
        return None
    return round((end - start) / 60.0, 2)


def _my_report_identity(db: Session, school_id: int, staff_id: int) -> dict | None:
    """Safe display identity for the signed-in staff member."""
    staff = _staff_or_none(db, school_id, staff_id)
    if staff is None:
        return None
    prefix = {
        "teacher": "TCH", "staff": "STF", "pilot": "PLT", "admin": "ADM",
    }.get(staff.person_type, "EMP")
    return {
        "staff_id": staff.staff_id,
        "name": staff.name,
        "role_title": staff.role_title,
        "designation": staff.role_title or staff.role,
        # No department column exists; the role title is the closest stored
        # organisational label, and the UI shows it as such rather than
        # inventing a department.
        "department": staff.role_title or staff.role,
        # No employee-code column exists. This is a stable display code built
        # from the primary key, not a claim that such a code is stored.
        "employee_id": f"{prefix}-{staff.staff_id:04d}",
        "email": staff.email,
        "phone": staff.phone,
    }


def _my_attendance_rows(
    db: Session,
    school_id: int,
    staff_id: int,
    month: str | None = None,
    year: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[dict]:
    """Attendance rows oldest-first, with working hours where both punches exist."""
    # Validate month bounds before applying filter. Reject invalid months
    # instead of silently dropping the filter.
    _validate_month(month)

    q = db.query(
        StaffAttendance.date,
        StaffAttendance.status,
        StaffAttendance.check_in,
        StaffAttendance.check_out,
        StaffAttendance.remarks,
    ).filter(
        StaffAttendance.staff_id == staff_id,
        StaffAttendance.school_id == school_id,
    )
    month_start = _period_month(month)
    if month_start is not None:
        bounds = _month_bounds(month)
        q = q.filter(
            StaffAttendance.date >= bounds[0],
            StaffAttendance.date <= bounds[1],
        )
    elif year:
        q = q.filter(
            StaffAttendance.date >= date(year, 1, 1),
            StaffAttendance.date < date(year + 1, 1, 1),
        )
    if date_from is not None:
        q = q.filter(StaffAttendance.date >= date_from)
    if date_to is not None:
        q = q.filter(StaffAttendance.date <= date_to)

    return [
        {
            "date": day,
            "status": status,
            "check_in": check_in,
            "check_out": check_out,
            "working_hours": _working_hours(check_in, check_out),
            "remarks": remarks,
        }
        for day, status, check_in, check_out, remarks in (
            q.order_by(StaffAttendance.date.asc()).all()
        )
    ]


def _attendance_summary_from_rows(rows: list[dict]) -> dict:
    present = sum(1 for r in rows if r["status"] == "Present")
    absent = sum(1 for r in rows if r["status"] == "Absent")
    on_leave = sum(1 for r in rows if r["status"] == "On leave")
    half_day = sum(1 for r in rows if r["status"] == "Half day")
    marked = len(rows)
    pct = round(present * 100.0 / marked, 1) if marked else None

    # Monthly buckets make the dashboard trend a real history rather than a
    # single point. Holidays/weekly offs never entered the register, so they
    # are not counted as absences here.
    buckets: dict[str, dict] = {}
    for row in rows:
        key = row["date"].isoformat()[:7]
        bucket = buckets.setdefault(
            key, {"month": key, "present": 0, "absent": 0, "leave": 0, "marked": 0}
        )
        bucket["marked"] += 1
        if row["status"] == "Present":
            bucket["present"] += 1
        elif row["status"] == "Absent":
            bucket["absent"] += 1
        elif row["status"] == "On leave":
            bucket["leave"] += 1
    trend = []
    for key in sorted(buckets):
        bucket = buckets[key]
        bucket["label"] = _month_label(key)
        bucket["percentage"] = (
            round(bucket["present"] * 100.0 / bucket["marked"], 1)
            if bucket["marked"] else None
        )
        trend.append(bucket)

    return {
        "total_working_days": marked,
        "present_days": present,
        "absent_days": absent,
        "approved_leave_days": on_leave,
        "half_days": half_day,
        "attendance_percentage": pct,
        "trend_data": trend,
        "days": rows,
    }


def my_report_attendance_summary(
    db: Session,
    school_id: int,
    linked_person_id: int,
    month: str | None = None,
    year: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict:
    """Attendance summary cards + daily rows for one teacher.

    Filters are applied server-side; identity still comes only from
    `linked_person_id`, so a caller cannot use these parameters to read a
    colleague's register.
    """
    rows = _my_attendance_rows(
        db, school_id, linked_person_id, month=month, year=year,
        date_from=date_from, date_to=date_to,
    )
    return _attendance_summary_from_rows(rows)


def _salary_breakdown(record: dict) -> dict:
    """Normalise one payroll row into the figures the report can defend.

    `amount` is always the net figure the ledger stores. Gross and deductions
    are returned only when the row actually carries them; otherwise they stay
    None so the UI shows "not recorded" instead of a fabricated split.

    Unrecorded breakdown components remain None. They are not derived from
    partial data (e.g., missing allowances are not treated as zero).
    """
    net = float(record["amount"])
    basic = record.get("basic_salary")
    allowances = record.get("allowances")
    deductions = record.get("deductions")
    gross = record.get("gross_salary")

    # Do not derive missing components. If the ledger didn't record it,
    # the report shows None so the UI can display "not recorded".
    # Only pass through values that were actually stored.
    return {
        "salary_id": record.get("salary_id"),
        "month": record["month"],
        "amount": net,
        "net_salary": net,
        "basic_salary": float(basic) if basic is not None else None,
        "allowances": float(allowances) if allowances is not None else None,
        "deductions": float(deductions) if deductions is not None else None,
        "gross_salary": float(gross) if gross is not None else None,
        "paid_on": record.get("paid_on"),
        "status": "Paid" if record.get("paid_on") else "Pending",
        "note": record.get("note"),
        "generated_on": None,
    }


def my_report_salary_history(
    db: Session,
    school_id: int,
    linked_person_id: int,
    year: int | None = None,
    month: str | None = None,
) -> dict:
    """Salary history records for one teacher, with optional period filters."""
    # Reject invalid calendar months instead of silently matching nothing.
    _validate_month(month)
    if month:
        window = [month]
    elif year:
        window = [f"{year}-{m:02d}" for m in range(1, 13)]
    else:
        window = None

    salary = _salary(
        db, school_id, linked_person_id, months=12, today=date.today(),
        window=window,
    )
    records = [_salary_breakdown(r) for r in salary["records"]]
    total_paid = sum(r["amount"] for r in records)
    latest = records[-1] if records else None

    identity = _my_report_identity(db, school_id, linked_person_id) or {}

    return {
        **identity,
        "latest_salary": latest,
        "salary_history": list(reversed(records)),
        "total_paid": round(total_paid, 2),
        "outstanding_months": salary["outstanding_months"],
        "gross_salary": latest["gross_salary"] if latest else None,
        "total_deductions": latest["deductions"] if latest else None,
        "net_salary": latest["net_salary"] if latest else None,
        "payment_status": latest["status"] if latest else None,
        "last_payment_date": latest["paid_on"] if latest else None,
        "generated_on": date.today(),
    }


def my_report_leave_summary(
    db: Session,
    school_id: int,
    linked_person_id: int,
    year: int | None = None,
    leave_type: str | None = None,
    status: str | None = None,
) -> dict:
    """Leave summary cards + history rows for one teacher.

    The leave table links a teacher by the stored requester name and type,
    matching the existing leave service. Filters are applied server-side; the
    identity is still the authenticated staff member, never a caller-supplied
    name or id.

    NOTE: The LeaveRequest table currently lacks a staff_id column, so the
    query filters by requester_name. If two teachers in the same school share
    a name, their leave requests will be conflated. A schema migration adding
    staff_id to LeaveRequest is required to fully resolve this.
    """
    staff = _staff_or_none(db, school_id, linked_person_id)
    name = staff.name if staff else None
    identity = _my_report_identity(db, school_id, linked_person_id) or {}

    q = db.query(
        LeaveRequest.leave_id,
        LeaveRequest.leave_type,
        LeaveRequest.from_date,
        LeaveRequest.to_date,
        LeaveRequest.created_at,
        LeaveRequest.status,
        LeaveRequest.reason,
        LeaveRequest.review_remark,
    ).filter(
        LeaveRequest.school_id == school_id,
        LeaveRequest.requester_name == name,
        LeaveRequest.requester_type == "Teacher",
        LeaveRequest.is_active.is_(True),
    )
    if year:
        q = q.filter(
            LeaveRequest.from_date >= date(year, 1, 1),
            LeaveRequest.from_date < date(year + 1, 1, 1),
        )
    if leave_type:
        q = q.filter(LeaveRequest.leave_type == leave_type)
    if status:
        q = q.filter(LeaveRequest.status == status)

    rows = q.order_by(LeaveRequest.from_date.desc()).all()

    history = []
    for r in rows:
        days = ((r.to_date - r.from_date).days + 1) if r.from_date and r.to_date else 0
        history.append({
            "leave_id": r.leave_id,
            "leave_type": r.leave_type,
            "from_date": r.from_date,
            "to_date": r.to_date,
            "days": days,
            "applied_on": r.created_at.date() if r.created_at else None,
            "status": r.status,
            "reason": r.reason,
            "review_remark": r.review_remark,
        })

    used = sum(h["days"] for h in history if h["status"] == "Approved")
    pending = sum(1 for h in history if h["status"] == "Pending")
    approved = sum(1 for h in history if h["status"] == "Approved")
    rejected = sum(1 for h in history if h["status"] == "Rejected")

    # Leave entitlement is school policy and is not stored in any table, so it
    # stays null rather than a number we would have to invent.
    return {
        **identity,
        "used_leave_days": used,
        "pending_requests": pending,
        "approved_requests": approved,
        "rejected_requests": rejected,
        "total_allocation": None,
        "remaining_leave": None,
        "history": history,
        "generated_on": date.today(),
    }


def my_report_teaching_summary(
    db: Session,
    school_id: int,
    linked_person_id: int,
    academic_year: str | None = None,
    term: str | None = None,
) -> dict:
    """Teaching activity summary cards + rows for one teacher.

    `academic_year`/`term` are accepted for API symmetry with the UI selectors.
    Timetable entries are a recurring weekly template with no year/term column,
    so the current template is reported and the values do not narrow it; the
    report never pretends to have historical timetables it does not store.
    """
    entries = (
        db.query(TimetableEntry, SchoolClass, Subject, Period)
        .join(SchoolClass, SchoolClass.class_id == TimetableEntry.class_id)
        .outerjoin(Subject, Subject.subject_id == TimetableEntry.subject_id)
        .outerjoin(Period, Period.period_id == TimetableEntry.period_id)
        .filter(
            TimetableEntry.school_id == school_id,
            TimetableEntry.staff_id == linked_person_id,
        )
        .all()
    )

    rows = []
    for entry, cls, subj, period in entries:
        start_time, end_time = _parse_period_bounds(period.period_time) if period else (None, None)
        # Stored per-entry times win over the period template.
        start_time = entry.period_start_time or start_time
        end_time = entry.period_end_time or end_time
        hours = None
        if start_time is not None and end_time is not None:
            delta = (
                datetime.combine(date.today(), end_time)
                - datetime.combine(date.today(), start_time)
            ).total_seconds() / 3600.0
            hours = round(delta, 2) if delta > 0 else None
        rows.append({
            "class_id": entry.class_id,
            "class_name": cls.name if cls else f"Class #{entry.class_id}",
            "subject_id": entry.subject_id,
            "subject_name": subj.name if subj else None,
            "period_no": period.period_no if period else None,
            "start_time": start_time,
            "end_time": end_time,
            "day_of_week": entry.day_of_week,
            "hours": hours,
        })

    # Grouped assignment view: one row per class + subject.
    grouped: dict[tuple, dict] = {}
    for row in rows:
        key = (row["class_id"], row["subject_id"])
        item = grouped.setdefault(key, {
            "class_id": row["class_id"],
            "class_name": row["class_name"],
            "subject_id": row["subject_id"],
            "subject_name": row["subject_name"],
            "weekly_periods": 0,
            "scheduled_hours": 0.0,
        })
        item["weekly_periods"] += 1
        item["scheduled_hours"] += row["hours"] or 0.0

    assignments = sorted(
        grouped.values(),
        key=lambda item: (item["class_name"], item["subject_name"] or ""),
    )
    for item in assignments:
        item["scheduled_hours"] = round(item["scheduled_hours"], 2)

    # Weekday and subject distribution power the two charts.
    weekday_order = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    weekday_counts = {day: 0 for day in weekday_order}
    subject_counts: dict[str, int] = {}
    for row in rows:
        if row["day_of_week"] in weekday_counts:
            weekday_counts[row["day_of_week"]] += 1
        subject = row["subject_name"] or "Unassigned"
        subject_counts[subject] = subject_counts.get(subject, 0) + 1

    total_periods = len(rows)
    total_hours = round(sum(row["hours"] or 0.0 for row in rows), 2)

    by_weekday = [
        {"day": day, "periods": count}
        for day, count in weekday_counts.items()
        if count or day in ("Mon", "Tue", "Wed", "Thu", "Fri")
    ]
    by_subject = [
        {
            "subject": subject,
            "periods": count,
            "percentage": round(count * 100.0 / total_periods, 1) if total_periods else 0,
        }
        for subject, count in sorted(subject_counts.items(), key=lambda kv: -kv[1])
    ]

    identity = _my_report_identity(db, school_id, linked_person_id) or {}
    return {
        **identity,
        "assigned_classes": len({row["class_id"] for row in rows}),
        "assigned_subjects": len({row["subject_id"] for row in rows if row["subject_id"]}),
        "weekly_periods": total_periods,
        "total_scheduled_periods": total_periods,
        "weekly_hours": total_hours,
        "estimated_hours_week": total_hours,
        "by_weekday": by_weekday,
        "by_subject": by_subject,
        "assignments": assignments,
        "rows": rows,
        "generated_on": date.today(),
    }


def _recent_report_rows(attendance: dict, salary: dict, leave: dict,
                        teaching: dict) -> list[dict]:
    """Report index derived from the latest source record of each report.

    The product does not store a generated-report table, so `generated_date`
    is the date of the newest underlying record the report reads -- not a
    made-up "viewed" timestamp. A report with no records is omitted.
    """
    rows = []
    days = attendance.get("days") or []
    if days:
        rows.append({
            "report": "Attendance Report",
            "period": _month_label(days[-1]["date"].isoformat()[:7]),
            "generated_date": days[-1]["date"],
            "action": "attendance",
        })
    records = salary.get("salary_history") or []
    if records:
        latest = salary.get("latest_salary") or records[0]
        rows.append({
            "report": "Salary Payslip",
            "period": _month_label(latest["month"]),
            "generated_date": (
                date.fromisoformat(latest["paid_on"]) if latest.get("paid_on")
                else date.today()
            ),
            "action": "salary",
        })
    history = (leave or {}).get("history") or []
    if history:
        years = sorted({h["from_date"].year for h in history if h.get("from_date")})
        period = f"{years[0]} – {years[-1]}" if len(years) > 1 else str(years[0])
        applied = [h["applied_on"] for h in history if h.get("applied_on")]
        rows.append({
            "report": "Leave History Report",
            "period": period,
            "generated_date": max(applied) if applied else date.today(),
            "action": "leave",
        })
    if teaching.get("rows"):
        rows.append({
            "report": "Teaching Activity Report",
            "period": "Current timetable",
            "generated_date": date.today(),
            "action": "teaching",
        })
    return rows


def my_report_dashboard(
    db: Session,
    school_id: int,
    linked_person_id: int,
) -> dict | None:
    """Aggregated My Reports dashboard for one teacher."""
    identity = _my_report_identity(db, school_id, linked_person_id)
    if identity is None:
        raise ForbiddenError("This teacher account isn't linked to a teacher record")

    attendance = my_report_attendance_summary(db, school_id, linked_person_id)
    salary = my_report_salary_history(db, school_id, linked_person_id)
    teaching = my_report_teaching_summary(db, school_id, linked_person_id)

    # leave_summary is DISABLED: LeaveRequest lacks staff_id, so ownership
    # cannot be enforced when teachers share a name. Re-enable after a
    # schema migration adds staff_id to LeaveRequest and backfills verified rows.
    leave = None

    return {
        **identity,
        "today": date.today(),
        "attendance_summary": attendance,
        "salary_summary": salary,
        "leave_summary": None,
        "teaching_summary": teaching,
        "recent_reports": _recent_report_rows(attendance, salary, {}, teaching),
    }
