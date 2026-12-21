"""Idempotent Attendance + Marks Entry fixtures for Teresa Convent School.

Target school: Teresa convent School (school_id=4), development/local only.
All writes are scoped to this school and use only existing models, columns,
repository validators and workflow functions. Existing exams 5-8, existing
students/classes/years/staff/timetable/grade-scale data are preserved.

CLI (registered in seed/run.py):
    python -m seed.run attendance-marks --school "Teresa convent School" --dry-run
    python -m seed.run attendance-marks --school "Teresa convent School"
    python -m seed.run attendance-marks --school "Teresa convent School" --verify
    python -m seed.run attendance-marks --cleanup <run_id>

Ownership is tracked in a JSON run manifest under seed/manifests/ so cleanup
only removes rows created by this fixture namespace.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
import uuid
from types import SimpleNamespace
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from pathlib import Path

from sqlalchemy import and_, create_engine, func, or_, text, tuple_
from sqlalchemy.orm import Session, sessionmaker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.models import (  # noqa: E402
    AcademicPeriod,
    AcademicYear,
    Attendance,
    AttendanceCorrectionRequest,
    AttendanceHistory,
    AttendanceSession,
    ClassEnrollment,
    ClassSubject,
    ClassTeacherAssignment,
    Examination,
    ExaminationSession,
    ExaminationType,
    GradeLevel,
    GradeScale,
    Holiday,
    Mark,
    MarkCorrection,
    MarkCorrectionRequest,
    ParentStudent,
    School,
    SchoolClass,
    Student,
    StudentSubject,
    Subject,
    TeacherClassSubject,
    TimetableEntry,
    User,
)
from services.academics_service import repository as academics_repo  # noqa: E402
from services.attendance_service import repository as attendance_repo  # noqa: E402
from services.marks_service import repository as marks_repo  # noqa: E402
from services.people_service import repository as people_repo  # noqa: E402

SCHOOL_NAME = "Teresa convent School"
TARGET_SCHOOL_ID = 4
ADMIN_USERNAME = "sunny.gupta"
MANIFEST_DIR = ROOT / "seed" / "manifests"

YEAR_NAMES_CREATED = ("2024-25", "2025-26")
YEAR_NAME_CURRENT = "2026-27"
YEAR_NAME_NEXT = "2027-28"
YEAR_SPECS = {
    "2024-25": (date(2024, 4, 1), date(2025, 3, 31)),
    "2025-26": (date(2025, 4, 1), date(2026, 3, 31)),
    "2026-27": (date(2026, 4, 1), date(2027, 3, 31)),
    "2027-28": (date(2027, 4, 1), date(2028, 3, 31)),
}
CURRENT_YEAR_END_PIN = date(2026, 12, 18)  # today's approved attendance end date

TERESA_SUBJECTS = [
    "Mathematics",
    "English",
    "Science",
    "Hindi",
    "Social Science",
    "Computer Science",
    "Physical Education",
    "Art and Craft",
]
CORE_SUBJECTS = ["Mathematics", "English", "Science"]
CLASS_NAMES_A = [f"Class {n}A" for n in range(1, 11)]
ALL_CLASS_NAMES = CLASS_NAMES_A + ["Class 1B"]
SYNTHETIC_PREFIX = "TCSS26-"
SYNTHETIC_COUNT = 180
FIXTURE_ENROLLMENT_REMARK = "SEED attendance-marks fixture enrollment"

HOLIDAYS = [
    # 2024-25
    ("Gandhi Jayanti", date(2024, 10, 2), "national", "Seeded holiday fixture"),
    ("Diwali", date(2024, 10, 31), "religious", "Seeded holiday fixture"),
    ("Christmas", date(2024, 12, 25), "religious", "Seeded holiday fixture"),
    ("Republic Day", date(2025, 1, 26), "national", "Seeded holiday fixture"),
    ("Holi", date(2025, 3, 14), "religious", "Seeded holiday fixture"),
    # 2025-26
    ("Gandhi Jayanti", date(2025, 10, 2), "national", "Seeded holiday fixture"),
    ("Diwali", date(2025, 10, 20), "religious", "Seeded holiday fixture"),
    ("Christmas", date(2025, 12, 25), "religious", "Seeded holiday fixture"),
    ("Republic Day", date(2026, 1, 26), "national", "Seeded holiday fixture"),
    ("Holi", date(2026, 3, 4), "religious", "Seeded holiday fixture"),
    # 2026-27
    ("Gandhi Jayanti", date(2026, 10, 2), "national", "Seeded holiday fixture"),
    ("Diwali", date(2026, 11, 8), "religious", "Seeded holiday fixture"),
    ("Christmas", date(2026, 12, 25), "religious", "Seeded holiday fixture"),
    ("Republic Day", date(2027, 1, 26), "national", "Seeded holiday fixture"),
    ("Holi", date(2027, 3, 12), "religious", "Seeded holiday fixture"),
]
HOLIDAY_DATES = {d for _, d, _, _ in HOLIDAYS}

ATTENDANCE_WINDOWS = {
    "2024-25": (date(2024, 11, 1), date(2025, 2, 28)),
    "2025-26": (date(2025, 11, 1), date(2026, 2, 28)),
    "2026-27": (date(2026, 10, 1), CURRENT_YEAR_END_PIN),
}
# Historical windows omit every 5th working day (school-wide unmarked date).
# Current year marks all working days; the final day is a draft partial sheet.
OMIT_EVERY_NTH_HISTORICAL = 5
CURRENT_DRAFT_FRACTION_NUM = 3
CURRENT_DRAFT_FRACTION_DEN = 5

TCS_2025_26_BY_SUBJECT = {
    "Mathematics": 45,
    "English": 46,
    "Science": 47,
    "Hindi": 48,
    "Social Science": 48,
    "Computer Science": 49,
    "Physical Education": 49,
    "Art and Craft": 49,
}
TCS_2025_26_SUBJECTS = list(TCS_2025_26_BY_SUBJECT.keys())
TCS_2024_25_BAND1 = {
    43: ["Mathematics", "Hindi", "Social Science", "Physical Education"],
    44: ["English", "Science", "Computer Science", "Art and Craft"],
}
TCS_2024_25_BAND2 = {
    35: "Mathematics",
    36: "English",
    37: "Science",
    38: "Hindi",
    39: "Social Science",
    40: "Computer Science",
    41: "Physical Education",
    42: "Art and Craft",
}

GRADE_SCALE_NAME = "SEED Balanced Grade Scale"
GRADE_SCALE_DESCRIPTION = "Seeded banded A-E scale for attendance/marks fixtures"
GRADE_LEVELS = [
    # label, rank, min, max, grade_point, is_passing
    ("A", 1, 80, 100, 10, True),
    ("B", 2, 60, 79, 8, True),
    ("C", 3, 40, 59, 6, True),
    ("D", 4, 33, 39, 4, True),
    ("E", 5, 0, 32, 0, False),
]

EXAM_SPECS = [
    {
        "key": "annual_2024",
        "name": "SEED 2024-25 Annual Examination",
        "year": "2024-25",
        "type": "Annual",
        "status": "published",
        "classes": CLASS_NAMES_A[:8],
        "subjects": CORE_SUBJECTS,
        "dates": [date(2025, 2, 17), date(2025, 2, 18), date(2025, 2, 19)],
        "lifecycle": "published",
        "partial_draft": None,
    },
    {
        "key": "annual_2025",
        "name": "SEED 2025-26 Annual Examination",
        "year": "2025-26",
        "type": "Annual",
        "status": "published",
        "classes": CLASS_NAMES_A[:9],
        "subjects": CORE_SUBJECTS,
        "dates": [date(2026, 2, 16), date(2026, 2, 17), date(2026, 2, 18)],
        "lifecycle": "published",
        "partial_draft": None,
    },
    {
        "key": "unit_test_2026",
        "name": "SEED 2026-27 Unit Test 1",
        "year": "2026-27",
        "type": "Class Test",
        "status": "published",
        "classes": ALL_CLASS_NAMES,
        "subjects": CORE_SUBJECTS,
        "dates": [date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14)],
        "lifecycle": "published",
        "partial_draft": None,
    },
    {
        "key": "half_yearly_2026",
        "name": "SEED 2026-27 Half Yearly Examination",
        "year": "2026-27",
        "type": "Half Yearly",
        "status": "draft",
        "classes": ALL_CLASS_NAMES,
        "subjects": CORE_SUBJECTS,
        "dates": [date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)],
        "lifecycle": "mixed_submitted",
        "partial_draft": ("Class 10A", "Science", 20),
    },
    {
        "key": "mid_term_2026",
        "name": "SEED 2026-27 Mid-Term Class Test",
        "year": "2026-27",
        "type": "Class Test",
        "status": "draft",
        "classes": ALL_CLASS_NAMES,
        "subjects": ["Mathematics", "English"],
        "dates": [date(2026, 12, 14), date(2026, 12, 15)],
        "lifecycle": "draft_partial",
        "partial_ratio": (3, 5),
    },
    {
        "key": "terminal_2026",
        "name": "SEED 2026-27 Terminal Examination",
        "year": "2026-27",
        "type": "Annual",
        "status": "draft",
        "classes": ALL_CLASS_NAMES,
        "subjects": CORE_SUBJECTS,
        "dates": [date(2027, 3, 15), date(2027, 3, 16), date(2027, 3, 17)],
        "lifecycle": "none",
        "partial_draft": None,
    },
]
EXAM_NAMES = [spec["name"] for spec in EXAM_SPECS]
MARKS_PER_PERCENTAGE_CYCLE = [92, 78, 62, 43, 28]
MAX_MARKS_CYCLE = [20, 25, 50, 100]

ATTENDANCE_CORRECTION_FIXTURES = [
    {
        "key": "pending",
        "class_name": "Class 1A",
        "current_status": "Absent",
        "requested_status": "Present",
        "reason": "SEED attendance correction pending: student was present at morning assembly",
        "decision": None,
        "decision_note": None,
    },
    {
        "key": "approved",
        "class_name": "Class 2A",
        "current_status": "Absent",
        "requested_status": "Present",
        "reason": "SEED attendance correction approved: medical note verified",
        "decision": True,
        "decision_note": "SEED approved: medical certificate on file",
    },
    {
        "key": "rejected",
        "class_name": "Class 3A",
        "current_status": "Present",
        "requested_status": "Absent",
        "reason": "SEED attendance correction rejected: leave was not approved",
        "decision": False,
        "decision_note": "SEED rejected: no approved leave record",
    },
]

MARK_CORRECTION_FIXTURES = [
    {
        "key": "admin_direct",
        "mode": "admin_direct",
        "class_name": "Class 2A",
        "subject": "Mathematics",
        "reason": "SEED admin correction: answer script re-totalled",
    },
    {
        "key": "pending",
        "mode": "teacher_request",
        "class_name": "Class 4A",
        "subject": "English",
        "reason": "SEED mark correction pending: recheck practical record",
        "decision": None,
    },
    {
        "key": "approved",
        "mode": "teacher_request",
        "class_name": "Class 5A",
        "subject": "Science",
        "reason": "SEED mark correction approved: practical marks updated",
        "decision": True,
        "decision_note": "SEED approved after departmental review",
    },
    {
        "key": "rejected",
        "mode": "teacher_request",
        "class_name": "Class 6A",
        "subject": "Mathematics",
        "reason": "SEED mark correction rejected: no re-evaluation required",
        "decision": False,
        "decision_note": "SEED rejected: original score verified",
    },
]

FIRST_NAMES = [
    "Aarav", "Vivaan", "Aditya", "Vihaan", "Arjun", "Sai", "Reyansh", "Ayaan",
    "Krishna", "Ishaan", "Ananya", "Diya", "Aadhya", "Saanvi", "Pari", "Anika",
    "Navya", "Myra", "Ira", "Sara", "Rohan", "Kabir", "Aryan", "Dhruv", "Yash",
    "Nisha", "Meera", "Kavya", "Pooja", "Riya", "Tara", "Neel", "Dev", "Rudra",
    "Anaya", "Kiara", "Mira", "Naina", "Rehan", "Zoya",
]
LAST_NAMES = [
    "Sharma", "Verma", "Patel", "Reddy", "Nair", "Iyer", "Kapoor", "Mehta",
    "Joshi", "Rao", "Gupta", "Kulkarni", "Desai", "Chopra", "Malhotra",
    "Bhat", "Menon", "Rathi", "Karnad", "Qureshi", "Krishnan", "Bhatia",
    "Sinha", "Dutta", "Mishra", "Pandey", "Sethi", "Arora", "Bansal", "Saxena",
]


@dataclass
class Summary:
    created: list[str] = field(default_factory=list)
    existing: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    def created_note(self, message: str) -> None:
        self.created.append(message)

    def existing_note(self, message: str) -> None:
        self.existing.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def add(self, key: str, amount: int = 1) -> None:
        self.counts[key] = self.counts.get(key, 0) + amount

    def print(self) -> None:
        if self.created:
            print("\nCreated:")
            for message in self.created:
                print(f"  + {message}")
        if self.existing:
            print("\nAlready existed (idempotent skip):")
            for message in self.existing:
                print(f"  = {message}")
        if self.warnings:
            print("\nWarnings:")
            for message in self.warnings:
                print(f"  ! {message}")
        if self.counts:
            print("\nCounts:")
            for key in sorted(self.counts):
                print(f"  {key:<38} {self.counts[key]}")


# ---------------------------------------------------------------------------
# Date / plan helpers
# ---------------------------------------------------------------------------

def _working_days(start: date, end: date) -> list[date]:
    days: list[date] = []
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5 and cursor not in HOLIDAY_DATES:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def attendance_plan() -> list[dict]:
    """Deterministic class/date sessions generated by this fixture."""
    plan: list[dict] = []
    for year_name, classes in (
        ("2024-25", CLASS_NAMES_A[:8]),
        ("2025-26", CLASS_NAMES_A[:9]),
    ):
        start, end = ATTENDANCE_WINDOWS[year_name]
        all_days = _working_days(start, end)
        days = [
            d for i, d in enumerate(all_days)
            if i % OMIT_EVERY_NTH_HISTORICAL != 0
        ]
        for class_name in classes:
            for d in days:
                plan.append({
                    "year": year_name,
                    "class_name": class_name,
                    "date": d,
                    "mode": "submitted",
                    "partial": None,
                })
    year_name = YEAR_NAME_CURRENT
    start, end = ATTENDANCE_WINDOWS[year_name]
    end = min(end, date.today())
    all_days = _working_days(start, end)
    if not all_days:
        return plan
    last_day = all_days[-1]
    for class_name in CLASS_NAMES_A + ["Class 1B"]:
        for d in all_days:
            if d == last_day:
                plan.append({
                    "year": year_name,
                    "class_name": class_name,
                    "date": d,
                    "mode": "draft",
                    "partial": (CURRENT_DRAFT_FRACTION_NUM, CURRENT_DRAFT_FRACTION_DEN),
                })
            else:
                plan.append({
                    "year": year_name,
                    "class_name": class_name,
                    "date": d,
                    "mode": "submitted",
                    "partial": None,
                })
    return plan


def exam_spec_by_key(key: str) -> dict:
    for spec in EXAM_SPECS:
        if spec["key"] == key:
            return spec
    raise KeyError(key)


def grade_number(class_name: str) -> int:
    match = re.match(r"^Class (\d+)([AB])$", class_name)
    if not match:
        raise ValueError(f"Unrecognized class name: {class_name!r}")
    return int(match.group(1))


def class_teacher_staff_for(class_name: str) -> int:
    if class_name == "Class 1B":
        return 45
    return 34 + grade_number(class_name)


def synthetic_admission_no(index: int) -> str:
    return f"{SYNTHETIC_PREFIX}{index:03d}"


def synthetic_student_specs() -> list[dict]:
    specs = []
    for i in range(1, SYNTHETIC_COUNT + 1):
        if i <= 150:
            class_name = CLASS_NAMES_A[(i - 1) // 15]
        else:
            class_name = "Class 1B"
        grade = grade_number(class_name)
        first = FIRST_NAMES[(i - 1) % len(FIRST_NAMES)]
        last = LAST_NAMES[((i - 1) // len(FIRST_NAMES) + (i - 1) * 3) % len(LAST_NAMES)]
        birth_year = 2026 - (grade + 5)
        specs.append({
            "admission_no": synthetic_admission_no(i),
            "name": f"{first} {last}",
            "class_name": class_name,
            "gender": "Female" if i % 2 == 0 else "Male",
            "date_of_birth": date(
                birth_year, ((i - 1) % 12) + 1, ((i - 1) % 27) + 1
            ),
        })
    return specs


def student_status_hash(student_id: int, on_date: date) -> bool:
    """Deterministic ~11% baseline absence."""
    digest = hashlib.sha256(
        f"{student_id}:{on_date.isoformat()}".encode("utf-8")
    ).hexdigest()
    return int(digest[:8], 16) % 100 < 11


# ---------------------------------------------------------------------------
# Session / manifest helpers
# ---------------------------------------------------------------------------

def _make_session(database_url: str | None = None) -> tuple[Session, object]:
    if database_url is None:
        from seed.run import database_url as default_database_url
        database_url = default_database_url()
    engine = create_engine(database_url, pool_pre_ping=True)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return SessionLocal(), engine


def _resolve_school(db: Session, school_name: str = SCHOOL_NAME) -> School:
    school = db.query(School).filter(School.name == school_name).first()
    if school is None:
        raise SystemExit(f"School {school_name!r} not found")
    if school.school_id != TARGET_SCHOOL_ID:
        raise SystemExit(
            f"This fixture is designed for {SCHOOL_NAME!r} (school_id={TARGET_SCHOOL_ID}); "
            f"got school_id={school.school_id}."
        )
    return school


def _resolve_admin(db: Session, school_id: int) -> User:
    admin = (
        db.query(User)
        .filter(
            User.school_id == school_id,
            User.username == ADMIN_USERNAME,
            User.role == "admin",
        )
        .first()
    )
    if admin is None:
        admin = (
            db.query(User)
            .filter(User.school_id == school_id, User.role == "admin")
            .order_by(User.user_id)
            .first()
        )
    if admin is None:
        raise SystemExit(f"No admin user found for school_id={school_id}")
    return admin


def _teacher_user_map(db: Session, school_id: int) -> dict[int, int]:
    rows = (
        db.query(User)
        .filter(
            User.school_id == school_id,
            User.role == "teacher",
            User.is_active.is_(True),
            User.linked_person_id.is_not(None),
        )
        .all()
    )
    return {row.linked_person_id: row.user_id for row in rows}


def manifest_path(run_id: str) -> Path:
    if not re.match(r"^am-[A-Za-z0-9-]+$", run_id or ""):
        raise SystemExit(f"Invalid run_id: {run_id!r}")
    return MANIFEST_DIR / f"{run_id}.json"


def _write_manifest(manifest: dict) -> Path:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    path = manifest_path(manifest["run_id"])
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
    return path


def _new_run_id() -> str:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"am-{stamp}-{uuid.uuid4().hex[:6]}"


# ---------------------------------------------------------------------------
# Phase 2 prerequisites
# ---------------------------------------------------------------------------

_ACTIVE_ENROLLMENT_STATUSES = ("enrolled", "promoted", "retained", "new")
_ATTENDANCE_CORRECTION_REASONS = {
    fixture["reason"]: fixture for fixture in ATTENDANCE_CORRECTION_FIXTURES
}
_MARK_CORRECTION_REASONS = {
    fixture["reason"]: fixture for fixture in MARK_CORRECTION_FIXTURES
}


def _ensure_year(
    db: Session, school_id: int, name: str, *, create_if_missing: bool,
    is_active: bool, summary: Summary,
) -> AcademicYear | None:
    year = (
        db.query(AcademicYear)
        .filter(AcademicYear.school_id == school_id, AcademicYear.name == name)
        .first()
    )
    if year is not None:
        return year
    if not create_if_missing:
        raise SystemExit(f"Expected academic year {name!r} to exist for school_id={school_id}")
    start, end = YEAR_SPECS[name]
    year = academics_repo.create_year(db, school_id, {
        "name": name,
        "start_date": start,
        "end_date": end,
        "is_active": is_active,
        "is_founding": False,
    })
    summary.created_note(f"AcademicYear {name} (id={year.year_id})")
    return year


def _ensure_periods(
    db: Session, school_id: int, years: dict[str, AcademicYear], summary: Summary
) -> dict[tuple[str, str], AcademicPeriod]:
    periods: dict[tuple[str, str], AcademicPeriod] = {}
    created_count = 0
    for year_name in ("2024-25", "2025-26", YEAR_NAME_CURRENT):
        year = years[year_name]
        sep_end = date(year.start_date.year, 9, 30)
        oct_start = date(year.start_date.year, 10, 1)
        specs = [
            ("Term 1", year.start_date, sep_end),
            ("Term 2", oct_start, year.end_date),
        ]
        for period_name, start, end in specs:
            period = (
                db.query(AcademicPeriod)
                .filter(
                    AcademicPeriod.year_id == year.year_id,
                    AcademicPeriod.name == period_name,
                )
                .first()
            )
            if period is None:
                period = academics_repo.create_period(db, year, {
                    "name": period_name,
                    "start_date": start,
                    "end_date": end,
                    "is_active": True,
                })
                created_count += 1
            periods[(year_name, period_name)] = period
    if created_count:
        summary.created_note(f"AcademicPeriod rows: {created_count}")
    else:
        summary.existing_note("AcademicPeriod rows for 2024-25, 2025-26, 2026-27")
    return periods


def _ensure_holidays(db: Session, school_id: int, summary: Summary) -> None:
    existing = {
        row.holiday_date
        for row in db.query(Holiday.holiday_date)
        .filter(Holiday.school_id == school_id, Holiday.holiday_date.in_(HOLIDAY_DATES))
        .all()
    }
    created_count = 0
    for occasion, holiday_date, category, description in HOLIDAYS:
        if holiday_date in existing:
            continue
        taken = (
            db.query(Holiday.holiday_id)
            .filter(Holiday.school_id == school_id, Holiday.holiday_date == holiday_date)
            .first()
        )
        if taken is not None:
            raise SystemExit(
                f"Holiday date {holiday_date} already exists for school_id={school_id} "
                "with different seed metadata; preserving existing row."
            )
        academics_repo.create_holiday_range(
            db, school_id, occasion, holiday_date, holiday_date, category, description
        )
        existing.add(holiday_date)
        created_count += 1
    if created_count:
        summary.created_note(f"Holiday rows: {created_count}")
    else:
        summary.existing_note(f"Holiday rows ({len(HOLIDAY_DATES)} dates)")


def _ensure_class_1b(
    db: Session, school_id: int, summary: Summary
) -> dict[str, SchoolClass]:
    cls = (
        db.query(SchoolClass)
        .filter(SchoolClass.school_id == school_id, SchoolClass.name == "Class 1B")
        .first()
    )
    if cls is None:
        cls = academics_repo.create_class(db, school_id, {
            "name": "Class 1B",
            "class_teacher_staff_id": class_teacher_staff_for("Class 1B"),
        })
        summary.created_note(f"SchoolClass Class 1B (id={cls.class_id})")
    else:
        summary.existing_note("SchoolClass Class 1B")

    rows = (
        db.query(SchoolClass)
        .filter(
            SchoolClass.school_id == school_id,
            SchoolClass.name.in_(ALL_CLASS_NAMES),
            SchoolClass.is_active.is_(True),
        )
        .all()
    )
    classes = {row.name: row for row in rows}
    missing = [name for name in ALL_CLASS_NAMES if name not in classes]
    if missing:
        raise SystemExit(f"Missing required classes for school_id={school_id}: {missing}")
    return classes


def _ensure_synthetic_students(
    db: Session, school_id: int, classes: dict[str, SchoolClass], summary: Summary
) -> list[Student]:
    specs = synthetic_student_specs()
    admissions = [spec["admission_no"] for spec in specs]
    existing = {
        row.admission_no: row
        for row in db.query(Student)
        .filter(Student.school_id == school_id, Student.admission_no.in_(admissions))
        .all()
    }
    created_count = 0
    for spec in specs:
        if spec["admission_no"] in existing:
            continue
        cls = classes[spec["class_name"]]
        student = people_repo.create_student(db, school_id, {
            "class_id": cls.class_id,
            "admission_no": spec["admission_no"],
            "name": spec["name"],
            "gender": spec["gender"],
            "date_of_birth": spec["date_of_birth"],
        })
        existing[spec["admission_no"]] = student
        created_count += 1
    if created_count:
        summary.created_note(f"Synthetic students: {created_count}")
    else:
        summary.existing_note(f"Synthetic students ({len(specs)} admission numbers)")
    return [existing[admission] for admission in admissions]


def _desired_enrollments(
    students: list[Student],
    school_classes: dict[str, SchoolClass],
    class_name_by_id: dict[int, str],
    years: dict[str, AcademicYear],
) -> list[tuple[int, int, int, str]]:
    """(student_id, year_id, class_id, status) for current + 2 prior years."""
    desired: list[tuple[int, int, int, str]] = []
    year_2026 = years[YEAR_NAME_CURRENT].year_id
    year_2025 = years["2025-26"].year_id
    year_2024 = years["2024-25"].year_id
    for student in students:
        current_name = class_name_by_id.get(student.class_id)
        if current_name is None:
            raise SystemExit(
                f"Student {student.student_id} ({student.admission_no}) is in unknown class {student.class_id}"
            )
        desired.append((student.student_id, year_2026, student.class_id, "enrolled"))
        match = re.match(r"^Class (\d+)A$", current_name)
        if not match:
            continue
        grade = int(match.group(1))
        if grade >= 2:
            prior_name = f"Class {grade - 1}A"
            desired.append((
                student.student_id, year_2025, school_classes[prior_name].class_id, "promoted"
            ))
        if grade >= 3:
            prior2_name = f"Class {grade - 2}A"
            desired.append((
                student.student_id, year_2024, school_classes[prior2_name].class_id, "promoted"
            ))
    return desired


def _ensure_enrollments(
    db: Session,
    school_id: int,
    admin_id: int,
    students: list[Student],
    classes: dict[str, SchoolClass],
    years: dict[str, AcademicYear],
    summary: Summary,
) -> tuple[
    dict[int, dict[int, int]],
    dict[int, dict[int, list[int]]],
]:
    class_name_by_id = {cls.class_id: cls.name for cls in classes.values()}
    desired = _desired_enrollments(students, classes, class_name_by_id, years)
    year_ids = {
        years[YEAR_NAME_CURRENT].year_id,
        years["2025-26"].year_id,
        years["2024-25"].year_id,
    }
    student_ids = {student.student_id for student in students}

    existing_by_key: dict[tuple[int, int], ClassEnrollment] = {}
    rows = (
        db.query(ClassEnrollment)
        .filter(
            ClassEnrollment.student_id.in_(student_ids),
            ClassEnrollment.academic_year_id.in_(year_ids),
            ClassEnrollment.status.in_(_ACTIVE_ENROLLMENT_STATUSES),
        )
        .all()
    )
    for row in rows:
        existing_by_key[(row.student_id, row.academic_year_id)] = row

    created = 0
    for student_id, year_id, class_id, status in desired:
        row = existing_by_key.get((student_id, year_id))
        if row is not None:
            if row.class_id != class_id:
                raise SystemExit(
                    "Existing active ClassEnrollment conflicts with desired fixture: "
                    f"student={student_id} year={year_id} existing_class={row.class_id} "
                    f"desired_class={class_id}"
                )
            continue
        new_row = ClassEnrollment(
            student_id=student_id,
            class_id=class_id,
            academic_year_id=year_id,
            status=status,
            decided_by=admin_id,
            remarks=FIXTURE_ENROLLMENT_REMARK,
        )
        db.add(new_row)
        existing_by_key[(student_id, year_id)] = new_row
        created += 1
    if created:
        db.commit()
        summary.created_note(f"ClassEnrollment rows: {created}")
    else:
        summary.existing_note("ClassEnrollment rows")

    # Reload authoritative mapping for all seeded fixture enrolments.
    enrolment_class_map: dict[int, dict[int, int]] = defaultdict(dict)
    enrolment_students_map: dict[int, dict[int, list[int]]] = defaultdict(
        lambda: defaultdict(list)
    )
    # Build stable order by admission_no.
    order = {student.student_id: student.admission_no for student in students}
    rows = (
        db.query(ClassEnrollment)
        .filter(
            ClassEnrollment.student_id.in_(student_ids),
            ClassEnrollment.academic_year_id.in_(year_ids),
            ClassEnrollment.status.in_(_ACTIVE_ENROLLMENT_STATUSES),
        )
        .all()
    )
    for row in rows:
        enrolment_class_map[row.academic_year_id][row.student_id] = row.class_id
        enrolment_students_map[row.academic_year_id][row.class_id].append(row.student_id)
    for year_map in enrolment_students_map.values():
        for class_id, ids in year_map.items():
            ids.sort(key=lambda sid: order.get(sid, ""))
    return dict(enrolment_class_map), {
        year_id: dict(class_map)
        for year_id, class_map in enrolment_students_map.items()
    }


def _ensure_offerings(
    db: Session,
    classes: dict[str, SchoolClass],
    subjects: dict[str, Subject],
    summary: Summary,
) -> dict[int, list[int]]:
    created = 0
    existing = 0
    by_class: dict[int, list[int]] = {}
    for class_name in ALL_CLASS_NAMES:
        cls = classes[class_name]
        subject_ids: list[int] = []
        for subject_name in TERESA_SUBJECTS:
            subject = subjects[subject_name]
            row = (
                db.query(ClassSubject)
                .filter(
                    ClassSubject.class_id == cls.class_id,
                    ClassSubject.subject_id == subject.subject_id,
                )
                .first()
            )
            if row is None:
                academics_repo.set_offering(db, cls.class_id, subject.subject_id, True)
                created += 1
            else:
                existing += 1
            subject_ids.append(subject.subject_id)
        by_class[cls.class_id] = subject_ids
    if created:
        summary.created_note(f"ClassSubject offerings: {created}")
    if existing:
        summary.existing_note(f"ClassSubject offerings: {existing}")
    return by_class


def _ensure_student_subjects(
    db: Session,
    school_id: int,
    students: list[Student],
    enrolment_class_map: dict[int, dict[int, int]],
    offerings_by_class: dict[int, list[int]],
    years: dict[str, AcademicYear],
    summary: Summary,
) -> None:
    year_ids = {
        years[YEAR_NAME_CURRENT].year_id,
        years["2025-26"].year_id,
        years["2024-25"].year_id,
    }
    student_ids = {student.student_id for student in students}
    existing_keys = {
        (row.student_id, row.subject_id, row.academic_year_id)
        for row in db.query(
            StudentSubject.student_id,
            StudentSubject.subject_id,
            StudentSubject.academic_year_id,
        )
        .filter(
            StudentSubject.student_id.in_(student_ids),
            StudentSubject.academic_year_id.in_(year_ids),
        )
        .all()
    }
    # Validate offerings through the repository validator for each class/subject pair.
    for class_id, subject_ids in offerings_by_class.items():
        for subject_id in subject_ids:
            if not academics_repo.subject_offered(db, class_id, subject_id):
                raise SystemExit(
                    f"Subject {subject_id} is not offered to class_id={class_id}"
                )

    to_add: list[StudentSubject] = []
    created = 0
    for year_id, student_class_map in enrolment_class_map.items():
        for student_id, class_id in student_class_map.items():
            for subject_id in offerings_by_class.get(class_id, []):
                key = (student_id, subject_id, year_id)
                if key in existing_keys:
                    continue
                to_add.append(StudentSubject(
                    student_id=student_id,
                    subject_id=subject_id,
                    academic_year_id=year_id,
                    state="enrolled",
                    is_optional=False,
                ))
                existing_keys.add(key)
                created += 1
                if len(to_add) >= 1000:
                    db.add_all(to_add)
                    db.commit()
                    to_add = []
    if to_add:
        db.add_all(to_add)
        db.commit()
    if created:
        summary.created_note(f"StudentSubject rows: {created}")
    else:
        summary.existing_note("StudentSubject rows")


def _tcs_plan(
    classes: dict[str, SchoolClass],
    subjects: dict[str, Subject],
    years: dict[str, AcademicYear],
) -> list[dict]:
    plans: list[dict] = []

    def add(year_name: str, class_name: str, staff_id: int, subject_name: str) -> None:
        start, end = YEAR_SPECS[year_name]
        plans.append({
            "year_name": year_name,
            "year_id": years[year_name].year_id,
            "class_id": classes[class_name].class_id,
            "class_name": class_name,
            "subject_id": subjects[subject_name].subject_id,
            "subject_name": subject_name,
            "staff_id": staff_id,
            "valid_from": start,
            "valid_to": end,
        })

    # 2025-26: Classes 1A-9A, staff 45-49 (all have teacher logins)
    for class_name in CLASS_NAMES_A[:9]:
        for subject_name, staff_id in TCS_2025_26_BY_SUBJECT.items():
            add("2025-26", class_name, staff_id, subject_name)

    # 2024-25 classes 1A-6A: staff 43/44
    for class_name in CLASS_NAMES_A[:6]:
        for staff_id, subject_names in TCS_2024_25_BAND1.items():
            for subject_name in subject_names:
                add("2024-25", class_name, staff_id, subject_name)

    # 2024-25 classes 7A-8A: staff 35-42
    for class_name in CLASS_NAMES_A[6:8]:
        for staff_id, subject_name in TCS_2024_25_BAND2.items():
            add("2024-25", class_name, staff_id, subject_name)

    # 2026-27 Class 1B: staff 45-49
    for subject_name, staff_id in TCS_2025_26_BY_SUBJECT.items():
        add(YEAR_NAME_CURRENT, "Class 1B", staff_id, subject_name)
    return plans


def _ensure_tcs(
    db: Session,
    school_id: int,
    classes: dict[str, SchoolClass],
    subjects: dict[str, Subject],
    years: dict[str, AcademicYear],
    summary: Summary,
) -> None:
    plans = _tcs_plan(classes, subjects, years)
    created = 0
    existing = 0
    for plan in plans:
        row = (
            db.query(TeacherClassSubject)
            .filter(
                TeacherClassSubject.staff_id == plan["staff_id"],
                TeacherClassSubject.class_id == plan["class_id"],
                TeacherClassSubject.subject_id == plan["subject_id"],
            )
            .first()
        )
        if row is not None:
            if row.academic_year_id not in (None, plan["year_id"]):
                raise SystemExit(
                    "Existing TeacherClassSubject row conflicts with fixture "
                    f"(staff={plan['staff_id']} class={plan['class_name']} "
                    f"subject={plan['subject_name']} existing_year={row.academic_year_id} "
                    f"desired_year={plan['year_id']})"
                )
            existing += 1
            continue
        people_repo.add_teaching_assignment(db, school_id, {
            "staff_id": plan["staff_id"],
            "class_id": plan["class_id"],
            "subject_id": plan["subject_id"],
            "is_class_teacher": False,
            "academic_year_id": plan["year_id"],
            "valid_from": plan["valid_from"],
            "valid_to": plan["valid_to"],
            "is_active": True,
        })
        created += 1
    if created:
        summary.created_note(f"TeacherClassSubject rows: {created}")
    if existing:
        summary.existing_note(f"TeacherClassSubject rows: {existing}")


def _ensure_cta(
    db: Session,
    school_id: int,
    admin_id: int,
    classes: dict[str, SchoolClass],
    years: dict[str, AcademicYear],
    summary: Summary,
) -> None:
    plans: list[tuple[str, str, int]] = []
    for year_name in ("2024-25", "2025-26"):
        for class_name in CLASS_NAMES_A:
            plans.append((year_name, class_name, class_teacher_staff_for(class_name)))
    plans.append((YEAR_NAME_CURRENT, "Class 1B", 45))

    created = 0
    existing = 0
    for year_name, class_name, staff_id in plans:
        year_id = years[year_name].year_id
        cls = classes[class_name]
        row = (
            db.query(ClassTeacherAssignment)
            .filter(
                ClassTeacherAssignment.school_id == school_id,
                ClassTeacherAssignment.class_id == cls.class_id,
                ClassTeacherAssignment.academic_year_id == year_id,
                ClassTeacherAssignment.responsibility_type == "primary",
                ClassTeacherAssignment.is_active.is_(True),
            )
            .first()
        )
        if row is not None:
            if row.staff_id != staff_id:
                raise SystemExit(
                    "Existing primary ClassTeacherAssignment conflicts with fixture: "
                    f"year={year_name} class={class_name} existing_staff={row.staff_id} "
                    f"desired_staff={staff_id}"
                )
            existing += 1
            continue
        start, end = YEAR_SPECS[year_name]
        people_repo.create_class_teacher_assignment(db, school_id, {
            "staff_id": staff_id,
            "class_id": cls.class_id,
            "academic_year_id": year_id,
            "responsibility_type": "primary",
            "valid_from": start,
            "valid_to": end,
            "is_active": True,
        }, granted_by=admin_id)
        created += 1
    if created:
        summary.created_note(f"ClassTeacherAssignment rows: {created}")
    if existing:
        summary.existing_note(f"ClassTeacherAssignment rows: {existing}")


def _ensure_grade_scale(
    db: Session, school_id: int, summary: Summary
) -> tuple[GradeScale, dict[str, GradeLevel]]:
    scale = (
        db.query(GradeScale)
        .filter(
            GradeScale.school_id == school_id,
            GradeScale.name == GRADE_SCALE_NAME,
            GradeScale.version == 1,
        )
        .first()
    )
    if scale is None:
        scale = academics_repo.create_grade_scale(db, school_id, {
            "name": GRADE_SCALE_NAME,
            "description": GRADE_SCALE_DESCRIPTION,
            "version": 1,
            "effective_from": date(2024, 4, 1),
            "is_active": False,
        })
        summary.created_note(f"GradeScale {GRADE_SCALE_NAME!r} (id={scale.scale_id})")
    else:
        summary.existing_note(f"GradeScale {GRADE_SCALE_NAME!r}")

    levels: dict[str, GradeLevel] = {}
    created_levels = 0
    for label, rank, min_score, max_score, grade_point, is_passing in GRADE_LEVELS:
        level = (
            db.query(GradeLevel)
            .filter(GradeLevel.scale_id == scale.scale_id, GradeLevel.label == label)
            .first()
        )
        if level is None:
            level = academics_repo.create_grade_level(db, scale.scale_id, {
                "label": label,
                "rank": rank,
                "min_score": min_score,
                "max_score": max_score,
                "description": f"Seeded band {label}: {min_score}-{max_score}%",
                "grade_point": grade_point,
                "is_passing": is_passing,
            })
            created_levels += 1
        levels[label] = level
    if created_levels:
        summary.created_note(f"GradeLevel rows: {created_levels}")
    else:
        summary.existing_note("GradeLevel rows")
    return scale, levels


def _seed_prerequisites(
    db: Session, school: School, summary: Summary
) -> dict:
    school_id = school.school_id
    admin = _resolve_admin(db, school_id)

    # Calendar years
    years: dict[str, AcademicYear] = {}
    for year_name in ("2024-25", "2025-26"):
        year = _ensure_year(
            db, school_id, year_name, create_if_missing=True,
            is_active=False, summary=summary,
        )
        years[year_name] = year
    current = _ensure_year(
        db, school_id, YEAR_NAME_CURRENT, create_if_missing=False,
        is_active=True, summary=summary,
    )
    years[YEAR_NAME_CURRENT] = current
    next_year = (
        db.query(AcademicYear)
        .filter(AcademicYear.school_id == school_id, AcademicYear.name == YEAR_NAME_NEXT)
        .first()
    )
    if next_year is not None:
        years[YEAR_NAME_NEXT] = next_year

    periods = _ensure_periods(db, school_id, years, summary)
    _ensure_holidays(db, school_id, summary)
    classes = _ensure_class_1b(db, school_id, summary)

    subject_rows = (
        db.query(Subject)
        .filter(Subject.school_id == school_id, Subject.is_active.is_(True))
        .all()
    )
    subjects = {row.name: row for row in subject_rows}
    missing_subjects = [name for name in TERESA_SUBJECTS if name not in subjects]
    if missing_subjects:
        raise SystemExit(f"Missing Teresa subjects: {missing_subjects}")
    core_subjects = {name: subjects[name] for name in CORE_SUBJECTS}

    synthetic_students = _ensure_synthetic_students(db, school_id, classes, summary)
    all_students = (
        db.query(Student)
        .filter(Student.school_id == school_id, Student.is_active.is_(True))
        .order_by(Student.admission_no)
        .all()
    )
    enrolment_class_map, enrolment_students_map = _ensure_enrollments(
        db, school_id, admin.user_id, all_students, classes, years, summary
    )
    offerings_by_class = _ensure_offerings(db, classes, subjects, summary)
    _ensure_student_subjects(
        db, school_id, all_students, enrolment_class_map, offerings_by_class,
        years, summary,
    )
    _ensure_tcs(db, school_id, classes, subjects, years, summary)
    _ensure_cta(db, school_id, admin.user_id, classes, years, summary)
    grade_scale, grade_levels = _ensure_grade_scale(db, school_id, summary)
    teacher_users = _teacher_user_map(db, school_id)
    required_staff = set(range(35, 50))
    missing_logins = sorted(staff for staff in required_staff if staff not in teacher_users)
    if missing_logins:
        raise SystemExit(
            f"Expected teacher login mapping for staff {missing_logins} "
            "(needed for class teachers/subject teachers)"
        )

    return {
        "school": school,
        "school_id": school_id,
        "admin": admin,
        "admin_id": admin.user_id,
        "years": years,
        "periods": periods,
        "classes": classes,
        "subjects": subjects,
        "core_subjects": core_subjects,
        "offerings_by_class": offerings_by_class,
        "synthetic_students": synthetic_students,
        "all_students": all_students,
        "student_by_id": {student.student_id: student for student in all_students},
        "enrolment_class_map": enrolment_class_map,
        "enrolment_students_map": enrolment_students_map,
        "teacher_users": teacher_users,
        "grade_scale": grade_scale,
        "grade_levels": grade_levels,
    }


# ---------------------------------------------------------------------------
# Phase 3 attendance
# ---------------------------------------------------------------------------

def _roster_for_year_class(
    ctx: dict, year_name: str, class_id: int
) -> list[int]:
    year_id = ctx["years"][year_name].year_id
    roster = ctx["enrolment_students_map"].get(year_id, {}).get(class_id, [])
    if not roster:
        raise SystemExit(
            f"No active enrolled roster found for {year_name} class_id={class_id}"
        )
    return roster


def _seed_attendance(db: Session, ctx: dict, summary: Summary) -> list[int]:
    """Seed attendance sessions, rows and initial history.

    Historical attendance belongs to the student's class *in that year*, so it
    cannot go through the current-roster draft helper. We therefore use the
    repository validators (validate_attendance_date, validate_entries,
    academic-year enrollment mapping) and mirror the exact draft/submitted
    workflow columns and history rows produced by save_session_draft +
    submit_session.
    """
    school_id = ctx["school_id"]
    admin_id = ctx["admin_id"]
    plan = attendance_plan()
    class_ids = {cls.class_id for cls in ctx["classes"].values()}

    existing_sessions = {
        (row.class_id, row.attendance_date): row
        for row in db.query(AttendanceSession)
        .filter(
            AttendanceSession.school_id == school_id,
            AttendanceSession.class_id.in_(class_ids),
            AttendanceSession.scope_key == "class",
        )
        .all()
    }

    created_sessions = 0
    created_attendance = 0
    created_history = 0
    created_attendance_ids: list[int] = []
    skipped_existing = 0
    processed = 0
    for item in plan:
        processed += 1
        year_name = item["year"]
        class_name = item["class_name"]
        the_date = item["date"]
        mode = item["mode"]
        year_id = ctx["years"][year_name].year_id
        cls = ctx["classes"][class_name]
        class_id = cls.class_id

        if (class_id, the_date) in existing_sessions:
            skipped_existing += 1
            continue

        attendance_repo.validate_attendance_date(the_date)
        roster = _roster_for_year_class(ctx, year_name, class_id)
        for student_id in roster:
            if ctx["enrolment_class_map"].get(year_id, {}).get(student_id) != class_id:
                raise SystemExit(
                    f"Roster mismatch for year={year_name} class={class_name} "
                    f"student={student_id}"
                )

        selected = roster
        if item["partial"] is not None:
            num, den = item["partial"]
            count = max(1, len(roster) * num // den)
            selected = roster[:count]

        entries = [
            {
                "student_id": student_id,
                "status": "Absent" if student_status_hash(student_id, the_date) else "Present",
            }
            for student_id in selected
        ]
        attendance_repo.validate_entries(entries, allow_unmarked=False)

        # Preserve any unexpected pre-existing attendance rows on this date.
        existing_rows = (
            db.query(Attendance.attendance_id)
            .filter(
                Attendance.student_id.in_(roster),
                Attendance.date == the_date,
            )
            .first()
        )
        if existing_rows is not None:
            summary.warn(
                f"Preserving existing attendance rows for class={class_name} date={the_date}"
            )
            skipped_existing += 1
            continue

        staff_id = class_teacher_staff_for(class_name)
        teacher_user_id = ctx["teacher_users"].get(staff_id)
        if teacher_user_id is None:
            raise SystemExit(f"No teacher login found for class teacher staff_id={staff_id}")
        now = dt.datetime.now().replace(microsecond=0)
        session_row = AttendanceSession(
            school_id=school_id,
            class_id=class_id,
            subject_id=None,
            attendance_date=the_date,
            scope_key="class",
            responsible_staff_id=staff_id,
            workflow_status="draft",
        )
        db.add(session_row)
        db.flush()

        attendance_rows = [
            Attendance(
                student_id=entry["student_id"],
                class_id=class_id,
                date=the_date,
                status=entry["status"],
                marked_by=staff_id,
                workflow_status="draft",
                session_id=session_row.session_id,
                updated_by_user=teacher_user_id,
            )
            for entry in entries
        ]
        db.add_all(attendance_rows)
        db.flush()
        created_attendance_ids.extend(row.attendance_id for row in attendance_rows)

        history_rows = [
            AttendanceHistory(
                attendance_id=row.attendance_id,
                student_id=row.student_id,
                school_id=school_id,
                old_status=None,
                new_status=row.status,
                changed_by=teacher_user_id,
                reason="draft saved",
            )
            for row in attendance_rows
        ]
        db.add_all(history_rows)

        if mode == "submitted":
            session_row.workflow_status = "submitted"
            session_row.submitted_at = now
            session_row.submitted_by = teacher_user_id
            for row in attendance_rows:
                row.workflow_status = "submitted"
        elif mode != "draft":
            raise SystemExit(f"Unknown attendance mode: {mode!r}")

        db.commit()
        existing_sessions[(class_id, the_date)] = session_row
        created_sessions += 1
        created_attendance += len(attendance_rows)
        created_history += len(history_rows)

        if processed % 200 == 0:
            print(
                f"  [attendance] processed {processed}/{len(plan)} planned sessions "
                f"(created={created_sessions})",
                flush=True,
            )

    summary.add("attendance_sessions_created", created_sessions)
    summary.add("attendance_sessions_existing", skipped_existing)
    summary.add("attendance_rows_created", created_attendance)
    summary.add("attendance_history_rows_created", created_history)
    if created_sessions:
        summary.created_note(f"AttendanceSession rows: {created_sessions}")
        summary.created_note(f"Attendance rows: {created_attendance}")
        summary.created_note(f"AttendanceHistory initial rows: {created_history}")
    if skipped_existing:
        summary.existing_note(f"Attendance sessions already present/skipped: {skipped_existing}")
    return created_attendance_ids


def _seed_attendance_corrections(
    db: Session, ctx: dict, summary: Summary
) -> None:
    school_id = ctx["school_id"]
    admin_id = ctx["admin_id"]
    start, end = ATTENDANCE_WINDOWS[YEAR_NAME_CURRENT]
    end = min(end, date.today())

    for fixture in ATTENDANCE_CORRECTION_FIXTURES:
        reason = fixture["reason"]
        existing = (
            db.query(AttendanceCorrectionRequest)
            .filter(
                AttendanceCorrectionRequest.school_id == school_id,
                AttendanceCorrectionRequest.reason == reason,
            )
            .order_by(AttendanceCorrectionRequest.request_id)
            .first()
        )
        desired_decision = fixture["decision"]
        if existing is not None:
            if desired_decision is not None and existing.status == "pending":
                attendance_repo.decide_attendance_correction_request(
                    db, school_id, existing.request_id, desired_decision,
                    admin_id, fixture["decision_note"],
                )
                db.commit()
                summary.created_note(
                    f"AttendanceCorrectionRequest #{existing.request_id} "
                    f"decided={existing.status}"
                )
            else:
                summary.existing_note(
                    f"AttendanceCorrectionRequest {fixture['key']} "
                    f"(id={existing.request_id}, status={existing.status})"
                )
            continue

        cls = ctx["classes"][fixture["class_name"]]
        target = (
            db.query(Attendance)
            .filter(
                Attendance.class_id == cls.class_id,
                Attendance.attendance_id.in_(ctx.get("created_attendance_ids", [])),
                Attendance.date >= start,
                Attendance.date <= end,
                Attendance.status == fixture["current_status"],
                Attendance.workflow_status == "submitted",
                Attendance.session_id.is_not(None),
            )
            .order_by(Attendance.date.desc(), Attendance.student_id.asc())
            .first()
        )
        if target is None:
            raise SystemExit(
                f"No submitted {fixture['current_status']} attendance row found for "
                f"{fixture['class_name']} to create {fixture['key']} correction fixture"
            )
        staff_id = class_teacher_staff_for(fixture["class_name"])
        teacher_user_id = ctx["teacher_users"][staff_id]
        row = attendance_repo.create_attendance_correction_request(
            db,
            school_id=school_id,
            attendance=target,
            requested_status=fixture["requested_status"],
            reason=reason,
            user_id=teacher_user_id,
            staff_id=staff_id,
        )
        db.commit()
        summary.created_note(
            f"AttendanceCorrectionRequest #{row.request_id} ({fixture['key']}, pending)"
        )
        if desired_decision is not None:
            attendance_repo.decide_attendance_correction_request(
                db, school_id, row.request_id, desired_decision,
                admin_id, fixture["decision_note"],
            )
            db.commit()
            summary.created_note(
                f"AttendanceCorrectionRequest #{row.request_id} decided={row.status}"
            )


# ---------------------------------------------------------------------------
# Phase 4 examinations, sessions, marks, corrections
# ---------------------------------------------------------------------------

def _ensure_exam(
    db: Session, ctx: dict, spec: dict, summary: Summary
) -> Examination:
    school_id = ctx["school_id"]
    year = ctx["years"][spec["year"]]
    exam_type = (
        db.query(ExaminationType)
        .filter(
            ExaminationType.school_id == school_id,
            ExaminationType.name == spec["type"],
        )
        .first()
    )
    if exam_type is None:
        raise SystemExit(
            f"ExaminationType {spec['type']!r} not found for school_id={school_id}"
        )
    period = ctx["periods"][(spec["year"], "Term 2")]
    exam = (
        db.query(Examination)
        .filter(
            Examination.school_id == school_id,
            Examination.year_id == year.year_id,
            Examination.name == spec["name"],
        )
        .first()
    )
    if exam is None:
        exam = academics_repo.create_examination(
            db, school_id, ctx["admin_id"], {
                "type_id": exam_type.type_id,
                "year_id": year.year_id,
                "period_id": period.period_id,
                "name": spec["name"],
                "description": f"Seeded {spec['year']} examination fixture",
                "result_format_expectation": "marks",
                "grade_scale_id": ctx["grade_scale"].scale_id,
            },
        )
        summary.created_note(f"Examination {spec['name']!r} (id={exam.exam_id})")
    else:
        summary.existing_note(f"Examination {spec['name']!r} (id={exam.exam_id})")
    return exam


def _ensure_exam_sessions(
    db: Session,
    ctx: dict,
    spec: dict,
    exam: Examination,
    summary: Summary,
) -> list[dict]:
    school_id = ctx["school_id"]
    subject_map = ctx["core_subjects"]
    created = 0
    existing = 0
    for session_date in spec["dates"]:
        if session_date.weekday() >= 5 or session_date in HOLIDAY_DATES:
            raise SystemExit(
                f"Exam session date {session_date} for {spec['name']} falls on "
                "a weekend or seeded holiday"
            )
    for subject_idx, subject_name in enumerate(spec["subjects"]):
        subject_id = subject_map[subject_name].subject_id
        session_date = spec["dates"][subject_idx]
        for class_idx, class_name in enumerate(spec["classes"]):
            cls = ctx["classes"][class_name]
            session = (
                db.query(ExaminationSession)
                .filter(
                    ExaminationSession.exam_id == exam.exam_id,
                    ExaminationSession.class_id == cls.class_id,
                    ExaminationSession.subject_id == subject_id,
                    ExaminationSession.status != "cancelled",
                )
                .first()
            )
            if session is None:
                max_marks = MAX_MARKS_CYCLE[
                    (class_idx * 3 + subject_idx + EXAM_SPECS.index(spec)) % len(MAX_MARKS_CYCLE)
                ]
                session, _warnings = academics_repo.create_session(
                    db, exam, ctx["admin_id"], {
                        "class_id": cls.class_id,
                        "subject_id": subject_id,
                        "date": session_date,
                        "start_time": time(9, 0),
                        "end_time": time(11, 0),
                        "venue": f"Room {class_name}",
                        "max_marks": max_marks,
                        "reason": "SEED fixture session backfill",
                    },
                )
                created += 1
            else:
                existing += 1
            # Past sessions get the completed schedule status; future remain scheduled.
            if session.status == "scheduled" and session_date <= date.today():
                academics_repo.complete_session(db, exam, session, ctx["admin_id"])
                session = db.query(ExaminationSession).filter(
                    ExaminationSession.session_id == session.session_id
                ).one()
    if created:
        summary.created_note(f"ExaminationSession rows for {spec['name']}: {created}")
    if existing:
        summary.existing_note(f"ExaminationSession rows for {spec['name']}: {existing}")
    return (
        db.query(ExaminationSession)
        .filter(
            ExaminationSession.exam_id == exam.exam_id,
            ExaminationSession.status != "cancelled",
        )
        .order_by(ExaminationSession.session_id)
        .all()
    )


def _publish_exam_if_needed(
    db: Session, exam: Examination, spec: dict, summary: Summary
) -> None:
    if spec["status"] == "published":
        if exam.status == "draft":
            academics_repo.publish_examination(db, exam)
            summary.created_note(f"Published examination {spec['name']!r}")
        elif exam.status == "published":
            summary.existing_note(f"Published examination {spec['name']!r}")
        else:
            raise SystemExit(
                f"Examination {spec['name']!r} has unexpected status {exam.status!r}"
            )
    elif exam.status != "draft":
        raise SystemExit(
            f"Draft examination {spec['name']!r} has unexpected status {exam.status!r}"
        )


def _assigned_staff_for_session(
    db: Session, exam: Examination, session: ExaminationSession
) -> list[int]:
    rows = (
        db.query(TeacherClassSubject)
        .filter(
            TeacherClassSubject.class_id == session.class_id,
            TeacherClassSubject.subject_id == session.subject_id,
            TeacherClassSubject.is_active.is_(True),
        )
        .order_by(TeacherClassSubject.staff_id)
        .all()
    )
    staff_ids: list[int] = []
    for row in rows:
        if marks_repo.teacher_assigned(
            db,
            row.staff_id,
            session.class_id,
            session.subject_id,
            academic_year_id=exam.year_id,
            on_date=session.date,
        ):
            staff_ids.append(row.staff_id)
    return sorted(set(staff_ids))


def _mark_payload(
    session: ExaminationSession,
    student_id: int,
    class_idx: int,
    subject_idx: int,
    exam_idx: int,
) -> dict:
    marker = (student_id * 7 + session.session_id * 13) % 37
    if marker == 0:
        return {"assessment_status": "absent"}
    if (student_id * 11 + session.session_id * 17) % 73 == 0:
        return {"assessment_status": "exempt"}
    pct = MARKS_PER_PERCENTAGE_CYCLE[
        (student_id + class_idx * 2 + subject_idx * 3 + exam_idx * 5)
        % len(MARKS_PER_PERCENTAGE_CYCLE)
    ]
    score = min(session.max_marks, max(0, (session.max_marks * pct + 50) // 100))
    return {"assessment_status": "present", "score": score}


def _ensure_mark_workflow(db: Session, session: ExaminationSession, target: str) -> None:
    statuses = {
        row[0]
        for row in db.query(Mark.workflow_status)
        .filter(Mark.examination_session_id == session.session_id)
        .all()
    }
    if target in ("submitted", "published") and "draft" in statuses:
        marks_repo.submit_session_marks(db, session)
        statuses.discard("draft")
        statuses.add("submitted")
    if target == "published" and "submitted" in statuses:
        marks_repo.publish_session_marks(db, session)
        statuses.discard("submitted")
        statuses.add("published")


def _seed_marks(db: Session, ctx: dict, summary: Summary) -> dict[str, Examination]:
    school_id = ctx["school_id"]
    admin_id = ctx["admin_id"]
    exams: dict[str, Examination] = {}

    for spec_idx, spec in enumerate(EXAM_SPECS):
        exam = _ensure_exam(db, ctx, spec, summary)
        exams[spec["key"]] = exam
        sessions = _ensure_exam_sessions(db, ctx, spec, exam, summary)
        _publish_exam_if_needed(db, exam, spec, summary)

        session_lookup = {
            (s.class_id, s.subject_id): s for s in sessions
        }
        lifecycle = spec["lifecycle"]
        created_marks = 0
        existing_sessions = 0
        for subject_idx, subject_name in enumerate(spec["subjects"]):
            subject_id = ctx["core_subjects"][subject_name].subject_id
            for class_idx, class_name in enumerate(spec["classes"]):
                cls = ctx["classes"][class_name]
                session = session_lookup.get((cls.class_id, subject_id))
                if session is None:
                    raise SystemExit(
                        f"Missing session for {spec['name']} {class_name} {subject_name}"
                    )
                if lifecycle == "none":
                    continue

                target = "draft"
                partial_count: int | None = None
                partial_ratio: tuple[int, int] | None = None
                if lifecycle == "published":
                    target = "published"
                elif lifecycle == "mixed_submitted":
                    partial = spec.get("partial_draft")
                    if partial and partial[0] == class_name and partial[1] == subject_name:
                        target = "draft"
                        partial_count = partial[2]
                    else:
                        target = "submitted"
                elif lifecycle == "draft_partial":
                    target = "draft"
                    partial_ratio = spec.get("partial_ratio", (3, 5))
                else:
                    raise SystemExit(f"Unknown exam lifecycle: {lifecycle!r}")

                existing_count = (
                    db.query(Mark.mark_id)
                    .filter(Mark.examination_session_id == session.session_id)
                    .count()
                )
                if existing_count:
                    _ensure_mark_workflow(db, session, target)
                    existing_sessions += 1
                    continue

                roster = _roster_for_year_class(ctx, spec["year"], cls.class_id)
                if partial_count is not None:
                    roster = roster[:max(1, min(len(roster), partial_count))]
                elif partial_ratio is not None:
                    num, den = partial_ratio
                    roster = roster[:max(1, len(roster) * num // den)]

                assigned_staff = _assigned_staff_for_session(db, exam, session)
                if not assigned_staff:
                    raise SystemExit(
                        f"No TeacherClassSubject assignment for session {session.session_id} "
                        f"({spec['name']} {class_name} {subject_name})"
                    )
                assigned_staff_id = assigned_staff[0]
                assigned_user_id = ctx["teacher_users"].get(assigned_staff_id, admin_id)
                term = marks_repo.default_term_for_exam(db, exam) or exam.name

                mark_rows: list[Mark] = []
                for student_id in roster:
                    if ctx["enrolment_class_map"].get(exam.year_id, {}).get(student_id) != cls.class_id:
                        raise SystemExit(
                            f"Enrollment class mismatch for exam={spec['name']} "
                            f"class={class_name} student={student_id}"
                        )
                    if not marks_repo.student_enrolled_for_session(
                        db, student_id, subject_id, exam.year_id
                    ):
                        raise SystemExit(
                            f"Student {student_id} is not enrolled in subject {subject_name} "
                            f"for year {spec['year']}"
                        )
                    payload = _mark_payload(
                        session, student_id, class_idx, subject_idx, spec_idx
                    )
                    # Repository payload validator: score range, payload coherence,
                    # grade/assessment rules.
                    cols = marks_repo.validate_session_payload(db, session, exam, payload)
                    mark_rows.append(Mark(
                        student_id=student_id,
                        subject_id=subject_id,
                        term=term,
                        examination_session_id=session.session_id,
                        workflow_status="draft",
                        is_withheld=False,
                        updated_by=assigned_staff_id,
                        updated_by_user=assigned_user_id,
                        **cols,
                    ))
                db.add_all(mark_rows)
                db.commit()
                created_marks += len(mark_rows)
                summary.add(f"marks_created_{spec['key']}", len(mark_rows))

                if target == "submitted":
                    marks_repo.submit_session_marks(db, session)
                elif target == "published":
                    marks_repo.submit_session_marks(db, session)
                    marks_repo.publish_session_marks(db, session)
        if created_marks:
            summary.created_note(f"Marks for {spec['name']}: {created_marks}")
        if existing_sessions:
            summary.existing_note(f"Mark sessions already populated for {spec['name']}: {existing_sessions}")

    _withhold_published_marks(db, ctx, exams["unit_test_2026"], summary)
    return exams


def _withhold_published_marks(
    db: Session, ctx: dict, unit_exam: Examination, summary: Summary
) -> None:
    school_id = ctx["school_id"]
    targets = [
        ("Class 3A", "Mathematics", "SEED withheld: pending fee clearance"),
        ("Class 3A", "English", "SEED withheld: result verification"),
    ]
    for class_name, subject_name, reason in targets:
        cls = ctx["classes"][class_name]
        subject_id = ctx["core_subjects"][subject_name].subject_id
        session = (
            db.query(ExaminationSession)
            .filter(
                ExaminationSession.exam_id == unit_exam.exam_id,
                ExaminationSession.class_id == cls.class_id,
                ExaminationSession.subject_id == subject_id,
                ExaminationSession.status != "cancelled",
            )
            .first()
        )
        if session is None:
            raise SystemExit(f"Unit Test 1 session missing for withholding: {class_name} {subject_name}")
        mark = (
            db.query(Mark)
            .filter(
                Mark.examination_session_id == session.session_id,
                Mark.workflow_status == "published",
                Mark.assessment_status == "present",
                Mark.score.is_not(None),
            )
            .order_by(Mark.student_id)
            .first()
        )
        if mark is None:
            raise SystemExit(f"No published present mark found for withholding: {class_name} {subject_name}")
        if mark.is_withheld:
            summary.existing_note(
                f"Withheld mark id={mark.mark_id} ({class_name} {subject_name})"
            )
            continue
        marks_repo.withhold_marks(db, [mark.mark_id], reason, ctx["admin_id"])
        summary.created_note(
            f"Withheld published mark id={mark.mark_id} ({class_name} {subject_name})"
        )


def _find_published_present_mark(
    db: Session, ctx: dict, unit_exam: Examination, fixture: dict
) -> tuple[ExaminationSession, Mark]:
    cls = ctx["classes"][fixture["class_name"]]
    subject_id = ctx["core_subjects"][fixture["subject"]].subject_id
    session = (
        db.query(ExaminationSession)
        .filter(
            ExaminationSession.exam_id == unit_exam.exam_id,
            ExaminationSession.class_id == cls.class_id,
            ExaminationSession.subject_id == subject_id,
            ExaminationSession.status != "cancelled",
        )
        .first()
    )
    if session is None:
        raise SystemExit(
            f"Unit Test 1 session not found for mark correction fixture "
            f"{fixture['class_name']} {fixture['subject']}"
        )
    mark = (
        db.query(Mark)
        .filter(
            Mark.examination_session_id == session.session_id,
            Mark.workflow_status == "published",
            Mark.assessment_status == "present",
            Mark.score.is_not(None),
            Mark.is_withheld.is_(False),
        )
        .order_by(Mark.student_id)
        .first()
    )
    if mark is None:
        raise SystemExit(
            f"No published present mark found for correction fixture "
            f"{fixture['class_name']} {fixture['subject']}"
        )
    return session, mark


def _adjusted_score(mark: Mark) -> int:
    max_marks = mark.max_marks or 100
    current = mark.score if mark.score is not None else 0
    if current >= max_marks:
        return max(0, current - 1)
    if current == 0:
        return 1
    return current + 1


def _seed_mark_corrections(
    db: Session, ctx: dict, unit_exam: Examination, summary: Summary
) -> None:
    school_id = ctx["school_id"]
    admin_id = ctx["admin_id"]
    for fixture in MARK_CORRECTION_FIXTURES:
        session, mark = _find_published_present_mark(db, ctx, unit_exam, fixture)
        reason = fixture["reason"]
        new_score = _adjusted_score(mark)

        if fixture["mode"] == "admin_direct":
            existing = (
                db.query(MarkCorrection)
                .filter(
                    MarkCorrection.mark_id == mark.mark_id,
                    MarkCorrection.reason == reason,
                )
                .first()
            )
            if existing is not None:
                summary.existing_note(
                    f"MarkCorrection direct id={existing.correction_id} mark={mark.mark_id}"
                )
                continue
            marks_repo.correct_mark(
                db, mark, {"assessment_status": "present", "score": new_score},
                reason, admin_id,
            )
            summary.created_note(f"MarkCorrection direct for mark id={mark.mark_id}")
            continue

        existing_request = (
            db.query(MarkCorrectionRequest)
            .filter(
                MarkCorrectionRequest.school_id == school_id,
                MarkCorrectionRequest.mark_id == mark.mark_id,
                MarkCorrectionRequest.reason == reason,
            )
            .order_by(MarkCorrectionRequest.request_id)
            .first()
        )
        decision = fixture.get("decision")
        if existing_request is not None:
            if decision is not None and existing_request.status == "pending":
                marks_repo.decide_mark_correction_request(
                    db,
                    school_id=school_id,
                    request_id=existing_request.request_id,
                    approve=decision,
                    user_id=admin_id,
                    decision_note=fixture.get("decision_note"),
                )
                db.commit()
                summary.created_note(
                    f"MarkCorrectionRequest #{existing_request.request_id} "
                    f"decided={existing_request.status}"
                )
            else:
                summary.existing_note(
                    f"MarkCorrectionRequest {fixture['key']} "
                    f"(id={existing_request.request_id}, status={existing_request.status})"
                )
            continue

        assigned_staff = _assigned_staff_for_session(db, unit_exam, session)
        logger_staff = [sid for sid in assigned_staff if sid in ctx["teacher_users"]]
        if not logger_staff:
            raise SystemExit(
                f"No assigned teacher with login for mark correction fixture "
                f"{fixture['class_name']} {fixture['subject']}"
            )
        staff_id = logger_staff[0]
        teacher_user_id = ctx["teacher_users"][staff_id]
        row = marks_repo.create_mark_correction_request(
            db,
            school_id=school_id,
            mark=mark,
            payload={"assessment_status": "present", "score": new_score},
            reason=reason,
            user_id=teacher_user_id,
            staff_id=staff_id,
        )
        db.commit()
        summary.created_note(
            f"MarkCorrectionRequest #{row.request_id} "
            f"({fixture['key']}, pending, mark={mark.mark_id})"
        )
        if decision is not None:
            marks_repo.decide_mark_correction_request(
                db,
                school_id=school_id,
                request_id=row.request_id,
                approve=decision,
                user_id=admin_id,
                decision_note=fixture.get("decision_note"),
            )
            db.commit()
            summary.created_note(
                f"MarkCorrectionRequest #{row.request_id} decided={row.status}"
            )


# ---------------------------------------------------------------------------
# Manifest ownership collection
# ---------------------------------------------------------------------------
_CHUNK_SIZE = 2000


def _chunks(values, size: int = _CHUNK_SIZE):
    for index in range(0, len(values), size):
        yield values[index:index + size]


def _collect_owned(db: Session, ctx: dict) -> dict:
    """Collect IDs owned by this fixture's exact namespace.

    Everything here is either uniquely prefixed/named by the fixture or
    attached to rows that are. Baseline rows (students 106-255, classes
    1A-10A, years 2026-27/2027-28, exams 5-8, scale 4, baseline TCS/CTA)
    never match.
    """
    school_id = ctx["school_id"]
    years = ctx["years"]
    year_hist = [years["2024-25"].year_id, years["2025-26"].year_id]
    current_year_id = years[YEAR_NAME_CURRENT].year_id
    year_all = year_hist + [current_year_id]
    classes = ctx["classes"]
    class_ids = [classes[name].class_id for name in ALL_CLASS_NAMES]
    class_1b_id = classes["Class 1B"].class_id
    subject_ids = [ctx["subjects"][name].subject_id for name in TERESA_SUBJECTS]
    synthetic_admissions = [
        synthetic_admission_no(i) for i in range(1, SYNTHETIC_COUNT + 1)
    ]

    ids: dict[str, list] = {}
    ids["academic_years"] = sorted(
        row[0]
        for row in db.query(AcademicYear.year_id)
        .filter(
            AcademicYear.school_id == school_id,
            AcademicYear.name.in_(YEAR_NAMES_CREATED),
        )
        .all()
    )
    ids["academic_periods"] = sorted(
        row[0]
        for row in db.query(AcademicPeriod.period_id)
        .filter(
            AcademicPeriod.year_id.in_(year_all),
            AcademicPeriod.name.in_(("Term 1", "Term 2")),
        )
        .all()
    )
    ids["holidays"] = sorted(
        row[0]
        for row in db.query(Holiday.holiday_id)
        .filter(
            Holiday.school_id == school_id,
            Holiday.holiday_date.in_(HOLIDAY_DATES),
        )
        .all()
    )
    ids["classes"] = sorted(
        row[0]
        for row in db.query(SchoolClass.class_id)
        .filter(SchoolClass.school_id == school_id, SchoolClass.name == "Class 1B")
        .all()
    )
    ids["students"] = sorted(
        row[0]
        for row in db.query(Student.student_id)
        .filter(
            Student.school_id == school_id,
            Student.admission_no.in_(synthetic_admissions),
        )
        .all()
    )
    ids["class_enrollments"] = sorted(
        row[0]
        for row in db.query(ClassEnrollment.enroll_id)
        .filter(
            ClassEnrollment.academic_year_id.in_(year_all),
            ClassEnrollment.remarks == FIXTURE_ENROLLMENT_REMARK,
        )
        .all()
    )
    fixture_student_ids = sorted(
        {
            row[0]
            for row in db.query(ClassEnrollment.student_id)
            .filter(
                ClassEnrollment.academic_year_id.in_(year_all),
                ClassEnrollment.remarks == FIXTURE_ENROLLMENT_REMARK,
            )
            .all()
        }
    )
    if fixture_student_ids:
        ids["student_subjects"] = sorted(
            row[0]
            for row in db.query(StudentSubject.id)
            .filter(
                StudentSubject.academic_year_id.in_(year_all),
                StudentSubject.student_id.in_(fixture_student_ids),
                StudentSubject.subject_id.in_(subject_ids),
            )
            .all()
        )
    else:
        ids["student_subjects"] = []
    ids["class_subjects"] = sorted(
        [row[0], row[1]]
        for row in db.query(ClassSubject.class_id, ClassSubject.subject_id)
        .filter(
            ClassSubject.class_id.in_(class_ids),
            ClassSubject.subject_id.in_(subject_ids),
        )
        .all()
    )
    ids["teacher_class_subjects"] = sorted(
        row[0]
        for row in db.query(TeacherClassSubject.id)
        .filter(
            TeacherClassSubject.class_id.in_(class_ids),
            or_(
                TeacherClassSubject.academic_year_id.in_(year_hist),
                and_(
                    TeacherClassSubject.academic_year_id == current_year_id,
                    TeacherClassSubject.class_id == class_1b_id,
                    TeacherClassSubject.staff_id.in_(list(range(45, 50))),
                ),
            ),
        )
        .all()
    )
    ids["class_teacher_assignments"] = sorted(
        row[0]
        for row in db.query(ClassTeacherAssignment.assignment_id)
        .filter(
            ClassTeacherAssignment.school_id == school_id,
            or_(
                ClassTeacherAssignment.academic_year_id.in_(year_hist),
                and_(
                    ClassTeacherAssignment.academic_year_id == current_year_id,
                    ClassTeacherAssignment.class_id == class_1b_id,
                    ClassTeacherAssignment.staff_id == 45,
                ),
            ),
        )
        .all()
    )
    scale_ids = sorted(
        row[0]
        for row in db.query(GradeScale.scale_id)
        .filter(
            GradeScale.school_id == school_id,
            GradeScale.name == GRADE_SCALE_NAME,
            GradeScale.version == 1,
        )
        .all()
    )
    ids["grade_scales"] = scale_ids
    ids["grade_levels"] = (
        sorted(
            row[0]
            for row in db.query(GradeLevel.level_id)
            .filter(GradeLevel.scale_id.in_(scale_ids))
            .all()
        )
        if scale_ids
        else []
    )
    exam_ids = sorted(
        row[0]
        for row in db.query(Examination.exam_id)
        .filter(
            Examination.school_id == school_id,
            Examination.name.in_(EXAM_NAMES),
        )
        .all()
    )
    ids["examinations"] = exam_ids
    session_ids = (
        sorted(
            row[0]
            for row in db.query(ExaminationSession.session_id)
            .filter(ExaminationSession.exam_id.in_(exam_ids))
            .all()
        )
        if exam_ids
        else []
    )
    ids["examination_sessions"] = session_ids
    mark_ids = (
        sorted(
            row[0]
            for row in db.query(Mark.mark_id)
            .filter(Mark.examination_session_id.in_(session_ids))
            .all()
        )
        if session_ids
        else []
    )
    ids["marks"] = mark_ids
    ids["mark_corrections"] = (
        sorted(
            row[0]
            for row in db.query(MarkCorrection.correction_id)
            .filter(MarkCorrection.mark_id.in_(mark_ids))
            .all()
        )
        if mark_ids
        else []
    )
    ids["mark_correction_requests"] = (
        sorted(
            row[0]
            for row in db.query(MarkCorrectionRequest.request_id)
            .filter(
                MarkCorrectionRequest.school_id == school_id,
                MarkCorrectionRequest.mark_id.in_(mark_ids),
            )
            .all()
        )
        if mark_ids
        else []
    )

    plan = attendance_plan()
    plan_keys = {
        (classes[item["class_name"]].class_id, item["date"]) for item in plan
    }
    att_session_ids: list[int] = []
    if plan:
        plan_min = min(item["date"] for item in plan)
        plan_max = max(item["date"] for item in plan)
        rows = (
            db.query(
                AttendanceSession.session_id,
                AttendanceSession.class_id,
                AttendanceSession.attendance_date,
            )
            .filter(
                AttendanceSession.school_id == school_id,
                AttendanceSession.scope_key == "class",
                AttendanceSession.class_id.in_(class_ids),
                AttendanceSession.attendance_date >= plan_min,
                AttendanceSession.attendance_date <= plan_max,
            )
            .all()
        )
        att_session_ids = sorted(
            row[0] for row in rows if (row[1], row[2]) in plan_keys
        )
    ids["attendance_sessions"] = att_session_ids
    if att_session_ids:
        ids["attendance"] = sorted(
            row[0]
            for row in db.query(Attendance.attendance_id)
            .filter(Attendance.session_id.in_(att_session_ids))
            .all()
        )
        ids["attendance_history"] = sorted(
            row[0]
            for row in db.query(AttendanceHistory.history_id)
            .join(
                Attendance,
                Attendance.attendance_id == AttendanceHistory.attendance_id,
            )
            .filter(
                Attendance.session_id.in_(att_session_ids),
                AttendanceHistory.school_id == school_id,
            )
            .all()
        )
        ids["attendance_correction_requests"] = sorted(
            row[0]
            for row in db.query(AttendanceCorrectionRequest.request_id)
            .join(
                Attendance,
                Attendance.attendance_id
                == AttendanceCorrectionRequest.attendance_id,
            )
            .filter(
                Attendance.session_id.in_(att_session_ids),
                AttendanceCorrectionRequest.school_id == school_id,
            )
            .all()
        )
    else:
        ids["attendance"] = []
        ids["attendance_history"] = []
        ids["attendance_correction_requests"] = []
    return ids


def _ownership_context(db: Session, school_id: int) -> dict:
    """Build the name-to-ID view needed to discover fixture-shaped rows read-only."""
    years_by_name = {
        row.name: row
        for row in db.query(AcademicYear)
        .filter(AcademicYear.school_id == school_id)
        .all()
    }
    classes_by_name = {
        row.name: row
        for row in db.query(SchoolClass)
        .filter(SchoolClass.school_id == school_id)
        .all()
    }
    subjects_by_name = {
        row.name: row
        for row in db.query(Subject)
        .filter(Subject.school_id == school_id)
        .all()
    }
    return {
        "school_id": school_id,
        "years": {
            name: years_by_name.get(name, SimpleNamespace(year_id=-1))
            for name in (*YEAR_NAMES_CREATED, YEAR_NAME_CURRENT)
        },
        "classes": {
            name: classes_by_name.get(name, SimpleNamespace(class_id=-1))
            for name in (*ALL_CLASS_NAMES, "Class 1B")
        },
        "subjects": {
            name: subjects_by_name.get(name, SimpleNamespace(subject_id=-1))
            for name in TERESA_SUBJECTS
        },
    }


def _new_owned_ids(current: dict, baseline: dict) -> dict:
    result = {}
    for key, values in current.items():
        previous = {tuple(value) if isinstance(value, list) else value for value in baseline.get(key, [])}
        result[key] = sorted(
            value for value in values
            if (tuple(value) if isinstance(value, list) else value) not in previous
        )
    return result


def _refresh_manifest(
    db: Session, ctx: dict, manifest: dict, stage: str,
    baseline_ids: dict | None = None,
) -> tuple[Path, dict]:
    ids = _collect_owned(db, ctx)
    if baseline_ids is not None:
        ids = _new_owned_ids(ids, baseline_ids)
    manifest["ids"] = ids
    manifest["id_counts"] = {key: len(ids[key]) for key in ids}
    manifest["stage"] = stage
    manifest["updated_at"] = dt.datetime.now().replace(microsecond=0).isoformat()
    path = _write_manifest(manifest)
    return path, ids


# ---------------------------------------------------------------------------
# Dry-run reporting and top-level run
# ---------------------------------------------------------------------------
_TARGET_NAMESPACE_COUNTS = {
    "academic_years (seeded)": 2,
    "academic_periods": 6,
    "holidays": 15,
    "classes (Class 1B)": 1,
    "synthetic_students": 180,
    "class_enrollments": 840,
    "student_subjects": 6720,
    "class_subjects": 88,
    "teacher_class_subjects (fixture-owned)": 144,
    "class_teacher_assignments (fixture-owned)": 21,
    "grade_scales": 1,
    "grade_levels": 5,
    "examinations": 6,
    "examination_sessions": 172,
    "marks": 3896,
    "mark_corrections": 2,
    "mark_correction_requests": 3,
    "attendance_sessions": 1754,
    "attendance": 52488,
    "attendance_history": 52489,
    "attendance_correction_requests": 3,
}


def _current_namespace_counts(db: Session, school_id: int) -> dict[str, int]:
    years = {
        row[1]: row[0]
        for row in db.query(AcademicYear.year_id, AcademicYear.name)
        .filter(AcademicYear.school_id == school_id)
        .all()
    }
    hist = [years[name] for name in YEAR_NAMES_CREATED if name in years]
    year_all = hist + (
        [years[YEAR_NAME_CURRENT]] if YEAR_NAME_CURRENT in years else []
    )
    class_rows = (
        db.query(SchoolClass.class_id, SchoolClass.name)
        .filter(SchoolClass.school_id == school_id)
        .all()
    )
    class_by_name = {row[1]: row[0] for row in class_rows}
    class_1b_ids = [class_by_name["Class 1B"]] if "Class 1B" in class_by_name else []
    plan_class_ids = [
        class_by_name[name] for name in ALL_CLASS_NAMES if name in class_by_name
    ]
    subject_ids = [
        row[0]
        for row in db.query(Subject.subject_id)
        .filter(
            Subject.school_id == school_id,
            Subject.name.in_(TERESA_SUBJECTS),
        )
        .all()
    ]

    counts: dict[str, int] = {}
    counts["academic_years (seeded)"] = (
        db.query(AcademicYear)
        .filter(
            AcademicYear.school_id == school_id,
            AcademicYear.name.in_(YEAR_NAMES_CREATED),
        )
        .count()
    )
    counts["academic_periods"] = (
        db.query(AcademicPeriod)
        .filter(
            AcademicPeriod.year_id.in_(year_all),
            AcademicPeriod.name.in_(("Term 1", "Term 2")),
        )
        .count()
        if year_all
        else 0
    )
    counts["holidays"] = (
        db.query(Holiday)
        .filter(
            Holiday.school_id == school_id,
            Holiday.holiday_date.in_(HOLIDAY_DATES),
        )
        .count()
    )
    counts["classes (Class 1B)"] = len(class_1b_ids)
    counts["synthetic_students"] = (
        db.query(Student)
        .filter(
            Student.school_id == school_id,
            Student.admission_no.like(f"{SYNTHETIC_PREFIX}%"),
        )
        .count()
    )
    enrollment_filter = []
    if year_all:
        enrollment_filter = [
            ClassEnrollment.academic_year_id.in_(year_all),
            ClassEnrollment.remarks == FIXTURE_ENROLLMENT_REMARK,
        ]
        counts["class_enrollments"] = (
            db.query(ClassEnrollment).filter(*enrollment_filter).count()
        )
        fixture_students = sorted(
            {
                row[0]
                for row in db.query(ClassEnrollment.student_id)
                .filter(*enrollment_filter)
                .all()
            }
        )
    else:
        counts["class_enrollments"] = 0
        fixture_students = []
    counts["student_subjects"] = (
        db.query(StudentSubject)
        .filter(
            StudentSubject.academic_year_id.in_(year_all),
            StudentSubject.student_id.in_(fixture_students),
            StudentSubject.subject_id.in_(subject_ids),
        )
        .count()
        if year_all and fixture_students and subject_ids
        else 0
    )
    counts["class_subjects"] = (
        db.query(ClassSubject)
        .filter(
            ClassSubject.class_id.in_(plan_class_ids),
            ClassSubject.subject_id.in_(subject_ids),
        )
        .count()
        if plan_class_ids and subject_ids
        else 0
    )
    current_id = years.get(YEAR_NAME_CURRENT)
    tcs_ok = bool(plan_class_ids) and (
        bool(hist) or (current_id is not None and bool(class_1b_ids))
    )
    if tcs_ok:
        tcs_clauses = []
        if hist:
            tcs_clauses.append(TeacherClassSubject.academic_year_id.in_(hist))
        if current_id is not None and class_1b_ids:
            tcs_clauses.append(
                and_(
                    TeacherClassSubject.academic_year_id == current_id,
                    TeacherClassSubject.class_id.in_(class_1b_ids),
                    TeacherClassSubject.staff_id.in_(list(range(45, 50))),
                )
            )
        counts["teacher_class_subjects (fixture-owned)"] = (
            db.query(TeacherClassSubject)
            .filter(
                TeacherClassSubject.class_id.in_(plan_class_ids),
                or_(*tcs_clauses),
            )
            .count()
        )
        cta_clauses = []
        if hist:
            cta_clauses.append(
                ClassTeacherAssignment.academic_year_id.in_(hist)
            )
        if current_id is not None and class_1b_ids:
            cta_clauses.append(
                and_(
                    ClassTeacherAssignment.academic_year_id == current_id,
                    ClassTeacherAssignment.class_id.in_(class_1b_ids),
                    ClassTeacherAssignment.staff_id == 45,
                )
            )
        counts["class_teacher_assignments (fixture-owned)"] = (
            db.query(ClassTeacherAssignment)
            .filter(
                ClassTeacherAssignment.school_id == school_id,
                or_(*cta_clauses),
            )
            .count()
        )
    else:
        counts["teacher_class_subjects (fixture-owned)"] = 0
        counts["class_teacher_assignments (fixture-owned)"] = 0
    scale_ids = [
        row[0]
        for row in db.query(GradeScale.scale_id)
        .filter(
            GradeScale.school_id == school_id,
            GradeScale.name == GRADE_SCALE_NAME,
            GradeScale.version == 1,
        )
        .all()
    ]
    counts["grade_scales"] = len(scale_ids)
    counts["grade_levels"] = (
        db.query(GradeLevel)
        .filter(GradeLevel.scale_id.in_(scale_ids))
        .count()
        if scale_ids
        else 0
    )
    exam_ids = [
        row[0]
        for row in db.query(Examination.exam_id)
        .filter(
            Examination.school_id == school_id,
            Examination.name.in_(EXAM_NAMES),
        )
        .all()
    ]
    counts["examinations"] = len(exam_ids)
    session_ids = (
        [
            row[0]
            for row in db.query(ExaminationSession.session_id)
            .filter(ExaminationSession.exam_id.in_(exam_ids))
            .all()
        ]
        if exam_ids
        else []
    )
    counts["examination_sessions"] = len(session_ids)
    mark_ids = (
        [
            row[0]
            for row in db.query(Mark.mark_id)
            .filter(Mark.examination_session_id.in_(session_ids))
            .all()
        ]
        if session_ids
        else []
    )
    counts["marks"] = len(mark_ids)
    counts["mark_corrections"] = (
        db.query(MarkCorrection)
        .filter(MarkCorrection.mark_id.in_(mark_ids))
        .count()
        if mark_ids
        else 0
    )
    counts["mark_correction_requests"] = (
        db.query(MarkCorrectionRequest)
        .filter(
            MarkCorrectionRequest.school_id == school_id,
            MarkCorrectionRequest.mark_id.in_(mark_ids),
        )
        .count()
        if mark_ids
        else 0
    )
    plan = attendance_plan()
    plan_keys_by_class = defaultdict(set)
    for item in plan:
        cid = class_by_name.get(item["class_name"])
        if cid is not None:
            plan_keys_by_class[cid].add(item["date"])
    if plan:
        plan_min = min(item["date"] for item in plan)
        plan_max = max(item["date"] for item in plan)
        att_rows = (
            db.query(
                AttendanceSession.session_id,
                AttendanceSession.class_id,
                AttendanceSession.attendance_date,
            )
            .filter(
                AttendanceSession.school_id == school_id,
                AttendanceSession.scope_key == "class",
                AttendanceSession.class_id.in_(plan_class_ids),
                AttendanceSession.attendance_date >= plan_min,
                AttendanceSession.attendance_date <= plan_max,
            )
            .all()
        )
        att_session_ids = sorted(
            row[0]
            for row in att_rows
            if row[2] in plan_keys_by_class.get(row[1], set())
        )
    else:
        att_session_ids = []
    counts["attendance_sessions"] = len(att_session_ids)
    if att_session_ids:
        att_ids = [
            row[0]
            for row in db.query(Attendance.attendance_id)
            .filter(Attendance.session_id.in_(att_session_ids))
            .all()
        ]
        counts["attendance"] = len(att_ids)
        counts["attendance_history"] = (
            db.query(AttendanceHistory)
            .join(
                Attendance,
                Attendance.attendance_id == AttendanceHistory.attendance_id,
            )
            .filter(
                Attendance.session_id.in_(att_session_ids),
                AttendanceHistory.school_id == school_id,
            )
            .count()
        )
        counts["attendance_correction_requests"] = (
            db.query(AttendanceCorrectionRequest)
            .join(
                Attendance,
                Attendance.attendance_id
                == AttendanceCorrectionRequest.attendance_id,
            )
            .filter(
                Attendance.session_id.in_(att_session_ids),
                AttendanceCorrectionRequest.school_id == school_id,
            )
            .count()
        )
    else:
        counts["attendance"] = 0
        counts["attendance_history"] = 0
        counts["attendance_correction_requests"] = 0
    return counts


def _print_dry_run(db: Session, school: School) -> None:
    school_id = school.school_id
    print(f"Attendance/Marks fixture DRY RUN for {school.name!r} (school_id={school_id})")
    print("No database writes and no manifest will be made.\n")
    counts = _current_namespace_counts(db, school_id)
    print(f"{'namespace':<44} {'current':>8} {'target':>8} {'to create':>10}")
    print("-" * 74)
    for label, target in _TARGET_NAMESPACE_COUNTS.items():
        current = counts.get(label, 0)
        delta = max(0, target - current)
        print(f"{label:<44} {current:>8} {target:>8} {delta:>10}")
    print("\nPlanned attendance windows:")
    for year_name, (start, end) in ATTENDANCE_WINDOWS.items():
        window_end = min(end, date.today())
        days = _working_days(start, window_end)
        if year_name == YEAR_NAME_CURRENT:
            print(
                f"  {year_name}: {start}..{window_end} -> {len(days)} working days "
                "across 11 classes, final day 3/5 draft"
            )
        else:
            kept = [d for i, d in enumerate(days) if i % OMIT_EVERY_NTH_HISTORICAL != 0]
            print(
                f"  {year_name}: {start}..{window_end} -> {len(kept)} of "
                f"{len(days)} working days across "
                f"{8 if year_name == '2024-25' else 9} classes"
            )
    print("\nPlanned examinations:")
    for spec in EXAM_SPECS:
        classes_n = len(spec["classes"])
        subjects_n = len(spec["subjects"])
        print(
            f"  {spec['name']!r}: {spec['status']} {spec['year']} "
            f"{spec['type']} {classes_n}x{subjects_n}="
            f"{classes_n * subjects_n} sessions, dates {spec['dates'][0]}..{spec['dates'][-1]}"
        )
    print("\nBaseline snapshot:")
    classes_total = (
        db.query(SchoolClass)
        .filter(SchoolClass.school_id == school_id, SchoolClass.is_active.is_(True))
        .count()
    )
    students_total = (
        db.query(Student)
        .filter(Student.school_id == school_id, Student.is_active.is_(True))
        .count()
    )
    exams_baseline = (
        db.query(Examination)
        .filter(
            Examination.school_id == school_id,
            Examination.name.notin_(EXAM_NAMES),
        )
        .count()
    )
    print(
        f"  active classes={classes_total} active students={students_total} "
        f"existing examinations={exams_baseline}"
    )
    print("Dry run only; nothing was written.")


def run(
    dry_run: bool = False,
    school_name: str = SCHOOL_NAME,
    database_url: str | None = None,
) -> None:
    db, engine = _make_session(database_url)
    try:
        school = _resolve_school(db, school_name)
        if dry_run:
            _print_dry_run(db, school)
            return

        run_id = _new_run_id()
        manifest: dict = {
            "run_id": run_id,
            "school_id": school.school_id,
            "school_name": school.name,
            "started_at": dt.datetime.now().replace(microsecond=0).isoformat(),
            "status": "in_progress",
            "stage": "starting",
        }
        print(f"Attendance/Marks fixture run: {run_id}")
        summary = Summary()
        ctx = None
        baseline_ctx = _ownership_context(db, school.school_id)
        baseline_ids = _collect_owned(db, baseline_ctx)
        manifest["baseline_ids"] = baseline_ids
        _write_manifest(manifest)
        path: Path | None = None
        try:
            ctx = _seed_prerequisites(db, school, summary)
            path, ids = _refresh_manifest(db, ctx, manifest, "prerequisites", baseline_ids)
            print(f"  checkpoint prerequisites: {manifest['id_counts']} -> {path}", flush=True)

            ctx["created_attendance_ids"] = _seed_attendance(db, ctx, summary)
            path, ids = _refresh_manifest(db, ctx, manifest, "attendance", baseline_ids)
            print(
                "  checkpoint attendance: "
                f"sessions={len(ids['attendance_sessions'])} rows={len(ids['attendance'])} "
                f"history={len(ids['attendance_history'])}",
                flush=True,
            )

            _seed_attendance_corrections(db, ctx, summary)
            exams = _seed_marks(db, ctx, summary)
            _seed_mark_corrections(db, ctx, exams["unit_test_2026"], summary)

            path, ids = _refresh_manifest(db, ctx, manifest, "complete", baseline_ids)
            manifest["status"] = "seeded"
            manifest["finished_at"] = dt.datetime.now().replace(microsecond=0).isoformat()
            manifest["summary_counts"] = summary.counts
            path = _write_manifest(manifest)
        except BaseException:
            db.rollback()
            try:
                failure_ctx = ctx or _ownership_context(db, school.school_id)
                _refresh_manifest(db, failure_ctx, manifest, "failed", baseline_ids)
                manifest["status"] = "failed"
                manifest["failed_at"] = dt.datetime.now().replace(microsecond=0).isoformat()
                _write_manifest(manifest)
            except Exception:
                pass
            raise

        summary.print()
        print(f"\nFixture run complete: {run_id}")
        print(f"Manifest: {path}")
        print("Owned rows: " + ", ".join(f"{k}={len(ids[k])}" for k in sorted(ids)))
        print(
            f"\nVerify:  python -m seed.run attendance-marks --school {school.name!r} --verify"
        )
        print(f"Cleanup: python -m seed.run attendance-marks --cleanup {run_id}")
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------
class _Verifier:
    def __init__(self) -> None:
        self._sections: dict[str, list[tuple[bool, str, str]]] = {}
        self._section = "General"

    def section(self, title: str) -> None:
        self._section = title
        self._sections.setdefault(title, [])

    def check(self, label: str, ok: bool, detail: str = "") -> None:
        self._sections.setdefault(self._section, []).append(
            (bool(ok), label, str(detail))
        )

    @property
    def failures(self) -> int:
        return sum(
            1
            for rows in self._sections.values()
            for ok, _, _ in rows
            if not ok
        )

    def report(self) -> int:
        print("\nAttendance/Marks fixture verification report")
        print("=" * 84)
        total = 0
        for title, rows in self._sections.items():
            failed = sum(1 for ok, _, _ in rows if not ok)
            total += len(rows)
            status = "PASS" if failed == 0 else "FAIL"
            print(f"\n[{title}] {status} ({len(rows) - failed}/{len(rows)} checks)")
            for ok, label, detail in rows:
                line = f"  {'PASS' if ok else 'FAIL'}  {label}"
                if detail:
                    line += f" — {detail}"
                print(line)
        print("\n" + "=" * 84)
        print(
            f"Total checks: {total}, passed: {total - self.failures}, "
            f"failed: {self.failures}"
        )
        return self.failures


def verify(database_url: str | None = None) -> None:
    db, engine = _make_session(database_url)
    try:
        school = _resolve_school(db, SCHOOL_NAME)
        school_id = school.school_id
        today = date.today()
        admin_id = _resolve_admin(db, school_id).user_id
        v = _Verifier()

        # ---- A. school + preserved baseline --------------------------------
        v.section("School and preserved baseline")
        v.check(
            "school identity (Teresa convent School, school_id=4)",
            school.school_id == TARGET_SCHOOL_ID and school.name == SCHOOL_NAME,
            f"id={school.school_id} name={school.name!r}",
        )
        all_classes = (
            db.query(SchoolClass)
            .filter(SchoolClass.school_id == school_id)
            .order_by(SchoolClass.class_id)
            .all()
        )
        class_by_name = {c.name: c for c in all_classes}
        active_class_names = sorted(c.name for c in all_classes if c.is_active)
        v.check(
            "11 active classes (Class 1A-10A + Class 1B)",
            active_class_names == sorted(ALL_CLASS_NAMES),
            f"active={len(active_class_names)}",
        )
        baseline_class_bad = []
        for name in CLASS_NAMES_A:
            c = class_by_name.get(name)
            want_staff = class_teacher_staff_for(name)
            if (
                c is None
                or not c.is_active
                or c.class_teacher_staff_id != want_staff
            ):
                baseline_class_bad.append(name)
        v.check(
            "baseline Class 1A-10A and class teachers 35-44 preserved",
            not baseline_class_bad,
            f"bad={baseline_class_bad}",
        )
        c1b = class_by_name.get("Class 1B")
        v.check(
            "Class 1B active with class teacher staff_id=45",
            c1b is not None
            and c1b.is_active
            and c1b.class_teacher_staff_id == 45,
            f"class_id={getattr(c1b, 'class_id', None)}",
        )

        all_students = (
            db.query(Student)
            .filter(Student.school_id == school_id)
            .order_by(Student.student_id)
            .all()
        )
        active_students = [s for s in all_students if s.is_active]
        synthetic_students = [
            s
            for s in active_students
            if s.admission_no.startswith(SYNTHETIC_PREFIX)
        ]
        baseline_students = [
            s
            for s in active_students
            if not s.admission_no.startswith(SYNTHETIC_PREFIX)
        ]
        v.check(
            "150 baseline students preserved active",
            len(baseline_students) == 150,
            f"baseline={len(baseline_students)}",
        )
        expected_admissions = {
            synthetic_admission_no(i) for i in range(1, SYNTHETIC_COUNT + 1)
        }
        synthetic_admissions = {s.admission_no for s in synthetic_students}
        v.check(
            "180 synthetic students TCSS26-001..TCSS26-180 active",
            len(synthetic_students) == 180
            and synthetic_admissions == expected_admissions,
            f"synthetic={len(synthetic_students)}",
        )
        active_by_class = Counter(s.class_id for s in active_students)
        class_counts_ok = all(
            active_by_class.get(class_by_name[name].class_id, 0) == 30
            for name in ALL_CLASS_NAMES
        )
        v.check(
            "30 active students in each of 11 classes (330 total)",
            class_counts_ok and len(active_students) == 330,
            f"active={len(active_students)}",
        )

        existing_exam_names = {
            5: "Class Test Math",
            6: "Quarterly English",
            7: "Half Yearly Science",
            8: "Annual Exam",
        }
        existing_exam_rows = (
            db.query(Examination)
            .filter(Examination.exam_id.in_(list(existing_exam_names)))
            .all()
        )
        existing_exam_map = {e.exam_id: e for e in existing_exam_rows}
        existing_exams_ok = (
            set(existing_exam_map) == set(existing_exam_names)
            and all(
                existing_exam_map[eid].name == name
                and existing_exam_map[eid].status == "draft"
                for eid, name in existing_exam_names.items()
            )
        )
        existing_exam_sessions = (
            db.query(ExaminationSession)
            .filter(ExaminationSession.exam_id.in_(list(existing_exam_names)))
            .count()
        )
        v.check(
            "existing draft examinations 5-8 preserved untouched",
            existing_exams_ok and existing_exam_sessions == 0,
            f"found={len(existing_exam_rows)} sessions={existing_exam_sessions}",
        )
        scale4 = (
            db.query(GradeScale)
            .filter(GradeScale.scale_id == 4, GradeScale.school_id == school_id)
            .first()
        )
        levels4 = (
            db.query(GradeLevel).filter(GradeLevel.scale_id == 4).all()
            if scale4 is not None
            else []
        )
        v.check(
            "existing active grade scale 4 + 7 levels preserved",
            scale4 is not None
            and scale4.is_active
            and scale4.name == "Standard Grade Scale 2026-27"
            and len(levels4) == 7,
            f"levels={len(levels4)}",
        )

        year_by_name = {
            y.name: y
            for y in db.query(AcademicYear)
            .filter(AcademicYear.school_id == school_id)
            .all()
        }
        required_years = ["2024-25", "2025-26", "2026-27", "2027-28"]
        missing_years = [n for n in required_years if n not in year_by_name]
        v.check(
            "required academic years exist (2024-25, 2025-26, 2026-27, 2027-28)",
            not missing_years,
            f"missing={missing_years}",
        )
        subject_rows = (
            db.query(Subject).filter(Subject.school_id == school_id).all()
        )
        subject_by_name = {s.name: s for s in subject_rows}
        missing_subjects = [n for n in TERESA_SUBJECTS if n not in subject_by_name]
        v.check(
            "8 baseline Teresa subjects preserved",
            not missing_subjects,
            f"missing={missing_subjects}",
        )
        if missing_years or c1b is None or missing_subjects or scale4 is None:
            v.report()
            raise SystemExit(1)

        years_hist = [year_by_name["2024-25"].year_id, year_by_name["2025-26"].year_id]
        year_current_id = year_by_name[YEAR_NAME_CURRENT].year_id
        years_all = years_hist + [year_current_id]
        current_year = year_by_name[YEAR_NAME_CURRENT]
        active_tcs = (
            db.query(TeacherClassSubject)
            .join(SchoolClass, SchoolClass.class_id == TeacherClassSubject.class_id)
            .filter(SchoolClass.school_id == school_id)
            .all()
        )
        baseline_tcs = [
            r for r in active_tcs if r.academic_year_id == year_current_id and r.valid_from is None
        ]
        baseline_cta_rows = (
            db.query(ClassTeacherAssignment)
            .filter(
                ClassTeacherAssignment.school_id == school_id,
                ClassTeacherAssignment.academic_year_id == year_current_id,
                ClassTeacherAssignment.valid_from.is_(None),
            )
            .all()
        )
        class_name_by_id = {c.class_id: c.name for c in all_classes}
        baseline_cta_map = {
            class_name_by_id.get(r.class_id): r.staff_id for r in baseline_cta_rows
        }
        baseline_cta_expected = {
            name: class_teacher_staff_for(name) for name in CLASS_NAMES_A
        }
        v.check(
            "baseline year-4 TeacherClassSubject rows (104) preserved",
            len(baseline_tcs) == 104,
            f"count={len(baseline_tcs)}",
        )
        v.check(
            "baseline year-4 ClassTeacherAssignment primary rows (10) preserved",
            len(baseline_cta_rows) == 10 and baseline_cta_map == baseline_cta_expected,
            f"count={len(baseline_cta_rows)}",
        )

        # ---- B. prerequisites --------------------------------------------
        v.section("Prerequisites (years, periods, holidays, enrollment, staff)")
        year_specs_check = {
            "2024-25": (date(2024, 4, 1), date(2025, 3, 31), False),
            "2025-26": (date(2025, 4, 1), date(2026, 3, 31), False),
            "2026-27": (date(2026, 4, 1), date(2027, 3, 31), True),
            "2027-28": (date(2027, 4, 1), date(2028, 3, 31), False),
        }
        years_ok = True
        years_detail = []
        for name, (start, end, active) in year_specs_check.items():
            y = year_by_name.get(name)
            if y is None or y.start_date != start or y.end_date != end or bool(y.is_active) != active:
                years_ok = False
                years_detail.append(name)
        v.check(
            "academic years dates/active flags (2026-27 active, 2027-28 inactive)",
            years_ok,
            f"mismatch={years_detail}",
        )

        period_rows = (
            db.query(AcademicPeriod)
            .filter(AcademicPeriod.year_id.in_(years_all))
            .all()
        )
        period_by_id = {p.period_id: p.name for p in period_rows}
        period_map = {(p.year_id, p.name): p for p in period_rows}
        periods_ok = len(period_rows) == 6
        for name in ("2024-25", "2025-26", YEAR_NAME_CURRENT):
            y = year_by_name[name]
            t1 = period_map.get((y.year_id, "Term 1"))
            t2 = period_map.get((y.year_id, "Term 2"))
            if (
                t1 is None
                or t2 is None
                or t1.start_date != y.start_date
                or t1.end_date != date(y.start_date.year, 9, 30)
                or t2.start_date != date(y.start_date.year, 10, 1)
                or t2.end_date != y.end_date
            ):
                periods_ok = False
        v.check(
            "6 AcademicPeriod rows (Term 1 Apr-Sep / Term 2 Oct-Mar) for 3 years",
            periods_ok,
            f"rows={len(period_rows)}",
        )

        seeded_holidays = (
            db.query(Holiday)
            .filter(
                Holiday.school_id == school_id,
                Holiday.holiday_date.in_(HOLIDAY_DATES),
            )
            .all()
        )
        all_school_holidays = (
            db.query(Holiday).filter(Holiday.school_id == school_id).count()
        )
        v.check(
            "15 seeded holidays (5 per year) exact dates",
            len(seeded_holidays) == 15
            and {h.holiday_date for h in seeded_holidays} == HOLIDAY_DATES
            and all_school_holidays >= 15,
            f"seeded={len(seeded_holidays)} total={all_school_holidays}",
        )

        enroll_rows = (
            db.query(ClassEnrollment)
            .join(Student, Student.student_id == ClassEnrollment.student_id)
            .filter(
                Student.school_id == school_id,
                ClassEnrollment.academic_year_id.in_(years_all),
            )
            .all()
        )
        expected_enroll = set(
            _desired_enrollments(
                active_students, class_by_name, class_name_by_id, year_by_name
            )
        )
        actual_enroll = {
            (e.student_id, e.academic_year_id, e.class_id, e.status)
            for e in enroll_rows
        }
        enroll_status_counts = Counter(e.status for e in enroll_rows)
        year_enroll_counts = Counter(e.academic_year_id for e in enroll_rows)
        enroll_reason_counts = Counter(e.academic_year_id for e in enroll_rows if e.remarks == FIXTURE_ENROLLMENT_REMARK)
        v.check(
            "ClassEnrollment 840 exact student/year/class/status mapping",
            len(enroll_rows) == 840
            and actual_enroll == expected_enroll
            and all(e.remarks == FIXTURE_ENROLLMENT_REMARK for e in enroll_rows),
            f"rows={len(enroll_rows)} missing={len(expected_enroll - actual_enroll)} extra={len(actual_enroll - expected_enroll)}",
        )
        v.check(
            "ClassEnrollment per year/status (330 enrolled; 270 promoted; 240 promoted)",
            year_enroll_counts.get(year_current_id) == 330
            and year_enroll_counts.get(year_by_name["2025-26"].year_id) == 270
            and year_enroll_counts.get(year_by_name["2024-25"].year_id) == 240
            and enroll_status_counts.get("enrolled") == 330
            and enroll_status_counts.get("promoted") == 510
            and len(enroll_reason_counts) == 3,
            f"statuses={dict(enroll_status_counts)} years={dict(year_enroll_counts)}",
        )

        subject_ids_8 = [subject_by_name[n].subject_id for n in TERESA_SUBJECTS]
        class_ids_11 = [class_by_name[n].class_id for n in ALL_CLASS_NAMES]
        cs_rows = (
            db.query(ClassSubject)
            .join(SchoolClass, SchoolClass.class_id == ClassSubject.class_id)
            .filter(SchoolClass.school_id == school_id)
            .all()
        )
        expected_cs = {
            (class_ids_11[i], subject_ids_8[j])
            for i in range(len(class_ids_11))
            for j in range(len(subject_ids_8))
        }
        actual_cs = {(r.class_id, r.subject_id) for r in cs_rows}
        v.check(
            "ClassSubject offerings: 11 classes x 8 subjects = 88 exact",
            len(cs_rows) == 88 and actual_cs == expected_cs,
            f"rows={len(cs_rows)} missing={len(expected_cs - actual_cs)} extra={len(actual_cs - expected_cs)}",
        )

        ss_rows = (
            db.query(StudentSubject)
            .join(Student, Student.student_id == StudentSubject.student_id)
            .filter(
                Student.school_id == school_id,
                StudentSubject.academic_year_id.in_(years_all),
            )
            .all()
        )
        expected_ss = {
            (student_id, subject_id, year_id)
            for student_id, year_id, _class_id, _status in expected_enroll
            for subject_id in subject_ids_8
        }
        actual_ss = {
            (r.student_id, r.subject_id, r.academic_year_id) for r in ss_rows
        }
        ss_year_counts = Counter(r.academic_year_id for r in ss_rows)
        v.check(
            "StudentSubject 6,720 exact enrollment matrix (all state=enrolled)",
            len(ss_rows) == 6720
            and actual_ss == expected_ss
            and all(r.state == "enrolled" for r in ss_rows),
            f"rows={len(ss_rows)} missing={len(expected_ss - actual_ss)} extra={len(actual_ss - expected_ss)}",
        )
        v.check(
            "StudentSubject per year (2026-27 2640; 2025-26 2160; 2024-25 1920)",
            ss_year_counts.get(year_current_id) == 2640
            and ss_year_counts.get(year_by_name["2025-26"].year_id) == 2160
            and ss_year_counts.get(year_by_name["2024-25"].year_id) == 1920,
            f"years={dict(ss_year_counts)}",
        )

        expected_tcs_plans = _tcs_plan(class_by_name, subject_by_name, year_by_name)
        expected_tcs = {
            (
                p["staff_id"],
                p["class_id"],
                p["subject_id"],
                p["year_id"],
                p["valid_from"],
                p["valid_to"],
            )
            for p in expected_tcs_plans
        }
        fixture_tcs = [
            r
            for r in active_tcs
            if r.academic_year_id in years_hist
            or (
                r.academic_year_id == year_current_id
                and r.class_id == c1b.class_id
                and 45 <= r.staff_id <= 49
            )
        ]
        actual_tcs = {
            (
                r.staff_id,
                r.class_id,
                r.subject_id,
                r.academic_year_id,
                r.valid_from,
                r.valid_to,
            )
            for r in fixture_tcs
        }
        tcs_year_counts = Counter(r.academic_year_id for r in fixture_tcs)
        v.check(
            "TeacherClassSubject fixture rows 144 exact mapping (2024-25=64, 2025-26=72, 2026-27 Class1B=8)",
            len(fixture_tcs) == 144
            and actual_tcs == expected_tcs
            and all(r.is_active for r in fixture_tcs)
            and tcs_year_counts.get(year_by_name["2024-25"].year_id) == 64
            and tcs_year_counts.get(year_by_name["2025-26"].year_id) == 72
            and tcs_year_counts.get(year_current_id) == 8,
            f"rows={len(fixture_tcs)} missing={len(expected_tcs - actual_tcs)} extra={len(actual_tcs - expected_tcs)}",
        )

        expected_cta = set()
        for year_name in ("2024-25", "2025-26"):
            y = year_by_name[year_name]
            for name in CLASS_NAMES_A:
                expected_cta.add(
                    (
                        class_teacher_staff_for(name),
                        class_by_name[name].class_id,
                        y.year_id,
                        y.start_date,
                        y.end_date,
                    )
                )
        expected_cta.add(
            (
                45,
                c1b.class_id,
                current_year.year_id,
                current_year.start_date,
                current_year.end_date,
            )
        )
        all_cta_rows = (
            db.query(ClassTeacherAssignment)
            .filter(ClassTeacherAssignment.school_id == school_id)
            .all()
        )
        fixture_cta = [
            r
            for r in all_cta_rows
            if r.academic_year_id in years_hist
            or (
                r.academic_year_id == year_current_id
                and r.class_id == c1b.class_id
                and r.staff_id == 45
            )
        ]
        actual_cta = {
            (r.staff_id, r.class_id, r.academic_year_id, r.valid_from, r.valid_to)
            for r in fixture_cta
        }
        cta_year_counts = Counter(r.academic_year_id for r in fixture_cta)
        v.check(
            "ClassTeacherAssignment fixture rows 21 exact (2024-25=10, 2025-26=10, Class1B=1)",
            len(fixture_cta) == 21
            and actual_cta == expected_cta
            and all(
                r.responsibility_type == "primary" and r.is_active
                for r in fixture_cta
            )
            and cta_year_counts.get(year_by_name["2024-25"].year_id) == 10
            and cta_year_counts.get(year_by_name["2025-26"].year_id) == 10
            and cta_year_counts.get(year_current_id) == 1,
            f"rows={len(fixture_cta)} missing={len(expected_cta - actual_cta)} extra={len(actual_cta - expected_cta)}",
        )

        seed_scale = (
            db.query(GradeScale)
            .filter(
                GradeScale.school_id == school_id,
                GradeScale.name == GRADE_SCALE_NAME,
            )
            .first()
        )
        seed_levels = (
            db.query(GradeLevel)
            .filter(GradeLevel.scale_id == seed_scale.scale_id)
            .order_by(GradeLevel.rank)
            .all()
            if seed_scale is not None
            else []
        )
        expected_levels = sorted(
            [
                (label, rank, min_score, max_score, gp, passing)
                for label, rank, min_score, max_score, gp, passing in GRADE_LEVELS
            ],
            key=lambda row: row[1],
        )
        actual_levels = [
            (
                lv.label,
                lv.rank,
                lv.min_score,
                lv.max_score,
                lv.grade_point,
                lv.is_passing,
            )
            for lv in seed_levels
        ]
        v.check(
            "SEED Balanced Grade Scale version 1 inactive with 5 exact A-E bands",
            seed_scale is not None
            and seed_scale.version == 1
            and not seed_scale.is_active
            and seed_scale.description == GRADE_SCALE_DESCRIPTION
            and len(seed_levels) == 5
            and actual_levels == expected_levels,
            f"scale={getattr(seed_scale, 'scale_id', None)} levels={len(seed_levels)}",
        )
        if seed_scale is None:
            v.report()
            raise SystemExit(1)


        # ---- C. attendance ------------------------------------------------
        v.section("Attendance sessions, rows, history and corrections")
        att_plan = attendance_plan()
        plan_keys = {
            (class_by_name[item["class_name"]].class_id, item["date"])
            for item in att_plan
        }
        att_sessions = (
            db.query(AttendanceSession)
            .filter(
                AttendanceSession.school_id == school_id,
                AttendanceSession.scope_key == "class",
            )
            .all()
        )
        att_session_by_key = {
            (s.class_id, s.attendance_date): s for s in att_sessions
        }
        db_keys = set(att_session_by_key)
        v.check(
            "attendance sessions 1,754 exact (class,date) plan keys",
            len(att_sessions) == 1754
            and len(plan_keys) == 1754
            and db_keys == plan_keys,
            f"sessions={len(att_sessions)} missing={len(plan_keys - db_keys)} extra={len(db_keys - plan_keys)}",
        )
        att_status_counts = Counter(s.workflow_status for s in att_sessions)
        draft_att_sessions = [
            s for s in att_sessions if s.workflow_status == "draft"
        ]
        v.check(
            "attendance session statuses: 1,743 submitted, 11 draft on 2026-12-18",
            att_status_counts.get("submitted") == 1743
            and att_status_counts.get("draft") == 11
            and len(att_sessions) == 1754
            and all(s.attendance_date == date(2026, 12, 18) for s in draft_att_sessions),
            f"statuses={dict(att_status_counts)}",
        )
        att_session_ids = sorted(s.session_id for s in att_sessions)
        window_counts = {}
        for year_name, (start, end) in ATTENDANCE_WINDOWS.items():
            window_end = min(end, today)
            window_counts[year_name] = sum(
                1
                for s in att_sessions
                if start <= s.attendance_date <= window_end
            )
        v.check(
            "attendance sessions by year (2024-25=544, 2025-26=594, 2026-27=616)",
            window_counts.get("2024-25") == 544
            and window_counts.get("2025-26") == 594
            and window_counts.get("2026-27") == 616,
            f"counts={window_counts}",
        )
        v.check(
            "no attendance session dated in the future",
            all(s.attendance_date <= today for s in att_sessions),
            "",
        )

        att_students_join = db.query(Attendance).join(
            Student, Student.student_id == Attendance.student_id
        ).filter(Student.school_id == school_id)
        total_att = att_students_join.count()
        att_status_db = dict(
            db.query(Attendance.status, func.count(Attendance.attendance_id))
            .join(Student, Student.student_id == Attendance.student_id)
            .filter(Student.school_id == school_id)
            .group_by(Attendance.status)
            .all()
        )
        future_att = (
            db.query(func.count(Attendance.attendance_id))
            .join(Student, Student.student_id == Attendance.student_id)
            .filter(
                Student.school_id == school_id,
                Attendance.date > today,
            )
            .scalar()
            or 0
        )
        v.check(
            "52,488 attendance rows; only Present/Absent; no Unmarked row",
            total_att == 52488
            and set(att_status_db) <= {"Present", "Absent"}
            and att_status_db.get("Present", 0) > 0
            and att_status_db.get("Absent", 0) > 0,
            f"rows={total_att} statuses={att_status_db}",
        )
        v.check(
            "no attendance for future dates",
            future_att == 0,
            f"future_rows={future_att}",
        )
        att_wf_db = dict(
            db.query(Attendance.workflow_status, func.count(Attendance.attendance_id))
            .join(Student, Student.student_id == Attendance.student_id)
            .filter(Student.school_id == school_id)
            .group_by(Attendance.workflow_status)
            .all()
        )
        v.check(
            "attendance workflow: 198 draft, 52,289 submitted, 1 locked",
            att_wf_db.get("draft") == 198
            and att_wf_db.get("submitted") == 52289
            and att_wf_db.get("locked") == 1
            and sum(att_wf_db.values()) == 52488,
            f"statuses={att_wf_db}",
        )
        att_year_counts = {}
        for year_name, (start, end) in ATTENDANCE_WINDOWS.items():
            window_end = min(end, today)
            att_year_counts[year_name] = (
                db.query(func.count(Attendance.attendance_id))
                .join(Student, Student.student_id == Attendance.student_id)
                .filter(
                    Student.school_id == school_id,
                    Attendance.date >= start,
                    Attendance.date <= window_end,
                )
                .scalar()
                or 0
            )
        v.check(
            "attendance rows by year (2024-25=16,320, 2025-26=17,820, 2026-27=18,348)",
            att_year_counts.get("2024-25") == 16320
            and att_year_counts.get("2025-26") == 17820
            and att_year_counts.get("2026-27") == 18348,
            f"counts={att_year_counts}",
        )

        actual_row_counts = dict(
            db.query(Attendance.session_id, func.count(Attendance.attendance_id))
            .filter(Attendance.session_id.in_(att_session_ids))
            .group_by(Attendance.session_id)
            .all()
        )
        row_count_mismatch = []
        for s in att_sessions:
            expected_n = 18 if s.workflow_status == "draft" else 30
            if actual_row_counts.get(s.session_id, 0) != expected_n:
                row_count_mismatch.append(s.session_id)
        v.check(
            "attendance row counts per session exact (30 full / 18 draft final day)",
            not row_count_mismatch,
            f"mismatched_sessions={len(row_count_mismatch)}",
        )
        bad_class_rows = (
            db.query(func.count(Attendance.attendance_id))
            .join(
                AttendanceSession,
                AttendanceSession.session_id == Attendance.session_id,
            )
            .filter(Attendance.class_id != AttendanceSession.class_id)
            .scalar()
            or 0
        )
        v.check(
            "every attendance row class_id matches its session class",
            bad_class_rows == 0,
            f"bad={bad_class_rows}",
        )

        roster_by_year_class: dict[int, dict[int, list[int]]] = defaultdict(
            lambda: defaultdict(list)
        )
        admission_by_sid = {
            s.student_id: s.admission_no for s in active_students
        }
        for e in enroll_rows:
            roster_by_year_class[e.academic_year_id][e.class_id].append(
                e.student_id
            )
        for year_map in roster_by_year_class.values():
            for class_id, ids_list in year_map.items():
                ids_list.sort(key=lambda sid: admission_by_sid.get(sid, ""))

        expected_att = set()
        for item in att_plan:
            yid = year_by_name[item["year"]].year_id
            cid = class_by_name[item["class_name"]].class_id
            session_row = att_session_by_key.get((cid, item["date"]))
            if session_row is None:
                continue
            roster = roster_by_year_class[yid][cid]
            selected = roster
            if item["partial"] is not None:
                num, den = item["partial"]
                selected = roster[: max(1, len(roster) * num // den)]
            for sid in selected:
                status = (
                    "Absent"
                    if student_status_hash(sid, item["date"])
                    else "Present"
                )
                expected_att.add((session_row.session_id, sid, status))
        approved_att_status = {
            (int(sess_id), int(stu_id)): req_status
            for sess_id, stu_id, req_status in db.query(
                Attendance.session_id,
                Attendance.student_id,
                AttendanceCorrectionRequest.requested_status,
            )
            .join(
                Attendance,
                Attendance.attendance_id
                == AttendanceCorrectionRequest.attendance_id,
            )
            .filter(
                AttendanceCorrectionRequest.school_id == school_id,
                AttendanceCorrectionRequest.status == "approved",
                Attendance.session_id.in_(att_session_ids),
            )
            .all()
        }
        if approved_att_status:
            expected_att = {
                (
                    sess_id,
                    stu_id,
                    approved_att_status.get((sess_id, stu_id), status),
                )
                for sess_id, stu_id, status in expected_att
            }
        actual_att = {
            (int(row[0]), int(row[1]), row[2])
            for row in db.query(
                Attendance.session_id, Attendance.student_id, Attendance.status
            )
            .filter(Attendance.session_id.in_(att_session_ids))
            .all()
        }
        v.check(
            "attendance rows exact roster + deterministic Present/Absent statuses",
            len(expected_att) == 52488 and actual_att == expected_att,
            f"expected={len(expected_att)} actual={len(actual_att)} missing={len(expected_att - actual_att)} extra={len(actual_att - expected_att)}",
        )

        hist_join = (
            db.query(AttendanceHistory)
            .join(Attendance, Attendance.attendance_id == AttendanceHistory.attendance_id)
            .filter(Attendance.session_id.in_(att_session_ids))
        )
        total_hist = hist_join.count()
        initial_hist = (
            db.query(func.count(AttendanceHistory.history_id))
            .join(Attendance, Attendance.attendance_id == AttendanceHistory.attendance_id)
            .filter(
                Attendance.session_id.in_(att_session_ids),
                AttendanceHistory.reason == "draft saved",
                AttendanceHistory.old_status.is_(None),
            )
            .scalar()
            or 0
        )
        correction_hist = (
            db.query(AttendanceHistory)
            .join(Attendance, Attendance.attendance_id == AttendanceHistory.attendance_id)
            .filter(
                Attendance.session_id.in_(att_session_ids),
                AttendanceHistory.reason.like("correction approved:%"),
            )
            .all()
        )
        distinct_hist_att = (
            db.query(func.count(func.distinct(AttendanceHistory.attendance_id)))
            .join(Attendance, Attendance.attendance_id == AttendanceHistory.attendance_id)
            .filter(Attendance.session_id.in_(att_session_ids))
            .scalar()
            or 0
        )
        approved_fixture = next(
            f for f in ATTENDANCE_CORRECTION_FIXTURES if f["decision"] is True
        )
        corr_hist_ok = (
            len(correction_hist) == 1
            and correction_hist[0].old_status == approved_fixture["current_status"]
            and correction_hist[0].new_status == approved_fixture["requested_status"]
            and correction_hist[0].reason
            == f"correction approved: {approved_fixture['reason']}"
            and correction_hist[0].changed_by == admin_id
        )
        v.check(
            "attendance history 52,489 rows (52,488 initial draft saved + 1 approved correction)",
            total_hist == 52489
            and initial_hist == 52488
            and len(correction_hist) == 1
            and corr_hist_ok
            and distinct_hist_att == 52488,
            f"total={total_hist} initial={initial_hist} corrections={len(correction_hist)} distinct_attendance={distinct_hist_att}",
        )

        att_reqs = (
            db.query(AttendanceCorrectionRequest)
            .filter(AttendanceCorrectionRequest.school_id == school_id)
            .all()
        )
        v.check(
            "3 attendance correction requests (pending/approved/rejected)",
            len(att_reqs) == 3
            and Counter(r.status for r in att_reqs)
            == {"pending": 1, "approved": 1, "rejected": 1},
            f"statuses={dict(Counter(r.status for r in att_reqs))}",
        )
        for fixture in ATTENDANCE_CORRECTION_FIXTURES:
            rows = [r for r in att_reqs if r.reason == fixture["reason"]]
            if len(rows) != 1:
                v.check(
                    f"attendance correction {fixture['key']} exists uniquely",
                    False,
                    f"matches={len(rows)}",
                )
                continue
            req = rows[0]
            target = (
                db.query(Attendance)
                .filter(Attendance.attendance_id == req.attendance_id)
                .first()
            )
            expected_req_status = (
                "pending"
                if fixture["decision"] is None
                else ("approved" if fixture["decision"] else "rejected")
            )
            cls = class_by_name[fixture["class_name"]]
            staff_id = class_teacher_staff_for(fixture["class_name"])
            ok = (
                req.status == expected_req_status
                and req.requested_status == fixture["requested_status"]
                and req.requested_by_staff == staff_id
                and req.requested_by is not None
                and target is not None
                and target.class_id == cls.class_id
                and req.student_id == target.student_id
            )
            if fixture["decision"] is None:
                ok = (
                    ok
                    and req.decided_by is None
                    and req.decision_note is None
                    and target is not None
                    and target.status == fixture["current_status"]
                    and target.workflow_status == "submitted"
                )
            else:
                ok = (
                    ok
                    and req.decided_by == admin_id
                    and req.decision_note == fixture["decision_note"]
                )
                if fixture["decision"]:
                    ok = (
                        ok
                        and target is not None
                        and target.status == fixture["requested_status"]
                        and target.workflow_status == "locked"
                        and target.updated_by_user == admin_id
                    )
                else:
                    ok = (
                        ok
                        and target is not None
                        and target.status == fixture["current_status"]
                        and target.workflow_status == "submitted"
                    )
            v.check(
                f"attendance correction {fixture['key']} ({fixture['class_name']} {fixture['current_status']}->{fixture['requested_status']})",
                ok,
                f"request_id={req.request_id} status={req.status} target={None if target is None else (target.status, target.workflow_status)}",
            )
        locked_total = (
            db.query(func.count(Attendance.attendance_id))
            .join(Student, Student.student_id == Attendance.student_id)
            .filter(
                Student.school_id == school_id,
                Attendance.workflow_status == "locked",
            )
            .scalar()
            or 0
        )
        v.check(
            "approved attendance correction locks exactly one row",
            locked_total == 1,
            f"locked={locked_total}",
        )


        # ---- D. exams, sessions, marks, corrections ------------------------
        v.section("Examinations, sessions, marks and mark corrections")
        exam_types = {
            t.type_id: t.name
            for t in db.query(ExaminationType)
            .filter(ExaminationType.school_id == school_id)
            .all()
        }
        seeded_exam_rows = (
            db.query(Examination)
            .filter(
                Examination.school_id == school_id,
                Examination.name.in_(EXAM_NAMES),
            )
            .all()
        )
        seeded_exams = {e.name: e for e in seeded_exam_rows}
        exam_by_id = {e.exam_id: e for e in seeded_exam_rows}
        v.check(
            "6 seeded examinations exist",
            len(seeded_exam_rows) == 6 and set(seeded_exams) == set(EXAM_NAMES),
            f"found={len(seeded_exam_rows)}",
        )
        for spec in EXAM_SPECS:
            exam = seeded_exams.get(spec["name"])
            if exam is None:
                v.check(f"exam config {spec['key']}", False, "missing")
                continue
            ok = (
                exam.status == spec["status"]
                and exam.year_id == year_by_name[spec["year"]].year_id
                and exam.type_id in exam_types
                and exam_types[exam.type_id] == spec["type"]
                and exam.period_id in period_by_id
                and period_by_id[exam.period_id] == "Term 2"
                and exam.grade_scale_id == seed_scale.scale_id
                and exam.result_format_expectation == "marks"
            )
            v.check(
                f"exam {spec['key']} status/year/type/period/scale",
                ok,
                f"id={exam.exam_id} status={exam.status} type={exam_types.get(exam.type_id)} period={period_by_id.get(exam.period_id)}",
            )

        exam_ids = sorted(exam_by_id)
        session_rows = (
            db.query(ExaminationSession)
            .filter(ExaminationSession.exam_id.in_(exam_ids))
            .all()
            if exam_ids
            else []
        )
        sessions_by_exam: dict[int, list] = defaultdict(list)
        for s in session_rows:
            sessions_by_exam[s.exam_id].append(s)
        session_by_id = {s.session_id: s for s in session_rows}
        expected_total_sessions = sum(
            len(spec["classes"]) * len(spec["subjects"]) for spec in EXAM_SPECS
        )
        v.check(
            "172 examination sessions total",
            len(session_rows) == 172
            and len(session_rows) == expected_total_sessions,
            f"rows={len(session_rows)} expected={expected_total_sessions}",
        )
        session_status_counts = Counter(s.status for s in session_rows)
        v.check(
            "session statuses: 139 completed, 33 scheduled, none cancelled",
            session_status_counts.get("completed") == 139
            and session_status_counts.get("scheduled") == 33
            and len(session_rows) == 172,
            f"statuses={dict(session_status_counts)}",
        )
        for spec_idx, spec in enumerate(EXAM_SPECS):
            exam = seeded_exams.get(spec["name"])
            if exam is None:
                continue
            actual = sessions_by_exam.get(exam.exam_id, [])
            expected = set()
            for subject_idx, subject_name in enumerate(spec["subjects"]):
                subject_id = subject_by_name[subject_name].subject_id
                session_date = spec["dates"][subject_idx]
                for class_idx, class_name in enumerate(spec["classes"]):
                    cls = class_by_name[class_name]
                    max_marks = MAX_MARKS_CYCLE[
                        (class_idx * 3 + subject_idx + spec_idx)
                        % len(MAX_MARKS_CYCLE)
                    ]
                    expected_status = (
                        "completed" if session_date <= today else "scheduled"
                    )
                    expected.add(
                        (
                            cls.class_id,
                            subject_id,
                            session_date,
                            time(9, 0),
                            time(11, 0),
                            f"Room {class_name}",
                            max_marks,
                            expected_status,
                        )
                    )
            actual_set = {
                (
                    s.class_id,
                    s.subject_id,
                    s.date,
                    s.start_time,
                    s.end_time,
                    s.venue,
                    s.max_marks,
                    s.status,
                )
                for s in actual
            }
            v.check(
                f"sessions exact for {spec['key']} ({len(actual)})",
                len(actual) == len(expected) and actual_set == expected,
                f"actual={len(actual)} expected={len(expected)} missing={len(expected - actual_set)} extra={len(actual_set - expected)}",
            )
        v.check(
            "no passing_marks set on any seeded session",
            all(s.passing_marks is None for s in session_rows),
            "",
        )
        future_sessions = [s for s in session_rows if s.date > today]
        terminal_dates = {date(2027, 3, 15), date(2027, 3, 16), date(2027, 3, 17)}
        v.check(
            "33 future Terminal sessions scheduled on 2027-03-15..17",
            len(future_sessions) == 33
            and all(s.date in terminal_dates for s in future_sessions)
            and all(s.status == "scheduled" for s in future_sessions),
            f"future={len(future_sessions)}",
        )

        mark_rows = (
            db.query(Mark)
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .join(
                Examination,
                Examination.exam_id == ExaminationSession.exam_id,
            )
            .filter(Examination.school_id == school_id)
            .all()
        )
        mark_group_rows = (
            db.query(
                Examination.name,
                Mark.workflow_status,
                func.count(Mark.mark_id),
            )
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .join(
                Examination,
                Examination.exam_id == ExaminationSession.exam_id,
            )
            .filter(Examination.school_id == school_id)
            .group_by(Examination.name, Mark.workflow_status)
            .all()
        )
        actual_mark_groups = {
            (name, wf): int(cnt) for name, wf, cnt in mark_group_rows
        }
        expected_mark_groups = {
            ("SEED 2024-25 Annual Examination", "published"): 720,
            ("SEED 2025-26 Annual Examination", "published"): 810,
            ("SEED 2026-27 Unit Test 1", "published"): 990,
            ("SEED 2026-27 Half Yearly Examination", "submitted"): 960,
            ("SEED 2026-27 Half Yearly Examination", "draft"): 20,
            ("SEED 2026-27 Mid-Term Class Test", "draft"): 396,
        }
        v.check(
            "3,896 marks with exact per-exam/status counts (2,520 published, 960 submitted, 416 draft)",
            len(mark_rows) == 3896
            and actual_mark_groups == expected_mark_groups,
            f"total={len(mark_rows)} groups={actual_mark_groups}",
        )
        future_marks = (
            db.query(func.count(Mark.mark_id))
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .filter(
                ExaminationSession.date > today,
                ExaminationSession.exam_id.in_(exam_ids),
            )
            .scalar()
            or 0
        )
        terminal_exam = seeded_exams.get("SEED 2026-27 Terminal Examination")
        terminal_marks = (
            db.query(func.count(Mark.mark_id))
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .filter(
                ExaminationSession.exam_id == terminal_exam.exam_id
            )
            .scalar()
            or 0
            if terminal_exam is not None
            else -1
        )
        v.check(
            "no marks for future sessions or Terminal Examination",
            future_marks == 0 and terminal_marks == 0,
            f"future_marks={future_marks} terminal_marks={terminal_marks}",
        )

        unit_exam = seeded_exams.get("SEED 2026-27 Unit Test 1")
        withheld_actual = set()
        withheld_rows = (
            db.query(
                Mark,
                ExaminationSession,
                SchoolClass,
                Subject,
                Examination,
            )
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
            .join(SchoolClass, SchoolClass.class_id == ExaminationSession.class_id)
            .join(Subject, Subject.subject_id == ExaminationSession.subject_id)
            .filter(Examination.school_id == school_id, Mark.is_withheld.is_(True))
            .all()
        )
        for mark, _sess, cls, subj, exam in withheld_rows:
            withheld_actual.add((cls.name, subj.name, exam.name, mark.withheld_reason))
        expected_withheld = {
            (
                "Class 3A",
                "Mathematics",
                "SEED 2026-27 Unit Test 1",
                "SEED withheld: pending fee clearance",
            ),
            (
                "Class 3A",
                "English",
                "SEED 2026-27 Unit Test 1",
                "SEED withheld: result verification",
            ),
        }
        v.check(
            "exactly 2 withheld published present marks (Class3A Math/English)",
            len(withheld_rows) == 2
            and withheld_actual == expected_withheld
            and all(
                mark.workflow_status == "published"
                and mark.assessment_status == "present"
                and mark.score is not None
                for mark, *_ in withheld_rows
            ),
            f"withheld={sorted(withheld_actual)}",
        )

        assess_counts = dict(
            db.query(Mark.assessment_status, func.count(Mark.mark_id))
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
            .filter(Examination.school_id == school_id)
            .group_by(Mark.assessment_status)
            .all()
        )
        v.check(
            "assessment statuses present/absent/exempt coherent (no missing rows)",
            sum(assess_counts.values()) == 3896
            and assess_counts.get("present", 0) > 0
            and assess_counts.get("absent", 0) > 0
            and assess_counts.get("exempt", 0) > 0
            and set(assess_counts) <= {"present", "absent", "exempt"},
            f"counts={assess_counts}",
        )
        bad_present = (
            db.query(func.count(Mark.mark_id))
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
            .filter(
                Examination.school_id == school_id,
                Mark.assessment_status == "present",
                or_(
                    Mark.score.is_(None),
                    Mark.max_marks.is_(None),
                    Mark.grade_level_id.is_not(None),
                    Mark.result_format != "marks",
                    Mark.score < 0,
                    Mark.score > ExaminationSession.max_marks,
                    Mark.max_marks != ExaminationSession.max_marks,
                ),
            )
            .scalar()
            or 0
        )
        bad_non_present = (
            db.query(func.count(Mark.mark_id))
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
            .filter(
                Examination.school_id == school_id,
                Mark.assessment_status != "present",
                or_(
                    Mark.score.is_not(None),
                    Mark.max_marks.is_not(None),
                    Mark.grade_level_id.is_not(None),
                    Mark.result_format != "marks",
                ),
            )
            .scalar()
            or 0
        )
        v.check(
            "mark payload coherence (present score/max_marks, absent/exempt nulls, grade_level_id null)",
            bad_present == 0 and bad_non_present == 0,
            f"bad_present={bad_present} bad_non_present={bad_non_present}",
        )
        present_pairs = (
            db.query(Mark.score, Mark.max_marks)
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
            .filter(
                Examination.school_id == school_id,
                Mark.assessment_status == "present",
            )
            .distinct()
            .all()
        )
        bands = [
            (lv.min_score, lv.max_score)
            for lv in seed_levels
            if lv.min_score is not None and lv.max_score is not None
        ]
        unmapped_scores = []
        for score, max_marks in present_pairs:
            pct = round(score / max_marks * 100, 2) if max_marks else None
            if pct is None or not any(lo <= pct <= hi for lo, hi in bands):
                unmapped_scores.append((score, max_marks, pct))
        v.check(
            "every present mark percentage maps to a band on pinned A-E scale",
            not unmapped_scores,
            f"unmapped={len(unmapped_scores)}",
        )

        actual_mark_counts = dict(
            db.query(Mark.examination_session_id, func.count(Mark.mark_id))
            .filter(Mark.examination_session_id.in_(list(session_by_id)))
            .group_by(Mark.examination_session_id)
            .all()
        )
        expected_mark_counts: dict[int, int] = {}
        for spec in EXAM_SPECS:
            exam = seeded_exams.get(spec["name"])
            if exam is None:
                continue
            for s in sessions_by_exam.get(exam.exam_id, []):
                if spec["lifecycle"] == "none":
                    count = 0
                elif spec["key"] == "mid_term_2026":
                    count = 18
                elif (
                    spec["key"] == "half_yearly_2026"
                    and s.class_id == class_by_name["Class 10A"].class_id
                    and s.subject_id == subject_by_name["Science"].subject_id
                ):
                    count = 20
                else:
                    count = 30
                expected_mark_counts[s.session_id] = count
        mark_count_mismatch = [
            sid
            for sid, expected_count in expected_mark_counts.items()
            if actual_mark_counts.get(sid, 0) != expected_count
        ]
        v.check(
            "mark rows per session exact (30 full, 20 Half-Yearly Class10A Science, 18 Mid-Term, 0 Terminal)",
            len(expected_mark_counts) == 172
            and not mark_count_mismatch
            and set(actual_mark_counts) <= set(expected_mark_counts),
            f"mismatched_sessions={len(mark_count_mismatch)}",
        )

        enrollment_class_map = {
            (e.student_id, e.academic_year_id): e.class_id for e in enroll_rows
        }
        session_year_id = {
            s.session_id: exam_by_id[s.exam_id].year_id
            for s in session_rows
            if s.exam_id in exam_by_id
        }
        mark_domain_rows = (
            db.query(
                Mark.student_id,
                Mark.subject_id,
                Mark.examination_session_id,
            )
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
            .filter(Examination.school_id == school_id)
            .all()
        )
        bad_domain = 0
        for student_id, subject_id, session_id in mark_domain_rows:
            sess = session_by_id.get(session_id)
            year_id = session_year_id.get(session_id)
            if (
                sess is None
                or year_id is None
                or enrollment_class_map.get((student_id, year_id)) != sess.class_id
                or (student_id, subject_id, year_id) not in actual_ss
            ):
                bad_domain += 1
        v.check(
            "every mark belongs to a student enrolled in that session class + subject/year",
            bad_domain == 0,
            f"bad={bad_domain} marks={len(mark_domain_rows)}",
        )

        mark_req_rows = (
            db.query(MarkCorrectionRequest)
            .filter(MarkCorrectionRequest.school_id == school_id)
            .all()
        )
        mark_corr_rows = (
            db.query(MarkCorrection)
            .join(Mark, Mark.mark_id == MarkCorrection.mark_id)
            .join(
                ExaminationSession,
                ExaminationSession.session_id == Mark.examination_session_id,
            )
            .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
            .filter(Examination.school_id == school_id)
            .all()
        )
        v.check(
            "3 mark correction requests (pending=1, approved=1, rejected=1)",
            len(mark_req_rows) == 3
            and Counter(r.status for r in mark_req_rows)
            == {"pending": 1, "approved": 1, "rejected": 1},
            f"statuses={dict(Counter(r.status for r in mark_req_rows))}",
        )
        v.check(
            "2 MarkCorrection rows (admin direct + teacher approved)",
            len(mark_corr_rows) == 2,
            f"corrections={len(mark_corr_rows)}",
        )
        corr_by_reason = {c.reason: c for c in mark_corr_rows}
        direct_fixture = next(
            f for f in MARK_CORRECTION_FIXTURES if f["mode"] == "admin_direct"
        )
        direct_corr = corr_by_reason.get(direct_fixture["reason"])
        direct_mark = (
            db.query(Mark).filter(Mark.mark_id == direct_corr.mark_id).first()
            if direct_corr is not None
            else None
        )
        direct_ok = (
            direct_corr is not None
            and direct_mark is not None
            and direct_corr.old_score != direct_corr.new_score
            and direct_corr.corrected_by == admin_id
            and direct_corr.approved_by == admin_id
            and direct_mark.score == direct_corr.new_score
            and direct_mark.workflow_status == "published"
        )
        if direct_corr is not None and direct_mark is not None:
            direct_sess = session_by_id.get(direct_mark.examination_session_id)
            direct_ok = (
                direct_ok
                and direct_sess is not None
                and direct_sess.class_id
                == class_by_name[direct_fixture["class_name"]].class_id
                and direct_sess.subject_id
                == subject_by_name[direct_fixture["subject"]].subject_id
            )
        v.check(
            "admin direct MarkCorrection on Class2A Mathematics (published mark updated)",
            direct_ok,
            f"correction_id={getattr(direct_corr, 'correction_id', None)}",
        )

        teacher_users = _teacher_user_map(db, school_id)
        for fixture in MARK_CORRECTION_FIXTURES:
            if fixture["mode"] != "teacher_request":
                continue
            reqs = [r for r in mark_req_rows if r.reason == fixture["reason"]]
            if len(reqs) != 1:
                v.check(
                    f"mark correction {fixture['key']} unique request",
                    False,
                    f"matches={len(reqs)}",
                )
                continue
            req = reqs[0]
            mark = db.query(Mark).filter(Mark.mark_id == req.mark_id).first()
            expected_req_status = (
                "pending"
                if fixture["decision"] is None
                else ("approved" if fixture["decision"] else "rejected")
            )
            ok = mark is not None and req.status == expected_req_status
            if fixture["decision"] is None:
                ok = ok and req.decided_by is None and req.decision_note is None
            else:
                ok = (
                    ok
                    and req.decided_by == admin_id
                    and req.decision_note == fixture.get("decision_note")
                )
            if mark is not None:
                sess = session_by_id.get(mark.examination_session_id)
                ok = (
                    ok
                    and mark.workflow_status == "published"
                    and not mark.is_withheld
                    and sess is not None
                    and sess.class_id
                    == class_by_name[fixture["class_name"]].class_id
                    and sess.subject_id
                    == subject_by_name[fixture["subject"]].subject_id
                )
                if unit_exam is not None and sess is not None:
                    assigned = _assigned_staff_for_session(db, unit_exam, sess)
                    logged = [sid for sid in assigned if sid in teacher_users]
                    want_staff = logged[0] if logged else None
                    ok = (
                        ok
                        and want_staff is not None
                        and req.requested_by_staff == want_staff
                        and req.requested_by == teacher_users.get(want_staff)
                    )
                else:
                    ok = False
                corrections_for_mark = [
                    c for c in mark_corr_rows if c.mark_id == mark.mark_id
                ]
                if fixture["decision"] is True:
                    ok = (
                        ok
                        and len(corrections_for_mark) == 1
                        and corrections_for_mark[0].reason == fixture["reason"]
                        and corrections_for_mark[0].new_score == req.requested_score
                        and corrections_for_mark[0].old_score
                        != corrections_for_mark[0].new_score
                        and mark.score == req.requested_score
                    )
                else:
                    ok = (
                        ok
                        and len(corrections_for_mark) == 0
                        and mark.score != req.requested_score
                    )
            v.check(
                f"mark correction {fixture['key']} ({fixture['class_name']} {fixture['subject']})",
                ok,
                f"request_id={req.request_id} status={req.status} mark_id={req.mark_id}",
            )


        failures = v.report()
    finally:
        db.close()
        engine.dispose()
    if failures:
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# Scoped cleanup (manifest-owned IDs only, FK-safe order)
# ---------------------------------------------------------------------------
_CLEANUP_ORDER = [
    "mark_correction_requests",
    "mark_corrections",
    "marks",
    "examination_sessions",
    "examinations",
    "attendance_correction_requests",
    "attendance_history",
    "attendance",
    "attendance_sessions",
    "holidays",
    "class_enrollments",
    "student_subjects",
    "class_subjects",
    "teacher_class_subjects",
    "class_teacher_assignments",
    "students",
    "classes",
    "academic_periods",
    "academic_years",
    "grade_levels",
    "grade_scales",
]

_CLEANUP_MODELS = {
    "mark_correction_requests": (
        MarkCorrectionRequest,
        MarkCorrectionRequest.request_id,
    ),
    "mark_corrections": (MarkCorrection, MarkCorrection.correction_id),
    "marks": (Mark, Mark.mark_id),
    "examination_sessions": (
        ExaminationSession,
        ExaminationSession.session_id,
    ),
    "examinations": (Examination, Examination.exam_id),
    "attendance_correction_requests": (
        AttendanceCorrectionRequest,
        AttendanceCorrectionRequest.request_id,
    ),
    "attendance_history": (AttendanceHistory, AttendanceHistory.history_id),
    "attendance": (Attendance, Attendance.attendance_id),
    "attendance_sessions": (AttendanceSession, AttendanceSession.session_id),
    "holidays": (Holiday, Holiday.holiday_id),
    "class_enrollments": (ClassEnrollment, ClassEnrollment.enroll_id),
    "student_subjects": (StudentSubject, StudentSubject.id),
    "teacher_class_subjects": (
        TeacherClassSubject,
        TeacherClassSubject.id,
    ),
    "class_teacher_assignments": (
        ClassTeacherAssignment,
        ClassTeacherAssignment.assignment_id,
    ),
    "students": (Student, Student.student_id),
    "classes": (SchoolClass, SchoolClass.class_id),
    "academic_periods": (AcademicPeriod, AcademicPeriod.period_id),
    "academic_years": (AcademicYear, AcademicYear.year_id),
    "grade_levels": (GradeLevel, GradeLevel.level_id),
    "grade_scales": (GradeScale, GradeScale.scale_id),
}


def _post_cleanup_checks(
    db: Session, school_id: int
) -> list[tuple[str, bool, str]]:
    checks: list[tuple[str, bool, str]] = []

    def add(label: str, ok: bool, detail: str = "") -> None:
        checks.append((label, bool(ok), str(detail)))

    classes = (
        db.query(SchoolClass)
        .filter(SchoolClass.school_id == school_id)
        .order_by(SchoolClass.class_id)
        .all()
    )
    active_classes = [c for c in classes if c.is_active]
    active_names = sorted(c.name for c in active_classes)
    add(
        "10 original classes remain; Class 1B removed",
        active_names == sorted(CLASS_NAMES_A)
        and all(
            c.class_teacher_staff_id == class_teacher_staff_for(c.name)
            for c in active_classes
        )
        and "Class 1B" not in {c.name for c in classes},
        f"active={active_names}",
    )
    active_students = (
        db.query(Student)
        .filter(Student.school_id == school_id, Student.is_active.is_(True))
        .count()
    )
    synthetic = (
        db.query(Student)
        .filter(
            Student.school_id == school_id,
            Student.admission_no.like(f"{SYNTHETIC_PREFIX}%"),
        )
        .count()
    )
    add(
        "150 original students remain; synthetic students removed",
        active_students == 150 and synthetic == 0,
        f"active={active_students} synthetic={synthetic}",
    )
    remaining_years = {
        y.name
        for y in db.query(AcademicYear)
        .filter(AcademicYear.school_id == school_id)
        .all()
    }
    add(
        "seeded academic years 2024-25/2025-26 removed; 2026-27/2027-28 retained",
        "2024-25" not in remaining_years
        and "2025-26" not in remaining_years
        and {"2026-27", "2027-28"} <= remaining_years,
        f"years={sorted(remaining_years)}",
    )
    periods_count = (
        db.query(AcademicPeriod)
        .join(AcademicYear, AcademicYear.year_id == AcademicPeriod.year_id)
        .filter(AcademicYear.school_id == school_id)
        .count()
    )
    add("seeded academic periods removed", periods_count == 0, f"periods={periods_count}")
    holiday_count = (
        db.query(Holiday).filter(Holiday.school_id == school_id).count()
    )
    add("seeded holidays removed", holiday_count == 0, f"holidays={holiday_count}")
    enroll_count = (
        db.query(ClassEnrollment)
        .join(Student, Student.student_id == ClassEnrollment.student_id)
        .filter(Student.school_id == school_id)
        .count()
    )
    add(
        "fixture ClassEnrollment rows removed",
        enroll_count == 0,
        f"enrollments={enroll_count}",
    )
    ss_count = (
        db.query(StudentSubject)
        .join(Student, Student.student_id == StudentSubject.student_id)
        .filter(Student.school_id == school_id)
        .count()
    )
    add("fixture StudentSubject rows removed", ss_count == 0, f"student_subjects={ss_count}")
    cs_count = (
        db.query(ClassSubject)
        .join(SchoolClass, SchoolClass.class_id == ClassSubject.class_id)
        .filter(SchoolClass.school_id == school_id)
        .count()
    )
    add("fixture ClassSubject rows removed", cs_count == 0, f"class_subjects={cs_count}")
    tcs_count = (
        db.query(TeacherClassSubject)
        .join(SchoolClass, SchoolClass.class_id == TeacherClassSubject.class_id)
        .filter(SchoolClass.school_id == school_id)
        .count()
    )
    add(
        "baseline TeacherClassSubject rows (104) preserved",
        tcs_count == 104,
        f"count={tcs_count}",
    )
    cta_count = (
        db.query(ClassTeacherAssignment)
        .filter(ClassTeacherAssignment.school_id == school_id)
        .count()
    )
    add(
        "baseline ClassTeacherAssignment rows (10) preserved",
        cta_count == 10,
        f"count={cta_count}",
    )
    seed_scale = (
        db.query(GradeScale)
        .filter(
            GradeScale.school_id == school_id,
            GradeScale.name == GRADE_SCALE_NAME,
        )
        .first()
    )
    add("seeded grade scale removed", seed_scale is None, "")
    scale4 = (
        db.query(GradeScale)
        .filter(GradeScale.scale_id == 4, GradeScale.school_id == school_id)
        .first()
    )
    levels4 = db.query(GradeLevel).filter(GradeLevel.scale_id == 4).count()
    add(
        "existing grade scale 4 + 7 levels preserved",
        scale4 is not None and scale4.is_active and levels4 == 7,
        f"levels={levels4}",
    )
    seeded_exams_count = (
        db.query(Examination)
        .filter(
            Examination.school_id == school_id,
            Examination.name.in_(EXAM_NAMES),
        )
        .count()
    )
    add("seeded examinations removed", seeded_exams_count == 0, f"exams={seeded_exams_count}")
    existing_exam_names = {
        5: "Class Test Math",
        6: "Quarterly English",
        7: "Half Yearly Science",
        8: "Annual Exam",
    }
    existing_rows = {
        e.exam_id: e
        for e in db.query(Examination)
        .filter(Examination.exam_id.in_(list(existing_exam_names)))
        .all()
    }
    existing_ok = (
        set(existing_rows) == set(existing_exam_names)
        and all(
            existing_rows[eid].name == name
            and existing_rows[eid].status == "draft"
            for eid, name in existing_exam_names.items()
        )
    )
    existing_sessions = (
        db.query(ExaminationSession)
        .filter(ExaminationSession.exam_id.in_(list(existing_exam_names)))
        .count()
    )
    add(
        "existing draft examinations 5-8 preserved",
        existing_ok and existing_sessions == 0,
        f"sessions={existing_sessions}",
    )
    att_sessions = (
        db.query(AttendanceSession)
        .filter(AttendanceSession.school_id == school_id)
        .count()
    )
    att_rows = (
        db.query(Attendance)
        .join(Student, Student.student_id == Attendance.student_id)
        .filter(Student.school_id == school_id)
        .count()
    )
    hist_rows = (
        db.query(AttendanceHistory)
        .filter(AttendanceHistory.school_id == school_id)
        .count()
    )
    att_reqs = (
        db.query(AttendanceCorrectionRequest)
        .filter(AttendanceCorrectionRequest.school_id == school_id)
        .count()
    )
    add(
        "attendance sessions/rows/history/corrections removed",
        att_sessions == 0 and att_rows == 0 and hist_rows == 0 and att_reqs == 0,
        f"sessions={att_sessions} rows={att_rows} history={hist_rows} requests={att_reqs}",
    )
    marks_count = (
        db.query(Mark)
        .join(
            ExaminationSession,
            ExaminationSession.session_id == Mark.examination_session_id,
        )
        .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
        .filter(Examination.school_id == school_id)
        .count()
    )
    mcorr_count = (
        db.query(MarkCorrection)
        .join(Mark, Mark.mark_id == MarkCorrection.mark_id)
        .join(
            ExaminationSession,
            ExaminationSession.session_id == Mark.examination_session_id,
        )
        .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
        .filter(Examination.school_id == school_id)
        .count()
    )
    mreq_count = (
        db.query(MarkCorrectionRequest)
        .filter(MarkCorrectionRequest.school_id == school_id)
        .count()
    )
    add(
        "marks and mark correction fixtures removed",
        marks_count == 0 and mcorr_count == 0 and mreq_count == 0,
        f"marks={marks_count} corrections={mcorr_count} requests={mreq_count}",
    )
    return checks


def cleanup(run_id: str, database_url: str | None = None) -> dict:
    path = manifest_path(run_id)
    if not path.exists():
        raise SystemExit(f"Manifest not found for run_id={run_id}: {path}")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("cleaned_at"):
        print(
            f"Run {run_id} was already cleaned at {manifest['cleaned_at']}; nothing to do."
        )
        return manifest

    db, engine = _make_session(database_url)
    try:
        school_id = manifest.get("school_id")
        school = (
            db.query(School).filter(School.school_id == school_id).first()
            if school_id is not None
            else None
        )
        if school is None:
            raise SystemExit(
                f"School {school_id!r} from manifest not found; refusing cleanup"
            )
        ids = manifest.get("ids") or {}
        print(
            f"Cleaning run {run_id} for {school.name!r} (school_id={school.school_id})"
        )
        deleted: dict[str, int] = {}
        for key in _CLEANUP_ORDER:
            if key == "class_subjects":
                pairs = sorted(
                    {(int(a), int(b)) for a, b in (ids.get(key) or [])}
                )
                total = 0
                for chunk in _chunks(pairs, 500):
                    total += (
                        db.query(ClassSubject)
                        .filter(
                            tuple_(
                                ClassSubject.class_id,
                                ClassSubject.subject_id,
                            ).in_(chunk)
                        )
                        .delete(synchronize_session=False)
                    )
                    db.commit()
                deleted[key] = total
                print(f"  deleted {key:<34} {total}")
                continue
            model, column = _CLEANUP_MODELS[key]
            values = sorted({int(v) for v in (ids.get(key) or [])})
            total = 0
            for chunk in _chunks(values):
                total += (
                    db.query(model)
                    .filter(column.in_(chunk))
                    .delete(synchronize_session=False)
                )
                db.commit()
            deleted[key] = total
            print(f"  deleted {key:<34} {total}")

        expected = {key: len(ids.get(key) or []) for key in _CLEANUP_ORDER}
        mismatches = {
            key: [deleted[key], expected[key]]
            for key in _CLEANUP_ORDER
            if deleted[key] != expected[key]
        }
        baseline_ids = manifest.get("baseline_ids")
        if baseline_ids is not None:
            remaining = _collect_owned(db, _ownership_context(db, school.school_id))
            remaining_new = _new_owned_ids(remaining, baseline_ids)
            leftover_counts = {key: len(values) for key, values in remaining_new.items() if values}
            checks = [(
                "all rows created by this run were removed; pre-existing rows preserved",
                not leftover_counts,
                f"remaining fixture-shaped rows={leftover_counts}",
            )]
        else:
            checks = _post_cleanup_checks(db, school.school_id)
        print("\nPost-cleanup baseline checks:")
        failures = 0
        for label, ok, detail in checks:
            if not ok:
                failures += 1
            line = f"  {'PASS' if ok else 'FAIL'}  {label}"
            if detail:
                line += f" — {detail}"
            print(line)
        manifest["status"] = (
            "cleaned" if failures == 0 and not mismatches else "cleaned_with_warnings"
        )
        manifest["cleaned_at"] = dt.datetime.now().replace(microsecond=0).isoformat()
        manifest["cleanup_deleted"] = deleted
        manifest["cleanup_expected"] = expected
        manifest["cleanup_mismatches"] = mismatches
        manifest["cleanup_failed_checks"] = failures
        _write_manifest(manifest)
        print(
            f"\nCleanup complete for {run_id}; manifest preserved with cleaned_at."
        )
        if mismatches:
            print(f"WARN: delete count mismatches (deleted, expected): {mismatches}")
        if failures:
            raise SystemExit(1)
        return manifest
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# CLI (also registered as `python -m seed.run attendance-marks`)
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--school",
        default=SCHOOL_NAME,
        help=f"Target school name (default: {SCHOOL_NAME!r})",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Report current vs target namespace counts without writing",
    )
    mode.add_argument(
        "--verify",
        action="store_true",
        help="Verify the seeded fixture state (read-only)",
    )
    mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Delete only rows owned by the given fixture run manifest",
    )
    args = parser.parse_args(argv)
    if args.verify:
        verify()
    elif args.cleanup:
        cleanup(args.cleanup)
    else:
        run(dry_run=args.dry_run, school_name=args.school)


if __name__ == "__main__":
    from seed.run import guard_local, database_url
    guard_local(database_url())
    main()
