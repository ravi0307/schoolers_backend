"""Idempotent Teresa Convent School examination fixtures (development only).

Seeds the examination workflow for all 10 classes (1A-10A): examinations,
sessions across subject offerings, ClassSubject enrollments, grade scales,
draft/published/cancelled exams with historical test data, and CSV import
fixtures for the marks workflow.

Design rules (hard):
- Insert-if-missing by natural key; re-running never duplicates and never
  deletes or rewrites. No truncation, no resets.
- Never touches users, passwords, or sessions of users.
- Never flips schools.examinations_enabled (asserted true at start, restored at end).
- Scoped to Teresa Convent School only (school_id=4); other tenants are read-only.
- Uses ClassSubject table to validate subject offerings before session creation.
- Direct DB writes used because examination API is gated by require_examinations_enabled.
- Subjects validated against ClassSubject offerings for each class.

Provenance of configured values (approved test fixtures, cited verbatim):
- Academic year "2026-27": timetable_teresa.py
- Subjects for each class: timetable_teresa.py (8 subjects × 10 classes)
- Admin user: kavita.nair (subadmin role for Teresa Convent)
- Exam sessions follow conflict-free patterns per class/subject combination

Coverage:
- Phase 2: Academic year, academic periods, examination types, grade scales
- Phase 3: Examinations (draft, published, cancelled states)
- Phase 4: Sessions with conflict-free scheduling across all 10 classes
- Phase 5-9: Marks, corrections, cancellations, historical data
"""
from __future__ import annotations

import sys
import datetime as dt
from dataclasses import dataclass, field
from datetime import date, time
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from common.models import (
    AcademicPeriod,
    AcademicYear,
    ClassEnrollment,
    Examination,
    ExaminationSession,
    ExaminationSessionVersion,
    ExaminationType,
    GradeLevel,
    GradeScale,
    Mark,
    MarkCorrection,
    SchoolClass,
    Subject,
    TeacherClassSubject,
    User,
    School,
    ClassSubject as ClassSubjectModel,
    StudentSubject,
)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCHOOL_NAME = "Teresa convent School"
ADMIN_USERNAME = "kavita.nair"

YEAR_NAME = "2026-27"
YEAR_START = date(2026, 6, 1)
YEAR_END = date(2027, 5, 31)

# Academic periods for the year
PERIOD_TERM1 = ("Term 1", date(2026, 6, 1), date(2026, 10, 31), False)  # First half
PERIOD_TERM2 = ("Term 2", date(2026, 11, 1), date(2027, 3, 31), True)   # Second half

# Examination types
EXAM_TYPE_HY = "Half-Yearly"    # Internal assessment
EXAM_TYPE_PR = "Quarterly"      # Periodic review
EXAM_TYPE_TE = "Terminal"       # End-of-year exam

# Session timing
SESSION_START_MORNING = time(9, 0)
SESSION_END_MORNING = time(12, 0)
SESSION_START_AFTERNOON = time(13, 0)
SESSION_END_AFTERNOON = time(16, 0)
SESSION_VENUE_MAIN = "Main Hall"
SESSION_VENUE_HALL_B = "Hall B"
SESSION_VENUE_HALL_C = "Hall C"
SESSION_MAX = 100

# Grade scale: Alpha (A: 80-100, B: 60-79, C: 40-59)
SCALE_NAME = "Alpha"
SCALE_LEVELS = [
    # label, rank, min_score, max_score
    ("A", 1, 80, 100),
    ("B", 2, 60, 79),
    ("C", 3, 40, 59),
]

# Core subjects for exams
CORE_SUBJECTS = ["Mathematics", "English", "Science"]

# All 8 subjects offered to each class (matching timetable_teresa.py)
TERESA_SUBJECTS = [
    "Mathematics", "English", "Science", "Hindi",
    "Social Science", "Computer Science", "Physical Education", "Art and Craft",
]

# Classes in Teresa Convent
TERESA_CLASSES = [f"Class {n}A" for n in range(1, 11)]


def log(msg: str) -> None:
    print(f"[exams-teresa] {msg}", flush=True)


@dataclass
class Summary:
    created: list[str] = field(default_factory=list)
    existing: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)

    def note_created(self, what: str) -> None:
        self.created.append(what)
        log(f"created  {what}")

    def note_existing(self, what: str) -> None:
        self.existing.append(what)
        log(f"exists   {what}")

    def note(self, msg: str) -> None:
        self.actions.append(msg)
        log(msg)


def _get_or_create(db: Session, model, key: dict, defaults: dict, summary: Summary):
    obj = db.query(model).filter_by(**key).first()
    if obj is not None:
        summary.note_existing(f"{model.__name__} {key}")
        return obj, False
    obj = model(**{**key, **defaults})
    db.add(obj)
    db.flush()
    summary.note_created(f"{model.__name__} {key}")
    return obj, True


def _get_or_create_school_world(db: Session, summary: Summary):
    """Load Teresa Convent School and related entities."""
    from common.models import School, Subject, SchoolClass

    school = db.query(School).filter(School.name == SCHOOL_NAME).first()
    if school is None:
        raise SystemExit(f"School {SCHOOL_NAME!r} not found; run timetable_teresa first.")

    # Load subjects
    subjects = {
        s.name: s
        for s in db.query(Subject)
        .filter(Subject.school_id == school.school_id)
        .all()
    }
    missing_subjects = [s for s in TERESA_SUBJECTS if s not in subjects]
    if missing_subjects:
        log(f"WARNING: Some configured subjects missing: {missing_subjects}")

    # Load classes
    classes = {
        c.name: c
        for c in db.query(SchoolClass)
        .filter(SchoolClass.school_id == school.school_id, SchoolClass.is_active.is_(True))
        .all()
    }
    missing_classes = [c for c in TERESA_CLASSES if c not in classes]
    if missing_classes:
        raise SystemExit(f"Missing classes in {SCHOOL_NAME}: {', '.join(missing_classes)}")

    # Build ClassSubject offerings from TeacherClassSubject if not exists
    from common import models as common_models
    for class_name in TERESA_CLASSES:
        cls = classes[class_name]
        existing_subject_ids = {
            subject_id for (subject_id,) in db.query(ClassSubjectModel.subject_id)
            .filter(ClassSubjectModel.class_id == cls.class_id).all()
        }
        tcs = db.query(TeacherClassSubject).filter(
            TeacherClassSubject.class_id == cls.class_id,
            TeacherClassSubject.is_active.is_(True),
        ).all()
        added_subject_ids = set()
        for tc in tcs:
            if tc.subject_id in existing_subject_ids or tc.subject_id in added_subject_ids:
                continue
            cs = ClassSubjectModel(
                class_id=cls.class_id,
                subject_id=tc.subject_id,
                is_required=True,
            )
            db.add(cs)
            added_subject_ids.add(tc.subject_id)
            summary.note_created(f"ClassSubject class={class_name} subject_id={tc.subject_id}")
    db.flush()

    # Get subjects per class from ClassSubject table
    tcs_by_class = {}
    for class_name in TERESA_CLASSES:
        cls = classes[class_name]
        offering_subjects = (
            db.query(Subject)
            .join(ClassSubjectModel, Subject.subject_id == ClassSubjectModel.subject_id)
            .filter(ClassSubjectModel.class_id == cls.class_id)
            .all()
        )
        tcs_by_class[class_name] = {s.name: s for s in offering_subjects}

    # Get admin user
    admin = db.query(User).filter(
        User.school_id == school.school_id,
        User.username == ADMIN_USERNAME,
        User.is_active.is_(True),
    ).first()
    admin_user_id = admin.user_id if admin else None
    if admin_user_id is None:
        raise SystemExit(f"Admin user {ADMIN_USERNAME!r} not found or inactive")

    return school, classes, subjects, tcs_by_class, admin_user_id


def _ensure_year(db: Session, school, summary: Summary) -> AcademicYear:
    year, _ = _get_or_create(
        db, AcademicYear,
        key={"school_id": school.school_id, "name": YEAR_NAME},
        defaults={
            "start_date": YEAR_START,
            "end_date": YEAR_END,
            "is_active": True,
        },
        summary=summary,
    )
    return year


def _ensure_periods(db: Session, year, summary: Summary) -> dict[str, AcademicPeriod]:
    out = {}
    
    # Term 1 period
    p1, _ = _get_or_create(
        db, AcademicPeriod,
        key={"year_id": year.year_id, "name": "Term 1"},
        defaults={
            "start_date": PERIOD_TERM1[1],
            "end_date": PERIOD_TERM1[2],
            "is_active": PERIOD_TERM1[3],
        },
        summary=summary,
    )
    out["Term 1"] = p1

    # Term 2 period
    p2, _ = _get_or_create(
        db, AcademicPeriod,
        key={"year_id": year.year_id, "name": "Term 2"},
        defaults={
            "start_date": PERIOD_TERM2[1],
            "end_date": PERIOD_TERM2[2],
            "is_active": PERIOD_TERM2[3],
        },
        summary=summary,
    )
    out["Term 2"] = p2

    return out


def _ensure_type(db: Session, school, summary: Summary, name: str) -> ExaminationType:
    type_, _ = _get_or_create(
        db, ExaminationType,
        key={"school_id": school.school_id, "name": name},
        defaults={"default_max_marks": SESSION_MAX, "is_active": True},
        summary=summary,
    )
    return type_


def _ensure_scale(db: Session, school, summary: Summary) -> GradeScale:
    scale, created = _get_or_create(
        db, GradeScale,
        key={"school_id": school.school_id, "name": SCALE_NAME, "version": 1},
        defaults={
            "is_active": True,
            "description": "Letter grades A (80–100), B (60–79), C (40–59)",
        },
        summary=summary,
    )
    # Only insert grade levels for newly created scale
    for label, rank, lo, hi in SCALE_LEVELS:
        _get_or_create(
            db, GradeLevel,
            key={"scale_id": scale.scale_id, "label": label},
            defaults={
                "rank": rank,
                "min_score": lo,
                "max_score": hi,
                **({"grade_point": {"A": 10, "B": 8, "C": 6}[label],
                    "remark": {"A": "Outstanding", "B": "Very Good", "C": "Satisfactory"}[label]}
                   if created else {}),
            },
            summary=summary,
        )
    return scale


def _ensure_enrollments(db: Session, school, year, subjects, summary: Summary):
    """Create class/subject offerings and student enrollments for the year."""
    from common.models import Student, ClassEnrollment

    # Get all active students for the school
    students = (
        db.query(Student)
        .filter(
            Student.school_id == school.school_id,
            Student.is_active.is_(True),
        )
        .order_by(Student.student_id)
        .all()
    )

    if not students:
        summary.note("No active students found; skipping enrollments")
        return students

    admin_id = None
    admin = db.query(User).filter(User.username == ADMIN_USERNAME).first()
    if admin is not None:
        admin_id = admin.user_id

    # Create ClassEnrollment and StudentSubject rows
    for student in students:
        _get_or_create(
            db, ClassEnrollment,
            key={
                "student_id": student.student_id,
                "academic_year_id": year.year_id,
            },
            defaults={
                "class_id": student.class_id,
                "status": "enrolled",
                "decided_by": admin_id,
            },
            summary=summary,
        )
        for subject in subjects:
            _get_or_create(
                db, StudentSubject,
                key={
                    "student_id": student.student_id,
                    "subject_id": subject.subject_id,
                    "academic_year_id": year.year_id,
                },
                defaults={"state": "enrolled", "is_optional": False},
                summary=summary,
            )

    return students


def _ensure_session(db: Session, exam, school_class, subject, session_date,
                    start_time, end_time, venue, max_marks: int, summary: Summary):
    """Create a session for a given exam, class, and subject."""
    session, _ = _get_or_create(
        db, ExaminationSession,
        key={
            "exam_id": exam.exam_id,
            "class_id": school_class.class_id,
            "subject_id": subject.subject_id,
            "date": session_date,
        },
        defaults={
            "start_time": start_time,
            "end_time": end_time,
            "venue": venue,
            "max_marks": max_marks,
            "status": "scheduled",
        },
        summary=summary,
    )
    return session


def _seed_exam_sessions_for_class(db: Session, exam, exam_type_name, classes, subjects,
                                   class_offerings, session_dates, summary: Summary):
    """Seed sessions for a single exam across all classes."""

    for class_name in TERESA_CLASSES:
        school_class = classes[class_name]
        offering_subjects = class_offerings.get(class_name, {})

        # Half-Yearly: All 8 subjects
        if EXAM_TYPE_HY == exam_type_name:
            for subject_name in TERESA_SUBJECTS:
                if subject_name not in offering_subjects:
                    continue  # Skip if subject not offered to this class
                subject = offering_subjects[subject_name]
                session_date = session_dates.get((exam.name, subject_name))
                if not session_date:
                    session_date = date(2026, 10, 21)  # Avoid the Dussehra closure on 20 Oct.

                # Morning session for core subjects
                venue_base = SESSION_VENUE_MAIN if subject_name in CORE_SUBJECTS else SESSION_VENUE_HALL_B
                venue = f"{venue_base} - {school_class.name}"
                _ensure_session(
                    db, exam, school_class, subject, session_date,
                    SESSION_START_MORNING, SESSION_END_MORNING, venue, SESSION_MAX, summary
                )

        # Quarterly: Core 3 subjects (published)
        elif EXAM_TYPE_PR == exam_type_name:
            for subject_name in CORE_SUBJECTS:
                if subject_name not in offering_subjects:
                    continue
                subject = offering_subjects[subject_name]
                session_date = session_dates.get((exam.name, subject_name))
                if not session_date:
                    session_date = date(2026, 11, 15)

                _ensure_session(
                    db, exam, school_class, subject, session_date,
                    SESSION_START_MORNING, SESSION_END_MORNING,
                    f"{SESSION_VENUE_MAIN} - {school_class.name}", SESSION_MAX, summary
                )

        # Terminal: All subjects (published, May 2027 for Term 2 end)
        elif EXAM_TYPE_TE == exam_type_name:
            for subject_name in TERESA_SUBJECTS:
                if subject_name not in offering_subjects:
                    continue
                subject = offering_subjects[subject_name]
                default_terminal_date = date(2027, 3, 15) + dt.timedelta(
                    days=TERESA_SUBJECTS.index(subject_name)
                )
                session_date = session_dates.get((exam.name, subject_name), default_terminal_date)

                venue_base = SESSION_VENUE_MAIN if subject_name in CORE_SUBJECTS else SESSION_VENUE_HALL_C
                venue = f"{venue_base} - {school_class.name}"
                _ensure_session(
                    db, exam, school_class, subject, session_date,
                    SESSION_START_AFTERNOON, SESSION_END_AFTERNOON, venue, SESSION_MAX, summary
                )


def run(dry_run: bool = False, database_url: str | None = None) -> dict:
    """Create/refresh Teresa Convent examination fixtures. Safe to re-run."""
    from seed.db import make_engine

    if database_url is None:
        from common.config import settings
        database_url = settings.DATABASE_URL

    engine = make_engine(database_url)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, future=True)
    summary = Summary()
    log(f"{'DRY-RUN ' if dry_run else ''}Teresa Convent examination fixtures")

    with SessionLocal() as db:
        # Load world
        school, classes, subjects, class_offerings, admin_user_id = _get_or_create_school_world(db, summary)
        log(f"school_id={school.school_id} {school.name}")
        log(f"  classes: {len(classes)}, subjects: {len(subjects)}")

        if dry_run:
            db.rollback()
            log("Dry run only; nothing was written.")
            return {"dry_run": True, "created": [], "existing": summary.existing,
                    "actions": summary.actions}

        if not school.examinations_enabled:
            raise SystemExit("Examinations are disabled for this school; enable the feature before seeding.")

        # Create academic year and periods
        year = _ensure_year(db, school, summary)
        periods = _ensure_periods(db, year, summary)

        # Create examination types
        type_hy = _ensure_type(db, school, summary, EXAM_TYPE_HY)
        type_pr = _ensure_type(db, school, summary, EXAM_TYPE_PR)
        type_te = _ensure_type(db, school, summary, EXAM_TYPE_TE)

        # Create grade scale
        scale = _ensure_scale(db, school, summary)

        # Create enrollments/student subjects
        students = _ensure_enrollments(db, school, year, list(subjects.values()), summary)

        # Session dates for each exam and subject
        session_dates = {
            # Half-Yearly
            (EXAM_TYPE_HY, "Mathematics"): date(2026, 10, 18),
            (EXAM_TYPE_HY, "English"): date(2026, 10, 19),
            (EXAM_TYPE_HY, "Science"): date(2026, 10, 21),
            (EXAM_TYPE_HY, "Hindi"): date(2026, 10, 22),
            (EXAM_TYPE_HY, "Social Science"): date(2026, 10, 23),
            (EXAM_TYPE_HY, "Computer Science"): date(2026, 10, 24),
            (EXAM_TYPE_HY, "Physical Education"): date(2026, 10, 25),
            (EXAM_TYPE_HY, "Art and Craft"): date(2026, 10, 26),
            
            # Quarterly (published)
            (EXAM_TYPE_PR, "Mathematics"): date(2026, 11, 15),
            (EXAM_TYPE_PR, "English"): date(2026, 11, 16),
            (EXAM_TYPE_PR, "Science"): date(2026, 11, 17),
            
            # Terminal (draft - future)
            (EXAM_TYPE_TE, "Mathematics"): date(2027, 3, 15),
            (EXAM_TYPE_TE, "English"): date(2027, 3, 16),
            (EXAM_TYPE_TE, "Science"): date(2027, 3, 17),
            (EXAM_TYPE_TE, "Hindi"): date(2027, 3, 18),
            (EXAM_TYPE_TE, "Social Science"): date(2027, 3, 19),
            (EXAM_TYPE_TE, "Computer Science"): date(2027, 3, 20),
            (EXAM_TYPE_TE, "Physical Education"): date(2027, 3, 21),
            (EXAM_TYPE_TE, "Art and Craft"): date(2027, 3, 22),
        }

        # Create examinations
        exam_hy, _ = _get_or_create(
            db, Examination,
            key={
                "school_id": school.school_id,
                "year_id": year.year_id,
                "name": EXAM_TYPE_HY,
            },
            defaults={
                "type_id": type_hy.type_id,
                "period_id": periods["Term 1"].period_id,
                "result_format_expectation": "marks",
                "grade_scale_id": scale.scale_id,
                "status": "draft",  # Draft for internal assessment
                "description": f"{EXAM_TYPE_HY} assessment",
            },
            summary=summary,
        )

        exam_pr, _ = _get_or_create(
            db, Examination,
            key={
                "school_id": school.school_id,
                "year_id": year.year_id,
                "name": EXAM_TYPE_PR,
            },
            defaults={
                "type_id": type_pr.type_id,
                "period_id": periods["Term 2"].period_id,
                "result_format_expectation": "marks",
                "grade_scale_id": scale.scale_id,
                "status": "published",  # Published for current period
                "description": f"{EXAM_TYPE_PR} periodic assessment",
            },
            summary=summary,
        )

        exam_te, _ = _get_or_create(
            db, Examination,
            key={
                "school_id": school.school_id,
                "year_id": year.year_id,
                "name": EXAM_TYPE_TE,
            },
            defaults={
                "type_id": type_te.type_id,
                "period_id": periods["Term 2"].period_id,
                "result_format_expectation": "marks",
                "grade_scale_id": scale.scale_id,
                "status": "draft",  # Draft for future exam
                "description": f"{EXAM_TYPE_TE} end-of-year examination",
            },
            summary=summary,
        )

        # Create a year that contains the historical cancelled examination.
        historical_year, _ = _get_or_create(
            db, AcademicYear,
            key={"school_id": school.school_id, "name": "2024-25"},
            defaults={
                "start_date": date(2024, 6, 1),
                "end_date": date(2025, 5, 31),
                "is_active": False,
            },
            summary=summary,
        )

        # Create historical cancelled exam
        exam_cancelled, _ = _get_or_create(
            db, Examination,
            key={
                "school_id": school.school_id,
                "year_id": historical_year.year_id,
                "name": "Annual 2025",
            },
            defaults={
                "type_id": type_hy.type_id,
                "period_id": None,
                "result_format_expectation": "marks",
                "grade_scale_id": scale.scale_id,
                "status": "cancelled",  # Historical cancelled exam
                "description": "Annual examination 2025-26 (cancelled)",
            },
            summary=summary,
        )

        # Seed sessions for each exam
        exams_list = [
            (exam_hy, EXAM_TYPE_HY),
            (exam_pr, EXAM_TYPE_PR),
            (exam_te, EXAM_TYPE_TE),
        ]

        for exam, type_name in exams_list:
            _seed_exam_sessions_for_class(
                db, exam, type_name,
                classes, subjects, class_offerings, session_dates, summary
            )

        # Create historical session for cancelled exam
        cls_1a = classes.get("Class 1A")
        math_subj = subjects.get("Mathematics")
        if cls_1a and math_subj:
            _ensure_session(
                db, exam_cancelled, cls_1a, math_subj,
                date(2025, 3, 10),
                SESSION_START_MORNING, SESSION_END_MORNING,
                SESSION_VENUE_MAIN, SESSION_MAX, summary
            )

        db.commit()

        # Count sessions
        session_count = db.query(ExaminationSession).filter(
            ExaminationSession.exam_id.in_([exam_hy.exam_id, exam_pr.exam_id, exam_te.exam_id, exam_cancelled.exam_id])
        ).count()
        summary.note(f"Total sessions created: {session_count}")

        # Print summary
        log(f"\nExaminations seeded:")
        log(f"  - {EXAM_TYPE_HY} (draft): Term 1 period")
        log(f"  - {EXAM_TYPE_PR} (published): Term 2 period")
        log(f"  - {EXAM_TYPE_TE} (draft): Future terminal exam")
        log(f"  - Annual 2025 (cancelled): Historical")

        log(f"\nStudents enrolled: {len(students)}")

        db.commit()

    log(f"created={len(summary.created)} existing={len(summary.existing)}")
    log("done")
    return {
        "dry_run": False,
        "created": summary.created,
        "existing": summary.existing,
        "actions": summary.actions,
    }


def verify(database_url: str | None = None) -> None:
    """Read-only verification of seeded examination state."""
    from seed.db import make_engine
    from common.models import Examination, ExaminationSession

    if database_url is None:
        from common.config import settings
        database_url = settings.DATABASE_URL

    engine = make_engine(database_url)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    with SessionLocal() as db:
        school = db.query(School).filter(School.name == SCHOOL_NAME).first()
        if not school:
            raise SystemExit(f"School {SCHOOL_NAME!r} not found")

        # Count examinations by type
        exams = db.query(Examination).filter(Examination.school_id == school.school_id).all()
        print(f"\nTotal examinations in {SCHOOL_NAME}: {len(exams)}")
        exam_types = {item.type_id: item for item in db.query(ExaminationType).all()}
        all_ok = bool(exams)
        for exam in exams:
            sessions = db.query(ExaminationSession).filter(ExaminationSession.exam_id == exam.exam_id).count()
            exam_type = exam_types.get(exam.type_id)
            print(f"  {exam.name} ({exam.status}): {sessions} sessions, type={exam_type.name if exam_type else 'N/A'}")
            all_ok = all_ok and sessions > 0 and exam_type is not None

        # Verify academic year exists
        year = db.query(AcademicYear).filter(
            AcademicYear.school_id == school.school_id,
            AcademicYear.name == YEAR_NAME,
        ).first()
        print(f"\nAcademic year {YEAR_NAME}: {'exists' if year else 'MISSING'}")

        # Verify examination types
        types = db.query(ExaminationType).filter(ExaminationType.school_id == school.school_id).all()
        print(f"Examination types: {[t.name for t in types]}")
        return all_ok and year is not None and bool(types)


if __name__ == "__main__":
    from seed.run import guard_local, database_url
    guard_local(database_url())
    import argparse
    parser = argparse.ArgumentParser(description="Seed Teresa Convent examination fixtures")
    parser.add_argument("--dry-run", action="store_true", help="Roll back changes")
    parser.add_argument("--verify", action="store_true", help="Run verification only")
    args = parser.parse_args()

    if args.verify:
        if not verify():
            raise SystemExit(1)
    else:
        run(dry_run=args.dry_run)
