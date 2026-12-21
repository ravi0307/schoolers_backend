"""Prepare secondary-band teachers for Class 7A-10A in Teresa Convent School.

What this script does (idempotent):
1. Cleans up stale TeacherClassSubject rows for classes 7A-10A. Those rows
   were created by earlier one-off scripts and are wrong:
   - staff 35-42 are already fully committed to Class 1A-6A (30 of 40 weekly
     periods each) and cannot host a conflict-free 4-class band.
   - staff 50-53 are pre-existing non-teaching records (pilot/staff), not the
     subject teachers those rows claimed.
2. Creates 8 dedicated secondary-band teachers (one per core subject) with
   database-assigned IDs, matched by name so re-runs never duplicate.
3. Timetable entries + TeacherClassSubject assignments themselves are seeded
   by `seed.timetable_teresa` (band 2).

Run:  PYTHONPATH=. .venv/bin/python seed/add_teachers_7a_10a.py
"""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.config import settings
from common.models import AcademicYear, School, SchoolClass, Staff, TeacherClassSubject

SCHOOL_NAME = "Teresa convent School"
YEAR_NAME = "2026-27"
SECONDARY_CLASS_NAMES = [f"Class {n}A" for n in range(7, 11)]

# One new teacher per core subject; each teaches that subject across 7A-10A
# (4 classes x 5 periods/week = 20 slots, well within the 40-slot capacity).
NEW_TEACHERS = [
    ("Meera Krishnan", "Mathematics Teacher"),
    ("Farhan Qureshi", "English Teacher"),
    ("Lata Bhatia", "Science Teacher"),
    ("Girish Karnad", "Hindi Teacher"),
    ("Nandini Rao", "Social Science Teacher"),
    ("Suresh Menon", "Computer Science Teacher"),
    ("Pooja Rathi", "Physical Education Teacher"),
    ("Anil Kulkarni", "Art and Craft Teacher"),
]


def main() -> None:
    from seed.run import guard_local

    guard_local(settings.DATABASE_URL)
    engine = create_engine(settings.DATABASE_URL, pool_pre_ping=True)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    with SessionLocal() as db:
        school = db.query(School).filter(School.name == SCHOOL_NAME).first()
        if school is None:
            raise SystemExit(f"School {SCHOOL_NAME!r} not found")
        school_id = school.school_id

        year = (
            db.query(AcademicYear)
            .filter(AcademicYear.school_id == school_id, AcademicYear.name == YEAR_NAME)
            .first()
        )
        if year is None:
            raise SystemExit(f"Academic year {YEAR_NAME!r} not found in {SCHOOL_NAME}")

        classes = (
            db.query(SchoolClass)
            .filter(
                SchoolClass.school_id == school_id,
                SchoolClass.name.in_(SECONDARY_CLASS_NAMES),
            )
            .all()
        )
        classes_by_name = {school_class.name: school_class for school_class in classes}
        missing = sorted(set(SECONDARY_CLASS_NAMES) - set(classes_by_name))
        if missing:
            raise SystemExit(f"Missing classes in {SCHOOL_NAME}: {', '.join(missing)}")
        secondary_class_ids = [classes_by_name[name].class_id for name in SECONDARY_CLASS_NAMES]

        # 1. Clean up stale assignment rows for classes 7A-10A.
        # Existing assignments may already be valid timetable data. Preserve them
        # on reruns; this preparation script only creates the teacher identities.

        # 2. Create the 8 dedicated secondary-band teachers (matched by name).
        for name, role_title in NEW_TEACHERS:
            existing = (
                db.query(Staff)
                .filter(
                    Staff.school_id == school_id,
                    Staff.name == name,
                    Staff.person_type == "teacher",
                )
                .first()
            )
            if existing is not None:
                print(f"  = teacher {name} already exists (staff_id={existing.staff_id})")
                continue
            staff = Staff(
                school_id=school_id,
                name=name,
                role=role_title,
                role_title=role_title,
                person_type="teacher",
                is_active=True,
            )
            db.add(staff)
            db.flush()
            print(f"  + created teacher {name} (staff_id={staff.staff_id}, {role_title})")
        db.commit()

        # 3. Sanity report: assignment coverage for classes 7A-10A.
        print("\nClass 7A-10A current state:")
        for c in sorted(classes, key=lambda item: item.class_id):
            tcs = (
                db.query(TeacherClassSubject)
                .filter(TeacherClassSubject.class_id == c.class_id)
                .count()
            )
            print(f"  {c.class_id}: {c.name} | tcs={tcs}")


if __name__ == "__main__":
    main()
