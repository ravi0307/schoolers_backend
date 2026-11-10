"""
Timetable slot rules.

The timetable grid lets an admin fill an empty cell by reusing the shared
period row, so the API must accept a ``period_id`` instead of inventing a new
period for every cell. These tests cover that reuse plus the server-side rules
that stop double-bookings: a class cannot occupy one time twice, a teacher
cannot stand in two classrooms, and a copy never writes a clash.
"""
import unittest
from datetime import datetime, time

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from common.exceptions import ConflictError, NotFoundError
from common.models import Base, Period, SchoolClass, Staff, Subject, TimetableEntry
import services.timetable_service.repository as repo

TABLES = [
    "subjects",
    "timetable_entries",
    "periods",
    "classes",
    "holidays",
    "staff",
]


def _sqlite_helpers(dbapi_connection, connection_record):
    # timetable_entries.created_on uses text("timezone('Asia/Kolkata', now())"),
    # a Postgres expression; mimic it so inserts work on the in-memory DB.
    dbapi_connection.create_function("now", 0, lambda: datetime.now().isoformat())
    dbapi_connection.create_function("timezone", 2, lambda zone, ts: ts)


class TimetableSlotRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        event.listen(cls.engine, "connect", _sqlite_helpers)
        Base.metadata.create_all(
            cls.engine,
            tables=[Base.metadata.tables[name] for name in TABLES],
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    def setUp(self):
        self.db: Session = self.Session()
        for name in TABLES:
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self.db.add_all(
            [
                Subject(subject_id=1, school_id=1, name="Maths"),
                Subject(subject_id=2, school_id=1, name="English"),
                SchoolClass(class_id=1, school_id=1, name="Class 1"),
                SchoolClass(class_id=2, school_id=1, name="Class 2"),
                SchoolClass(class_id=3, school_id=1, name="Class 3"),
                Staff(
                    staff_id=1,
                    school_id=1,
                    name="Teacher One",
                    role="Teacher",
                    person_type="teacher",
                    is_active=True,
                ),
                Staff(
                    staff_id=2,
                    school_id=1,
                    name="Teacher Two",
                    role="Teacher",
                    person_type="teacher",
                    is_active=True,
                ),
                Period(period_id=1, period_no=1, period_time="09:00 AM - 09:45 AM"),
                Period(period_id=2, period_no=2, period_time="09:45 AM - 10:30 AM"),
                Period(period_id=3, period_no=3, period_time="09:10 AM - 09:55 AM"),
            ]
        )
        self.db.commit()

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def _add(self, period_id=1, day="Mon", class_id=1, subject_id=1, teacher_id=1):
        return repo.create_week_period(
            self.db,
            class_id=class_id,
            period_time=None,
            school_id=1,
            subject_id=subject_id,
            teacher_id=teacher_id,
            day_of_week=day,
            period_id=period_id,
        )[0]

    def test_period_id_reuses_the_shared_row(self):
        entry = self._add(period_id=1)
        self.assertEqual(entry.period_id, 1)
        self.assertEqual(self.db.query(Period).count(), 3)
        self.assertEqual(entry.period_start_time, time(9, 0))
        self.assertEqual(entry.period_end_time, time(9, 45))

    def test_missing_period_is_not_found(self):
        with self.assertRaises(NotFoundError):
            self._add(period_id=99)

    def test_duplicate_class_slot_is_rejected(self):
        self._add(period_id=1, day="Mon")
        with self.assertRaises(ConflictError):
            self._add(period_id=1, day="Mon", subject_id=2, teacher_id=2)

    def test_class_overlap_is_rejected(self):
        self._add(period_id=1, day="Mon")
        # Period 3 (09:10-09:55) overlaps period 1 (09:00-09:45).
        with self.assertRaises(ConflictError):
            self._add(period_id=3, day="Mon", subject_id=2, teacher_id=2)

    def test_teacher_double_booking_is_rejected_across_classes(self):
        self._add(period_id=1, day="Mon", class_id=1, teacher_id=1)
        with self.assertRaises(ConflictError):
            self._add(period_id=1, day="Mon", class_id=2, teacher_id=1)

    def test_two_teachers_can_cover_the_same_time_in_different_classes(self):
        first = self._add(period_id=1, day="Mon", class_id=1, teacher_id=1)
        second = self._add(period_id=1, day="Mon", class_id=2, teacher_id=2)
        self.assertNotEqual(first.entry_id, second.entry_id)

    def test_new_period_with_reversed_times_is_rejected(self):
        with self.assertRaises(ConflictError):
            repo.create_week_period(
                self.db,
                class_id=1,
                period_time="10:30 AM - 10:00 AM",
                school_id=1,
                subject_id=1,
                day_of_week="Mon",
            )

    def test_update_can_keep_its_own_slot(self):
        entry = self._add(period_id=1, day="Mon")
        updated = repo.update_entry(
            self.db,
            entry,
            subject_id=2,
            teacher_id=None,
            period_start_time=None,
            period_end_time=None,
            school_id=1,
        )
        self.assertEqual(updated.subject_id, 2)

    def test_update_can_unassign_a_teacher(self):
        entry = self._add(period_id=1, day="Mon", teacher_id=1)
        updated = repo.update_entry(
            self.db,
            entry,
            subject_id=None,
            teacher_id=None,
            period_start_time=None,
            period_end_time=None,
            school_id=1,
            clear_teacher=True,
        )
        self.assertIsNone(updated.staff_id)
        # Unassigning frees the teacher for another class at that time.
        other = self._add(period_id=1, day="Mon", class_id=2, teacher_id=1)
        self.assertEqual(other.staff_id, 1)

    def test_update_can_unassign_a_subject(self):
        entry = self._add(period_id=1, day="Mon")
        updated = repo.update_entry(
            self.db,
            entry,
            subject_id=None,
            teacher_id=None,
            period_start_time=None,
            period_end_time=None,
            school_id=1,
            clear_subject=True,
        )
        self.assertIsNone(updated.subject_id)

    def test_clearing_a_teacher_still_validates_the_slot(self):
        first = self._add(period_id=1, day="Mon", teacher_id=1)
        self._add(period_id=2, day="Mon", subject_id=2, teacher_id=2)
        with self.assertRaises(ConflictError):
            # Moving onto the sibling's time is a class clash even while the
            # teacher is being cleared.
            repo.update_entry(
                self.db,
                first,
                subject_id=None,
                teacher_id=None,
                period_start_time=time(9, 45),
                period_end_time=time(10, 30),
                school_id=1,
                clear_teacher=True,
            )

    def test_update_cannot_overlap_a_sibling(self):
        first = self._add(period_id=1, day="Mon", teacher_id=1)
        self._add(period_id=2, day="Mon", subject_id=2, teacher_id=2)
        with self.assertRaises(ConflictError):
            repo.update_entry(
                self.db,
                first,
                subject_id=None,
                teacher_id=None,
                period_start_time=time(9, 30),
                period_end_time=time(10, 15),
                school_id=1,
            )

    def test_clear_schedule_keeps_shared_periods(self):
        self._add(period_id=1, day="Mon")
        self._add(period_id=2, day="Mon")
        self._add(period_id=1, day="Mon", class_id=2, teacher_id=2)
        deleted = repo.clear_class_schedule(self.db, 1, 1)
        self.assertEqual(deleted, 2)
        remaining = self.db.query(TimetableEntry).all()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].class_id, 2)
        self.assertEqual(self.db.query(Period).count(), 3)

    def test_copy_skips_filled_slots_and_is_repeatable(self):
        self._add(period_id=1, day="Mon", class_id=1, teacher_id=1)
        self._add(period_id=2, day="Mon", class_id=1, subject_id=2, teacher_id=2)

        result = repo.copy_class_schedule(self.db, 2, 1, 1)
        self.assertEqual(result["copied"], 2)
        self.assertEqual(result["skipped_existing"], 0)
        self.assertEqual(result["skipped_conflicts"], 0)
        # The source class still owns those teachers at those times, so the
        # copy keeps the lessons but leaves the teacher slot open.
        self.assertEqual(result["teacher_cleared"], 2)

        # A second copy finds every slot already filled.
        again = repo.copy_class_schedule(self.db, 2, 1, 1)
        self.assertEqual(again["copied"], 0)
        self.assertEqual(again["skipped_existing"], 2)

    def test_copy_clears_a_teacher_it_cannot_double_book(self):
        self._add(period_id=1, day="Mon", class_id=1, teacher_id=1)
        result = repo.copy_class_schedule(self.db, 2, 1, 1)
        copied = (
            self.db.query(TimetableEntry)
            .filter(TimetableEntry.class_id == 2)
            .all()
        )
        self.assertEqual(result["copied"], 1)
        self.assertEqual(result["teacher_cleared"], 1)
        self.assertEqual(len(copied), 1)
        self.assertIsNone(copied[0].staff_id)

    def test_copy_skips_a_class_time_that_is_already_taken(self):
        self._add(period_id=1, day="Mon", class_id=1, teacher_id=1)
        # Target already has an overlapping period (09:10-09:55).
        self._add(period_id=3, day="Mon", class_id=2, teacher_id=2)
        result = repo.copy_class_schedule(self.db, 2, 1, 1)
        self.assertEqual(result["copied"], 0)
        self.assertEqual(result["skipped_conflicts"], 1)

    def test_copy_from_same_class_is_rejected(self):
        with self.assertRaises(ConflictError):
            repo.copy_class_schedule(self.db, 1, 1, 1)


if __name__ == "__main__":
    unittest.main()
