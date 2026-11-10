"""Holiday categories, conflict reporting, and effective day schedules.

The holiday redesign adds presentation fields and an advisory conflict lookup,
and resolves a date's effective timetable without ever touching the recurring
template. These tests pin that behaviour at the repository layer so the API is
not the only place it can be checked.
"""
import unittest
from datetime import date, datetime, time

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from common.models import (
    AcademicEvent,
    AcademicYear,
    Base,
    Examination,
    ExaminationSession,
    ExaminationType,
    Holiday,
    Period,
    SchoolClass,
    Subject,
    TimetableEntry,
)
import services.academics_service.repository as academics_repo
import services.timetable_service.repository as timetable_repo

TABLES = [
    "academic_events",
    "academic_years",
    "examination_sessions",
    "examinations",
    "examination_types",
    "subjects",
    "timetable_entries",
    "periods",
    "classes",
    "holidays",
]


def _sqlite_helpers(dbapi_connection, connection_record):
    dbapi_connection.create_function("now", 0, lambda: datetime.now().isoformat())
    dbapi_connection.create_function("timezone", 2, lambda zone, ts: ts)


class _HolidayDb:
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
        self.db.add_all(
            [
                SchoolClass(class_id=1, school_id=1, name="Grade 6"),
                Subject(subject_id=1, school_id=1, name="Mathematics"),
                Period(period_id=1, period_no=1, period_time="08:00 AM - 08:45 AM"),
                Period(period_id=2, period_no=2, period_time="08:45 AM - 09:30 AM"),
                AcademicYear(
                    year_id=1,
                    school_id=1,
                    name="2026-27",
                    start_date=date(2026, 6, 1),
                    end_date=date(2027, 5, 31),
                ),
                ExaminationType(type_id=1, school_id=1, name="Term"),
                Examination(
                    exam_id=1,
                    school_id=1,
                    type_id=1,
                    year_id=1,
                    name="Mid-Term Examination",
                    status="draft",
                ),
            ]
        )
        self.db.commit()

    def tearDown(self):
        self.db.rollback()
        self.db.close()


class HolidayCategoryTests(_HolidayDb, unittest.TestCase):
    def test_category_and_description_are_copied_to_every_day_of_a_span(self):
        rows = academics_repo.create_holiday_range(
            self.db,
            1,
            "Winter Break",
            date(2026, 12, 28),
            date(2027, 1, 2),
            category="vacation",
            description="Mid-year winter vacation",
        )
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(row.category == "vacation" for row in rows))
        self.assertTrue(all(row.description == "Mid-year winter vacation" for row in rows))

    def test_category_defaults_to_none_for_backward_compatible_writes(self):
        holiday = academics_repo.create_holiday(self.db, 1, "Holi", date(2027, 3, 22))
        self.assertIsNone(holiday.category)

    def test_list_holidays_filters_by_category_and_inclusive_dates(self):
        academics_repo.create_holiday(
            self.db, 1, "Diwali", date(2026, 11, 8), category="religious"
        )
        academics_repo.create_holiday(
            self.db, 1, "Winter Break", date(2026, 12, 28), category="vacation"
        )
        religious = academics_repo.list_holidays(self.db, 1, category="religious")
        self.assertEqual([row.occasion for row in religious], ["Diwali"])

        window = academics_repo.list_holidays(
            self.db, 1, start_date=date(2026, 12, 1), end_date=date(2026, 12, 31)
        )
        self.assertEqual([row.occasion for row in window], ["Winter Break"])

    def test_list_holidays_by_academic_year_keeps_a_boundary_span(self):
        academics_repo.create_holiday_range(
            self.db,
            1,
            "Winter Break",
            date(2026, 12, 28),
            date(2027, 1, 2),
            category="vacation",
        )
        rows = academics_repo.list_holidays(self.db, 1, year_id=1)
        self.assertEqual(len(rows), 6)

    def test_update_range_can_change_category_and_description(self):
        row = academics_repo.create_holiday(
            self.db, 1, "Sports Day", date(2026, 9, 12), category="other"
        )
        updated = academics_repo.update_holiday_range(
            self.db,
            row,
            None,
            None,
            None,
            category="school_event",
            description="Annual sports day",
        )
        self.assertEqual(updated[0].category, "school_event")
        self.assertEqual(updated[0].description, "Annual sports day")


class HolidayConflictTests(_HolidayDb, unittest.TestCase):
    def setUp(self):
        super().setUp()
        academics_repo.create_holiday(
            self.db, 1, "New Year", date(2027, 1, 1), category="national"
        )
        self.db.add_all(
            [
                AcademicEvent(
                    event_id=1,
                    school_id=1,
                    year_id=1,
                    event_type="other",
                    title="Annual Sports Day",
                    start_date=date(2026, 12, 30),
                    end_date=date(2026, 12, 30),
                ),
                AcademicEvent(
                    event_id=2,
                    school_id=1,
                    year_id=1,
                    event_type="exam_period",
                    title="Unit Test II",
                    start_date=date(2027, 1, 2),
                    end_date=date(2027, 1, 8),
                ),
                ExaminationSession(
                    session_id=1,
                    exam_id=1,
                    class_id=1,
                    subject_id=1,
                    date=date(2026, 12, 30),
                    start_time=time(9, 0),
                    end_time=time(11, 0),
                    max_marks=100,
                ),
            ]
        )
        self.db.commit()

    def test_conflicts_report_holidays_events_and_examinations_without_changing_them(self):
        result = academics_repo.holiday_conflicts(
            self.db, 1, date(2026, 12, 28), date(2027, 1, 2)
        )
        self.assertEqual([row["occasion"] for row in result["holidays"]], ["New Year"])
        self.assertEqual(
            [row["title"] for row in result["academic_events"]],
            ["Annual Sports Day", "Unit Test II"],
        )
        self.assertEqual(len(result["examination_sessions"]), 1)
        self.assertEqual(
            result["examination_sessions"][0]["examination"],
            "Mid-Term Examination",
        )
        # The events and sessions still exist untouched.
        self.assertEqual(self.db.query(AcademicEvent).count(), 2)
        self.assertEqual(self.db.query(ExaminationSession).count(), 1)

    def test_a_span_without_overlaps_reports_nothing(self):
        result = academics_repo.holiday_conflicts(
            self.db, 1, date(2027, 2, 1), date(2027, 2, 3)
        )
        self.assertEqual(result["holidays"], [])
        self.assertEqual(result["academic_events"], [])
        self.assertEqual(result["examination_sessions"], [])

    def test_editing_a_holiday_does_not_report_itself(self):
        break_row = academics_repo.create_holiday_range(
            self.db,
            1,
            "Winter Break",
            date(2026, 12, 28),
            date(2026, 12, 31),
            category="vacation",
        )[0]
        result = academics_repo.holiday_conflicts(
            self.db,
            1,
            date(2026, 12, 28),
            date(2026, 12, 31),
            exclude_holiday_id=break_row.holiday_id,
        )
        self.assertEqual(result["holidays"], [])


class EffectiveDayTimetableTests(_HolidayDb, unittest.TestCase):
    def _entry(self, day: str, entry_id: int, override: bool = False, period_id: int = 1):
        return TimetableEntry(
            entry_id=entry_id,
            school_id=1,
            class_id=1,
            day_of_week=day,
            period_id=period_id,
            period_start_time=time(8, 0),
            period_end_time=time(8, 45),
            subject_id=1,
            is_holiday_override=override,
        )

    def test_a_holiday_pauses_lessons_but_keeps_the_template(self):
        self.db.add_all([self._entry("Mon", 1)])
        self.db.commit()
        academics_repo.create_holiday(
            self.db, 1, "Winter Break", date(2026, 12, 28), category="vacation"
        )

        day = timetable_repo.get_class_day(self.db, 1, 1, date(2026, 12, 28))
        self.assertTrue(day["is_holiday"])
        self.assertFalse(day["is_school_day"])
        self.assertEqual(day["holiday_name"], "Winter Break")
        self.assertEqual(len(day["regular_entries"]), 1)
        self.assertEqual(day["active_entries"], [])

        # The template still resolves for the same weekday outside the holiday.
        normal = timetable_repo.get_class_day(self.db, 1, 1, date(2026, 12, 21))
        self.assertFalse(normal["is_holiday"])
        self.assertEqual(len(normal["active_entries"]), 1)

    def test_an_explicit_holiday_override_still_runs(self):
        self.db.add_all([self._entry("Mon", 1), self._entry("Mon", 2, override=True, period_id=2)])
        self.db.commit()
        academics_repo.create_holiday(
            self.db, 1, "Holiday", date(2026, 12, 28), category="other"
        )
        day = timetable_repo.get_class_day(self.db, 1, 1, date(2026, 12, 28))
        self.assertEqual(len(day["regular_entries"]), 2)
        self.assertEqual([row.entry_id for row in day["active_entries"]], [2])

    def test_academic_events_are_reported_with_the_day(self):
        self.db.add(
            AcademicEvent(
                event_id=3,
                school_id=1,
                year_id=1,
                event_type="exam_period",
                title="Unit Test II",
                start_date=date(2027, 1, 5),
                end_date=date(2027, 1, 8),
            )
        )
        self.db.commit()
        day = timetable_repo.get_class_day(self.db, 1, 1, date(2027, 1, 6))
        self.assertEqual(
            [row["title"] for row in day["academic_events"]], ["Unit Test II"]
        )

    def test_week_payload_exposes_is_school_day(self):
        academics_repo.create_holiday(
            self.db, 1, "Holiday", date(2026, 12, 30), category="other"
        )
        week = timetable_repo.get_class_week(self.db, 1, 1, date(2026, 12, 28))
        by_date = {row["date"]: row for row in week["days"]}
        self.assertTrue(by_date[date(2026, 12, 30)]["is_holiday"])
        self.assertFalse(by_date[date(2026, 12, 30)]["is_school_day"])
        self.assertTrue(by_date[date(2026, 12, 31)]["is_school_day"])
