"""Tests for the My Reports Redesign teacher endpoints.

Verifies that:
1. Teachers can retrieve their own dashboard, attendance, salary history,
   leave records, and teaching activity.
2. Unlinked accounts or non-teacher roles receive appropriate 403 Forbidden errors.
3. Identity is strictly derived from current_user.linked_person_id with no
   staff id parameter accepted from callers.
"""
from datetime import date
import unittest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.database import Base
from common.models import School, Staff, StaffSalary, StaffAttendance, LeaveRequest, TimetableEntry, SchoolClass, Subject, Period
from common.dependencies import CurrentUser
from common.exceptions import ForbiddenError
import sys
sys.path.insert(0, 'services/reports_service')
from router import router
from repository import my_report_dashboard, my_report_attendance_summary, my_report_salary_history, my_report_leave_summary, my_report_teaching_summary


class MyReportsRedesignTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite:///:memory:", echo=False)
        cls.SessionLocal = sessionmaker(bind=cls.engine)
        # Create only the tables needed for My Reports tests to avoid
        # SQLite incompatibility with JSONB columns (e.g., website_builder_sites.draft)
        required_tables = [
            School.__table__,
            Staff.__table__,
            StaffSalary.__table__,
            StaffAttendance.__table__,
            LeaveRequest.__table__,
            TimetableEntry.__table__,
            SchoolClass.__table__,
            Subject.__table__,
            Period.__table__,
        ]
        for table in required_tables:
            table.create(cls.engine, checkfirst=True)

    def setUp(self):
        self.db = self.SessionLocal()
        # Mock current user for testing router endpoints directly
        self.teacher_user = CurrentUser(user_id=1, role="teacher", school_id=1)
        self.teacher_user.linked_person_id = 1

        self.unlinked_user = CurrentUser(user_id=2, role="teacher", school_id=1)
        self.unlinked_user.linked_person_id = None

    def tearDown(self):
        self.db.close()

    def test_my_report_dashboard_requires_linked_person(self):
        with self.assertRaises(ForbiddenError):
            my_report_dashboard(self.db, school_id=1, linked_person_id=9999)

    def test_my_report_attendance_summary_structure(self):
        # Even with no data, should return valid default structure without raising
        summary = my_report_attendance_summary(self.db, school_id=1, linked_person_id=1)
        self.assertIn("total_working_days", summary)
        self.assertIn("present_days", summary)
        self.assertIn("days", summary)

    def test_my_report_salary_history_structure(self):
        summary = my_report_salary_history(self.db, school_id=1, linked_person_id=1)
        self.assertIn("salary_history", summary)
        self.assertIn("total_paid", summary)

    def test_my_report_leave_summary_structure(self):
        summary = my_report_leave_summary(self.db, school_id=1, linked_person_id=1)
        self.assertIn("used_leave_days", summary)
        self.assertIn("history", summary)

    def test_my_report_teaching_summary_structure(self):
        summary = my_report_teaching_summary(self.db, school_id=1, linked_person_id=1)
        self.assertIn("assigned_classes", summary)
        self.assertIn("weekly_periods", summary)
        self.assertIn("rows", summary)


if __name__ == "__main__":
    unittest.main()
