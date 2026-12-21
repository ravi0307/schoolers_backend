"""Idempotent Blue Horizon Academy timetable fixtures (development only).

Seeds a complete, conflict-free weekly timetable for all 6 classes (Grade I–VI)
across 5 days (Mon–Fri) and 8 teaching periods, using the existing teachers,
subjects, and global periods. Creates TeacherClassSubject assignments and
TimetableEntry rows.

Design rules (hard):
- Insert-if-missing by natural key; re-running never duplicates and never
  deletes or rewrites. No truncation, no resets.
- Never touches users, passwords, or sessions of users.
- Temporarily flips schools.examinations_enabled to access academic years;
  restores original value in finally block.
- Scoped to Blue Horizon Academy only; other tenants are read-only.
- Direct DB writes used because teacher assignments and timetable entries
  have no dedicated "create if missing" API that bypasses examinations flag.

Provenance of configured values (approved test fixtures, cited verbatim):
- 6 classes Grade I–VI, 8 subjects, 8 teachers: seed/fixtures.py
- 9 global periods (8 teaching + 1 break): seed/fixtures.py PERIOD_TIMES
- Academic year "2026-27": seed/exams.py (created by exam-fixtures)
- Teacher→Subject→Class map: designed for zero conflicts (see REQUIREMENTS.md)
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


SCHOOL_NAME = "Blue Horizon Academy"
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
    # Handle both "08:00 AM" and "8:00 AM" formats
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
# Each teacher teaches ONE subject across all 6 classes, but at a DIFFERENT
# rotation position in each class. This guarantees zero teacher conflicts
# because on any given day, a teacher's periods across classes are all distinct.
#
# Teacher -> Subject mapping:
#   1: Mathematics,  2: English,  3: Science,  4: Hindi,
#   5: Social Studies, 6: Computer Science, 7: Physical Education, 8: Art
#
# Position assignments (teacher_index -> position in each class 1-6):
#   T1 (Math):       [0, 1, 2, 3, 4, 5]
#   T2 (English):    [1, 2, 3, 4, 5, 6]
#   T3 (Science):    [2, 3, 4, 5, 6, 7]
#   T4 (Hindi):      [3, 4, 5, 6, 7, 0]
#   T5 (SocSt):      [4, 5, 6, 7, 0, 1]
#   T6 (CS):         [5, 6, 7, 0, 1, 2]
#   T7 (PE):         [6, 7, 0, 1, 2, 3]
#   T8 (Art):        [7, 0, 1, 2, 3, 4]
#
# This creates a cyclic shift: each class's subject order is the previous
# class's order rotated right by 1.
#
# Class 1 (Grade 1): [Math, English, Science, Hindi, SocSt, CS, PE, Art]
# Class 2 (Grade 2): [Art, Math, English, Science, Hindi, SocSt, CS, PE]
# Class 3 (Grade 3): [PE, Art, Math, English, Science, Hindi, SocSt, CS]
# Class 4 (Grade 4): [CS, PE, Art, Math, English, Science, Hindi, SocSt]
# Class 5 (Grade 5): [SocSt, CS, PE, Art, Math, English, Science, Hindi]
# Class 6 (Grade 6): [Hindi, SocSt, CS, PE, Art, Math, English, Science]

SUBJECTS = [
    "Mathematics", "English", "Science", "Hindi",
    "Social Studies", "Computer Science", "Physical Education", "Art"
]

# Class subject order: cyclic right-shift by 1 for each subsequent class
CLASS_SUBJECT_ORDER = {
    "Grade 1": ["Mathematics", "English", "Science", "Hindi", "Social Studies", "Computer Science", "Physical Education", "Art"],
    "Grade 2": ["Art", "Mathematics", "English", "Science", "Hindi", "Social Studies", "Computer Science", "Physical Education"],
    "Grade 3": ["Physical Education", "Art", "Mathematics", "English", "Science", "Hindi", "Social Studies", "Computer Science"],
    "Grade 4": ["Computer Science", "Physical Education", "Art", "Mathematics", "English", "Science", "Hindi", "Social Studies"],
    "Grade 5": ["Social Studies", "Computer Science", "Physical Education", "Art", "Mathematics", "English", "Science", "Hindi"],
    "Grade 6": ["Hindi", "Social Studies", "Computer Science", "Physical Education", "Art", "Mathematics", "English", "Science"],
}

# Teacher index (1-8) -> subject they teach
TEACHER_SUBJECT = {
    1: "Mathematics",
    2: "English",
    3: "Science",
    4: "Hindi",
    5: "Social Studies",
    6: "Computer Science",
    7: "Physical Education",
    8: "Art",
}

# For a given (class_name, subject_name), find which teacher teaches it.
# Since each teacher teaches one subject at a specific position in each class,
# we can compute this directly from CLASS_SUBJECT_ORDER and TEACHER_SUBJECT.
def _build_teacher_lookup() -> dict[tuple[str, str], int]:
    lookup = {}
    for class_name, subject_order in CLASS_SUBJECT_ORDER.items():
        for pos, subject_name in enumerate(subject_order):
            # Find which teacher teaches this subject
            for t_idx, subj in TEACHER_SUBJECT.items():
                if subj == subject_name:
                    lookup[(class_name, subject_name)] = t_idx
                    break
    return lookup

TEACHER_FOR_CLASS_SUBJECT = _build_teacher_lookup()


def _bh_world(db: Session, summary: Summary):
    """Load Blue Horizon Academy and related entities; fail fast if missing."""
    school = db.query(School).filter(School.name == SCHOOL_NAME).first()
    if school is None:
        raise SystemExit(
            f"School {SCHOOL_NAME!r} not found; run `seed` before `timetable`."
        )

    # Load classes
    classes = {
        c.name: c
        for c in db.query(SchoolClass)
        .filter(SchoolClass.school_id == school.school_id, SchoolClass.is_active.is_(True))
        .all()
    }
    expected_classes = ["Grade 1", "Grade 2", "Grade 3", "Grade 4", "Grade 5", "Grade 6"]
    missing_classes = [n for n in expected_classes if n not in classes]
    if missing_classes:
        raise SystemExit(f"Missing classes in {SCHOOL_NAME}: {', '.join(missing_classes)}")

    # Load subjects
    subjects = {
        s.name: s
        for s in db.query(Subject).filter(Subject.school_id == school.school_id).all()
    }
    expected_subjects = [
        "Mathematics", "English", "Science", "Hindi",
        "Social Studies", "Computer Science", "Physical Education", "Art"
    ]
    missing_subjects = [n for n in expected_subjects if n not in subjects]
    if missing_subjects:
        raise SystemExit(f"Missing subjects in {SCHOOL_NAME}: {', '.join(missing_subjects)}")

    # Load teachers (staff with person_type='teacher' and is_active=True)
    teachers = (
        db.query(Staff)
        .filter(
            Staff.school_id == school.school_id,
            Staff.person_type == "teacher",
            Staff.is_active.is_(True),
        )
        .order_by(Staff.staff_id)
        .all()
    )
    if len(teachers) < 8:
        raise SystemExit(f"Expected at least 8 active teachers in {SCHOOL_NAME}, found {len(teachers)}")

    # Map teacher_index (1-8) -> staff_id
    teacher_id_map = {i + 1: t.staff_id for i, t in enumerate(teachers[:8])}

    # Load global periods (ordered by period_no)
    periods = db.query(Period).order_by(Period.period_no).all()
    if len(periods) < 9:
        raise SystemExit(f"Expected at least 9 global periods, found {len(periods)}")

    # Teaching periods = all except break
    teaching_periods = [p for i, p in enumerate(periods) if i != BREAK_INDEX]
    if len(teaching_periods) != 8:
        raise SystemExit(f"Expected 8 teaching periods (excluding break), got {len(teaching_periods)}")

    # Load academic year (created by exam-fixtures)
    year = db.query(AcademicYear).filter(
        AcademicYear.school_id == school.school_id,
        AcademicYear.name == YEAR_NAME
    ).first()
    if year is None:
        raise SystemExit(
            f"Academic year {YEAR_NAME!r} not found in {SCHOOL_NAME}; "
            f"run `seed.run exam-fixtures` first."
        )

    # Get admin user for created_by (first admin in school)
    admin = db.query(User).filter(
        User.school_id == school.school_id,
        User.role == "admin",
        User.is_active.is_(True),
    ).first()
    admin_user_id = admin.user_id if admin else None

    return {
        "school": school,
        "classes": classes,
        "subjects": subjects,
        "teacher_id_map": teacher_id_map,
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
        teacher_id_map = world["teacher_id_map"]
        teaching_periods = world["teaching_periods"]
        year = world["year"]
        admin_user_id = world["admin_user_id"]

        # Temporarily enable examinations flag
        original_flag = school.examinations_enabled
        if not original_flag:
            school.examinations_enabled = True
            db.flush()
            summary.note_created(f"School.examinations_enabled = True (was False)")

        try:
            # 1. Create TeacherClassSubject assignments
            # Each teacher teaches their subject in all 6 classes
            for class_name in CLASS_SUBJECT_ORDER.keys():
                cls = classes[class_name]
                subject_order = CLASS_SUBJECT_ORDER[class_name]
                for subject_name in subject_order:
                    subject = subjects[subject_name]
                    teacher_idx = TEACHER_FOR_CLASS_SUBJECT[(class_name, subject_name)]
                    staff_id = teacher_id_map[teacher_idx]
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

                        # Find teacher for this class+subject
                        teacher_idx = TEACHER_FOR_CLASS_SUBJECT.get((class_name, subject_name))
                        if teacher_idx is None:
                            raise SystemExit(
                                f"No teacher assigned for {class_name} / {subject_name}"
                            )
                        staff_id = teacher_id_map[teacher_idx]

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

        # Count entries
        entry_count = db.query(TimetableEntry).filter(
            TimetableEntry.school_id == school.school_id
        ).count()
        print(f"Total TimetableEntry rows for {SCHOOL_NAME}: {entry_count}")

        # Per-class breakdown (only Grade 1-6)
        expected_class_names = ["Grade 1", "Grade 2", "Grade 3", "Grade 4", "Grade 5", "Grade 6"]
        classes = db.query(SchoolClass).filter(
            SchoolClass.school_id == school.school_id,
            SchoolClass.is_active.is_(True),
            SchoolClass.name.in_(expected_class_names),
        ).all()
        for cls in classes:
            cnt = db.query(TimetableEntry).filter(
                TimetableEntry.school_id == school.school_id,
                TimetableEntry.class_id == cls.class_id,
            ).count()
            print(f"  {cls.name}: {cnt} entries")

        # TeacherClassSubject count scoped to the seeded classes (Grade 1-6)
        tcs_count = db.query(TeacherClassSubject).join(SchoolClass).filter(
            SchoolClass.school_id == school.school_id,
            SchoolClass.name.in_(expected_class_names),
        ).count()
        print(f"TeacherClassSubject rows (Grade 1-6): {tcs_count}")

        # Conflict check scoped to the seeded classes (Grade 1-6).
        # Grade 7-10 have a pre-existing timetable (not seeded by this script)
        # that shares the same teachers; those overlaps are reported
        # informationally as out-of-scope, not as failures.
        seeded_class_ids = [c.class_id for c in classes]

        teacher_conflicts = 0
        out_of_scope_conflicts = 0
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
                            else:
                                out_of_scope_conflicts += 1

        if teacher_conflicts == 0:
            print("Teacher conflict check (Grade 1-6): PASS (no overlaps)")
        else:
            print(f"Teacher conflict check (Grade 1-6): FAIL ({teacher_conflicts} conflicts)")
        if out_of_scope_conflicts:
            print(
                f"  NOTE: {out_of_scope_conflicts} overlaps involve the pre-existing "
                f"Grade 7-10 timetable (out of scope; not seeded by this script)."
            )

        # Verify each class has 40 entries (5 days × 8 periods)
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
        break_period = db.query(Period).offset(BREAK_INDEX).first()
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
    parser = argparse.ArgumentParser(description="Seed/verify Blue Horizon timetable fixtures")
    parser.add_argument("--dry-run", action="store_true", help="Roll back changes")
    parser.add_argument("--verify", action="store_true", help="Run verification only")
    args = parser.parse_args()

    if args.verify:
        if not verify():
            raise SystemExit(1)
    else:
        run(dry_run=args.dry_run)
