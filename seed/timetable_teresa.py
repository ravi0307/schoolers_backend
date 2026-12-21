"""Idempotent Teresa Convent School timetable fixtures (development only).

Seeds a complete, conflict-free weekly timetable for all 10 classes
(Class 1A-10A) across 5 days (Mon-Fri) and 8 teaching periods, using the
existing teachers, subjects, and global periods. Creates TeacherClassSubject
assignments and TimetableEntry rows.

Design rules (hard):
- Insert-if-missing by natural key; re-running never duplicates and never
  deletes or rewrites. No truncation, no resets.
- Never touches users, passwords, or sessions of users.
- Temporarily flips schools.examinations_enabled to access academic years;
  restores original value in finally block.
- Scoped to Teresa Convent School only; other tenants are read-only.
- Direct DB writes used because teacher assignments and timetable entries
  have no dedicated "create if missing" API that bypasses examinations flag.

Conflict-free design (two independent cyclic-shift bands):
- Each teacher teaches ONE subject across a band of classes, at a different
  rotation position per class, so their periods never overlap.
- Band 1 (Class 1A-6A): original 8 teachers (staff 35-42), each carrying
  30 of 40 weekly periods.
- Band 2 (Class 7A-10A): dedicated secondary teachers (created by
  seed/add_teachers_7a_10a.py, one per core subject), each carrying 20 of 40
  weekly periods. Band 1 teachers cannot serve 7A-10A: 6-class band leaves
  only 10 free periods per teacher, but a 4-class band needs 20.

Provenance of configured values (approved test fixtures, cited verbatim):
- 10 classes Class 1A-10A, 8 core subjects: seed/fixtures.py + school setup
- Band 1 teachers 35-42: seed/fixtures.py STAFF list
- 9 global periods (8 teaching + 1 break): seed/fixtures.py PERIOD_TIMES
- Academic year "2026-27": seed/exams.py (created by exam-fixtures)
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from common.models import (
    AcademicYear,
    Period,
    School,
    SchoolClass,
    Staff,
    Subject,
    TeacherClassSubject,
    TimetableEntry,
    User,
)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


SCHOOL_NAME = "Teresa convent School"
YEAR_NAME = "2026-27"

# Days of the week (Mon-Fri for teaching)
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"]

# Break period index in the global periods table (0-based)
BREAK_INDEX = 4


@dataclass
class Summary:
    created: list[str] = field(default_factory=list)
    existing: list[str] = field(default_factory=list)

    def note_created(self, msg: str) -> None:
        self.created.append(msg)

    def note_existing(self, msg: str) -> None:
        self.existing.append(msg)

    def print(self) -> None:
        if self.created:
            print("\nCreated:")
            for m in self.created:
                print(f"  + {m}")
        if self.existing:
            print("\nAlready existed (idempotent skip):")
            for m in self.existing:
                print(f"  = {m}")
        if not self.created and not self.existing:
            print("\nNo changes.")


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


def _parse_period_time(period_time: str) -> tuple[time, time]:
    """Parse '08:00 AM - 08:45 AM' into (start_time, end_time)."""
    from datetime import datetime
    parts = [p.strip() for p in period_time.split("-", 1)]
    if len(parts) != 2:
        raise ValueError(f"Invalid period_time format: {period_time!r}")
    start_str, end_str = parts
    for fmt in ("%I:%M %p", "%H:%M"):
        try:
            start = datetime.strptime(start_str, fmt).time()
            break
        except ValueError:
            continue
    else:
        start = datetime.strptime(start_str, "%I:%M %p").time()
    for fmt in ("%I:%M %p", "%H:%M"):
        try:
            end = datetime.strptime(end_str, fmt).time()
            break
        except ValueError:
            continue
    else:
        end = datetime.strptime(end_str, "%I:%M %p").time()
    return start, end


# CONFLICT-FREE TEACHER ASSIGNMENT DESIGN
# ========================================
# Two independent cyclic-shift bands. Within a band, each teacher teaches ONE
# subject in every class of the band, and each class's subject order is the
# previous class's order rotated right by 1. Result: on any (day, period),
# a teacher is in at most one class — zero conflicts.

SUBJECTS = [
    "Mathematics", "English", "Science", "Hindi",
    "Social Science", "Computer Science", "Physical Education", "Art and Craft"
]

# ---- Band 1: Class 1A-6A (teachers staff 35-42) ----
BAND1_TEACHER_BY_SUBJECT = {
    "Mathematics": "Priya Sharma",        # staff 35
    "English": "Rita Mehra",              # staff 36
    "Science": "Swati Verma",             # staff 38
    "Hindi": "Manoj Kumar",               # staff 37
    "Social Science": "Neha Sharma",      # staff 40
    "Computer Science": "Amit Patel",     # staff 39
    "Physical Education": "Rajesh Gupta", # staff 41
    "Art and Craft": "Leena Das",         # staff 42
}

BAND1_CLASS_SUBJECT_ORDER = {
    "Class 1A": ["Mathematics", "English", "Science", "Hindi", "Social Science", "Computer Science", "Physical Education", "Art and Craft"],
    "Class 2A": ["Art and Craft", "Mathematics", "English", "Science", "Hindi", "Social Science", "Computer Science", "Physical Education"],
    "Class 3A": ["Physical Education", "Art and Craft", "Mathematics", "English", "Science", "Hindi", "Social Science", "Computer Science"],
    "Class 4A": ["Computer Science", "Physical Education", "Art and Craft", "Mathematics", "English", "Science", "Hindi", "Social Science"],
    "Class 5A": ["Social Science", "Computer Science", "Physical Education", "Art and Craft", "Mathematics", "English", "Science", "Hindi"],
    "Class 6A": ["Hindi", "Social Science", "Computer Science", "Physical Education", "Art and Craft", "Mathematics", "English", "Science"],
}

# ---- Band 2: Class 7A-10A (dedicated secondary teachers) ----
BAND2_TEACHER_BY_SUBJECT = {
    "Mathematics": "Meera Krishnan",
    "English": "Farhan Qureshi",
    "Science": "Lata Bhatia",
    "Hindi": "Girish Karnad",
    "Social Science": "Nandini Rao",
    "Computer Science": "Suresh Menon",
    "Physical Education": "Pooja Rathi",
    "Art and Craft": "Anil Kulkarni",
}

BAND2_CLASS_SUBJECT_ORDER = {
    "Class 7A": ["Mathematics", "English", "Science", "Hindi", "Social Science", "Computer Science", "Physical Education", "Art and Craft"],
    "Class 8A": ["Art and Craft", "Mathematics", "English", "Science", "Hindi", "Social Science", "Computer Science", "Physical Education"],
    "Class 9A": ["Physical Education", "Art and Craft", "Mathematics", "English", "Science", "Hindi", "Social Science", "Computer Science"],
    "Class 10A": ["Computer Science", "Physical Education", "Art and Craft", "Mathematics", "English", "Science", "Hindi", "Social Science"],
}

CLASS_SUBJECT_ORDER = {**BAND1_CLASS_SUBJECT_ORDER, **BAND2_CLASS_SUBJECT_ORDER}


def _resolve_band_teachers(
    db: Session, school_id: int, band_label: str, by_subject: dict[str, str]
) -> dict[str, int]:
    """Resolve teacher names to staff IDs; fail fast on any mismatch."""
    staff_by_name = {
        s.name: s
        for s in db.query(Staff)
        .filter(
            Staff.school_id == school_id,
            Staff.person_type == "teacher",
            Staff.is_active.is_(True),
        )
        .all()
    }
    resolved: dict[str, int] = {}
    for subject_name, teacher_name in by_subject.items():
        staff = staff_by_name.get(teacher_name)
        if staff is None:
            raise SystemExit(
                f"{band_label}: teacher {teacher_name!r} for subject {subject_name!r} "
                f"not found in {SCHOOL_NAME} (run seed/add_teachers_7a_10a.py first)."
            )
        resolved[subject_name] = staff.staff_id
    return resolved


def _bh_world(db: Session, summary: Summary):
    """Load Teresa Convent School and related entities; fail fast if missing."""
    school = db.query(School).filter(School.name == SCHOOL_NAME).first()
    if school is None:
        raise SystemExit(
            f"School {SCHOOL_NAME!r} not found; run `seed` before `timetable_teresa`."
        )

    # Load classes (Class 1A-10A)
    classes = {
        c.name: c
        for c in db.query(SchoolClass)
        .filter(SchoolClass.school_id == school.school_id, SchoolClass.is_active.is_(True))
        .all()
    }
    expected_classes = [f"Class {n}A" for n in range(1, 11)]
    missing_classes = [n for n in expected_classes if n not in classes]
    if missing_classes:
        raise SystemExit(f"Missing classes in {SCHOOL_NAME}: {', '.join(missing_classes)}")

    # Load subjects
    subjects = {
        s.name: s
        for s in db.query(Subject).filter(Subject.school_id == school.school_id).all()
    }
    missing_subjects = [n for n in SUBJECTS if n not in subjects]
    if missing_subjects:
        raise SystemExit(f"Missing subjects in {SCHOOL_NAME}: {', '.join(missing_subjects)}")

    # Resolve band teachers by name (explicit, role-matched)
    band1_teachers = _resolve_band_teachers(
        db, school.school_id, "Band 1 (Class 1A-6A)", BAND1_TEACHER_BY_SUBJECT
    )
    band2_teachers = _resolve_band_teachers(
        db, school.school_id, "Band 2 (Class 7A-10A)", BAND2_TEACHER_BY_SUBJECT
    )

    # (class_name, subject_name) -> staff_id
    teacher_for_class_subject: dict[tuple[str, str], int] = {}
    for class_name in BAND1_CLASS_SUBJECT_ORDER:
        for subject_name in BAND1_CLASS_SUBJECT_ORDER[class_name]:
            teacher_for_class_subject[(class_name, subject_name)] = band1_teachers[subject_name]
    for class_name in BAND2_CLASS_SUBJECT_ORDER:
        for subject_name in BAND2_CLASS_SUBJECT_ORDER[class_name]:
            teacher_for_class_subject[(class_name, subject_name)] = band2_teachers[subject_name]

    # Load global periods (ordered by period_no)
    periods = db.query(Period).order_by(Period.period_no).all()
    if len(periods) < 9:
        raise SystemExit(f"Expected at least 9 global periods, found {len(periods)}")

    # Teaching periods = all except break
    teaching_periods = [p for i, p in enumerate(periods) if i != BREAK_INDEX]
    if len(teaching_periods) != 8:
        raise SystemExit(f"Expected 8 teaching periods (excluding break), got {len(teaching_periods)}")

    # Load academic year
    year = db.query(AcademicYear).filter(
        AcademicYear.school_id == school.school_id,
        AcademicYear.name == YEAR_NAME
    ).first()
    if year is None:
        raise SystemExit(
            f"Academic year {YEAR_NAME!r} not found in {SCHOOL_NAME}; "
            f"run `seed.run exam-fixtures` first."
        )

    # Get admin user for created_by (kavita.nair)
    admin = db.query(User).filter(
        User.school_id == school.school_id,
        User.username == "kavita.nair",
        User.is_active.is_(True),
    ).first()
    admin_user_id = admin.user_id if admin else None
    if admin_user_id is None:
        raise SystemExit("Admin user 'kavita.nair' not found or inactive")

    return {
        "school": school,
        "classes": classes,
        "subjects": subjects,
        "teacher_for_class_subject": teacher_for_class_subject,
        "teaching_periods": teaching_periods,
        "year": year,
        "admin_user_id": admin_user_id,
    }


def run(dry_run: bool = False, database_url: str | None = None) -> None:
    from seed.db import make_engine

    if database_url is None:
        from common.config import settings
        database_url = settings.DATABASE_URL

    engine = make_engine(database_url)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    with SessionLocal() as db:
        summary = Summary()

        # Load world
        world = _bh_world(db, summary)
        school = world["school"]
        classes = world["classes"]
        subjects = world["subjects"]
        teacher_for_class_subject = world["teacher_for_class_subject"]
        teaching_periods = world["teaching_periods"]
        year = world["year"]
        admin_user_id = world["admin_user_id"]

        # Temporarily enable examinations flag
        original_flag = school.examinations_enabled
        if not original_flag:
            school.examinations_enabled = True
            db.flush()
            summary.note_created("School.examinations_enabled = True (was False)")

        try:
            # 1. Create TeacherClassSubject assignments
            # Each teacher teaches their subject in every class of their band
            for class_name in CLASS_SUBJECT_ORDER.keys():
                cls = classes[class_name]
                subject_order = CLASS_SUBJECT_ORDER[class_name]
                for subject_name in subject_order:
                    subject = subjects[subject_name]
                    staff_id = teacher_for_class_subject[(class_name, subject_name)]
                    _get_or_create(
                        db,
                        TeacherClassSubject,
                        key={
                            "staff_id": staff_id,
                            "class_id": cls.class_id,
                            "subject_id": subject.subject_id,
                        },
                        defaults={
                            "is_active": True,
                            "academic_year_id": year.year_id,
                        },
                        summary=summary,
                    )

            # 2. Seed TimetableEntry grid
            for class_name in CLASS_SUBJECT_ORDER.keys():
                cls = classes[class_name]
                subject_order = CLASS_SUBJECT_ORDER[class_name]

                for day_idx, day in enumerate(DAYS):
                    for period_idx, period in enumerate(teaching_periods):
                        # Rotation: subject shifts right by 1 each day
                        subj_idx = (day_idx + period_idx) % len(subject_order)
                        subject_name = subject_order[subj_idx]
                        subject = subjects[subject_name]

                        # Teacher for this class+subject (band-resolved)
                        staff_id = teacher_for_class_subject[(class_name, subject_name)]

                        # Idempotent check: entry for class+day+period
                        existing = db.query(TimetableEntry).filter(
                            TimetableEntry.school_id == school.school_id,
                            TimetableEntry.class_id == cls.class_id,
                            TimetableEntry.day_of_week == day,
                            TimetableEntry.period_id == period.period_id,
                        ).first()
                        if existing:
                            summary.note_existing(
                                f"TimetableEntry class={class_name} day={day} period={period.period_no}"
                            )
                            continue

                        period_start, period_end = _parse_period_time(period.period_time)
                        conflict = db.query(TimetableEntry).filter(
                            TimetableEntry.school_id == school.school_id,
                            TimetableEntry.day_of_week == day,
                            TimetableEntry.staff_id == staff_id,
                            TimetableEntry.period_start_time < period_end,
                            TimetableEntry.period_end_time > period_start,
                        ).first()
                        if conflict:
                            raise SystemExit(
                                f"Teacher {staff_id} overlaps an existing timetable cell "
                                f"on {day}: class_id={conflict.class_id} "
                                f"{conflict.period_start_time}-{conflict.period_end_time}; "
                                f"proposed class={class_name} period={period.period_no} "
                                f"{period_start}-{period_end}"
                            )

                        entry = TimetableEntry(
                            school_id=school.school_id,
                            class_id=cls.class_id,
                            day_of_week=day,
                            period_id=period.period_id,
                            period_start_time=period_start,
                            period_end_time=period_end,
                            subject_id=subject.subject_id,
                            staff_id=staff_id,
                            created_by=admin_user_id,
                        )
                        db.add(entry)
                        db.flush()
                        summary.note_created(
                            f"TimetableEntry class={class_name} day={day} period={period.period_no} "
                            f"subject={subject_name} teacher={staff_id}"
                        )

            if not original_flag:
                school.examinations_enabled = False
                summary.note_created("School.examinations_enabled = False (restored)")

            if dry_run:
                db.rollback()
                print("\n[DRY RUN] Rolled back; no changes persisted.")
            else:
                db.commit()
                print("\n[OK] Timetable fixtures committed.")

        except BaseException:
            db.rollback()
            raise
        summary.print()


def verify(database_url: str | None = None) -> bool:
    """Read-only verification of the seeded timetable state."""
    from seed.db import make_engine

    if database_url is None:
        from common.config import settings
        database_url = settings.DATABASE_URL

    engine = make_engine(database_url)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    with SessionLocal() as db:
        school = db.query(School).filter(School.name == SCHOOL_NAME).first()
        if not school:
            raise SystemExit(f"School {SCHOOL_NAME!r} not found")

        expected_class_names = [f"Class {n}A" for n in range(1, 11)]
        classes = db.query(SchoolClass).filter(
            SchoolClass.school_id == school.school_id,
            SchoolClass.is_active.is_(True),
            SchoolClass.name.in_(expected_class_names),
        ).all()
        seeded_class_ids = [c.class_id for c in classes]

        # Count entries
        entry_count = db.query(TimetableEntry).filter(
            TimetableEntry.school_id == school.school_id,
            TimetableEntry.class_id.in_(seeded_class_ids),
        ).count()
        print(f"Total TimetableEntry rows for {SCHOOL_NAME} (Class 1A-10A): {entry_count}")

        # Per-class breakdown
        for cls in classes:
            cnt = db.query(TimetableEntry).filter(
                TimetableEntry.school_id == school.school_id,
                TimetableEntry.class_id == cls.class_id,
            ).count()
            print(f"  {cls.name}: {cnt} entries")

        # TeacherClassSubject count scoped to the seeded classes
        tcs_count = db.query(TeacherClassSubject).filter(
            TeacherClassSubject.class_id.in_(seeded_class_ids)
        ).count()
        print(f"TeacherClassSubject rows (Class 1A-10A): {tcs_count}")

        # Conflict check scoped to the seeded classes
        teacher_conflicts = 0
        for day in DAYS:
            entries = db.query(TimetableEntry).filter(
                TimetableEntry.school_id == school.school_id,
                TimetableEntry.day_of_week == day,
                TimetableEntry.staff_id.isnot(None),
            ).all()
            # Group by teacher
            by_teacher: dict[int, list[TimetableEntry]] = {}
            for e in entries:
                by_teacher.setdefault(e.staff_id, []).append(e)
            for staff_id, entries_list in by_teacher.items():
                # Check for time overlaps
                for i, e1 in enumerate(entries_list):
                    for e2 in entries_list[i+1:]:
                        if (e1.period_start_time < e2.period_end_time and
                            e2.period_start_time < e1.period_end_time):
                            in_scope = (e1.class_id in seeded_class_ids and
                                        e2.class_id in seeded_class_ids)
                            if in_scope:
                                teacher_conflicts += 1
                                print(f"  CONFLICT: teacher {staff_id} on {day}: "
                                      f"{e1.period_start_time}-{e1.period_end_time} vs "
                                      f"{e2.period_start_time}-{e2.period_end_time}")

        if teacher_conflicts == 0:
            print("Teacher conflict check (Class 1A-10A): PASS (no overlaps)")
        else:
            print(f"Teacher conflict check (Class 1A-10A): FAIL ({teacher_conflicts} conflicts)")

        # Verify each class has 40 entries (5 days x 8 periods)
        expected_per_class = 5 * 8
        all_ok = True
        for cls in classes:
            cnt = db.query(TimetableEntry).filter(
                TimetableEntry.school_id == school.school_id,
                TimetableEntry.class_id == cls.class_id,
            ).count()
            if cnt != expected_per_class:
                print(f"  WARNING: {cls.name} has {cnt} entries, expected {expected_per_class}")
                all_ok = False

        all_ok = all_ok and len(classes) == len(expected_class_names)
        if all_ok:
            print(f"All classes have {expected_per_class} entries: PASS")

        # Verify break period has no entries for the seeded classes
        break_period = (
            db.query(Period).order_by(Period.period_no).offset(BREAK_INDEX).first()
        )
        if break_period:
            break_entries = db.query(TimetableEntry).filter(
                TimetableEntry.school_id == school.school_id,
                TimetableEntry.period_id == break_period.period_id,
                TimetableEntry.class_id.in_(seeded_class_ids),
            ).count()
            if break_entries == 0:
                print(f"Break period ({break_period.period_time}) empty: PASS")
            else:
                print(f"Break period has {break_entries} entries: FAIL")
                all_ok = False
        return all_ok and teacher_conflicts == 0


if __name__ == "__main__":
    from seed.run import guard_local, database_url
    guard_local(database_url())
    parser = argparse.ArgumentParser(description="Seed/verify Teresa Convent timetable fixtures")
    parser.add_argument("--dry-run", action="store_true", help="Roll back changes")
    parser.add_argument("--verify", action="store_true", help="Run verification only")
    args = parser.parse_args()

    if args.verify:
        if not verify():
            raise SystemExit(1)
    else:
        run(dry_run=args.dry_run)
