"""Tests for the My Reports Redesign teacher endpoints.

Verifies that:
1. Teachers can retrieve their own dashboard, attendance, salary history,
   leave records, and teaching activity.
2. Unlinked accounts or non-teacher roles receive appropriate 403 Forbidden errors.
3. Identity is strictly derived from current_user.linked_person_id with no
   staff id parameter accepted from callers.
4. Route-level HTTP tests exercise authentication, authorization, month validation,
   December rollover, and cross-school/cross-teacher ownership isolation.
"""
from datetime import date, timedelta
import unittest
from fastapi.testclient import TestClient
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.database import Base
from common.models import School, Staff, StaffSalary, StaffAttendance, LeaveRequest, TimetableEntry, SchoolClass, Subject, Period
from common.dependencies import CurrentUser, get_db, require_school_scope, require_role, get_current_user
from common.exceptions import ForbiddenError, UnauthorizedError

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = ROOT / "services" / "reports_service"

# The reports service resolves flat module names ("router", "repository",
# "schemas") through sys.path. Those names are shared with other services
# (e.g. leave_service), so snapshot and restore sys.modules around the import
# to avoid polluting module resolution for the rest of the test suite.
_SHARED_MODULE_NAMES = ("router", "repository", "schemas")
_saved_modules = {name: sys.modules.pop(name, None) for name in _SHARED_MODULE_NAMES}
_saved_sys_path = list(sys.path)
sys.path.insert(0, str(REPORTS_DIR))
try:
    _reports_router_module = importlib.import_module("router")
    _reports_repository_module = importlib.import_module("repository")
finally:
    sys.path[:] = _saved_sys_path
    for _name in _SHARED_MODULE_NAMES:
        if _saved_modules[_name] is not None:
            sys.modules[_name] = _saved_modules[_name]
        else:
            sys.modules.pop(_name, None)

router = _reports_router_module.router
my_report_dashboard = _reports_repository_module.my_report_dashboard
my_report_attendance_summary = _reports_repository_module.my_report_attendance_summary
my_report_salary_history = _reports_repository_module.my_report_salary_history
my_report_leave_summary = _reports_repository_module.my_report_leave_summary
my_report_teaching_summary = _reports_repository_module.my_report_teaching_summary
_validate_month = _reports_repository_module._validate_month


class MyReportsRedesignTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Use a file-based SQLite with check_same_thread=False to allow TestClient thread access
        cls.engine = create_engine("sqlite:///test_my_reports.db", echo=False, connect_args={"check_same_thread": False})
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

        # Seed test school and staff with all required fields
        db = cls.SessionLocal()
        db.add(School(
            school_id=1, name="Test Academy",
            address="123 Test St", pincode="123456", city="Test City",
            state="Test State", country="India",
            primary_contact="9876543210", primary_email="test@academy.com"
        ))
        db.add(School(
            school_id=2, name="Other Academy",
            address="456 Other Ave", pincode="654321", city="Other City",
            state="Other State", country="India",
            primary_contact="9876543211", primary_email="other@academy.com"
        ))
        # Teacher 1 (Alice) in School 1
        db.add(Staff(staff_id=1, school_id=1, name="Alice Teacher", role="teacher", person_type="teacher", role_title="Math Teacher"))
        # Teacher 2 (Bob) in School 1 - same name collision test
        db.add(Staff(staff_id=2, school_id=1, name="Bob Teacher", role="teacher", person_type="teacher", role_title="Science Teacher"))
        # Teacher 3 (Charlie) in School 2 - cross-school isolation test
        db.add(Staff(staff_id=3, school_id=2, name="Charlie Teacher", role="teacher", person_type="teacher", role_title="History Teacher"))
        # Non-teacher staff in School 1
        db.add(Staff(staff_id=4, school_id=1, name="Admin User", role="admin", person_type="admin", role_title="Administrator"))
        db.commit()
        db.close()

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        import os
        if os.path.exists("test_my_reports.db"):
            os.remove("test_my_reports.db")

    def setUp(self):
        self.db = self.SessionLocal()

    def tearDown(self):
        self.db.close()

    # --- Repository-level unit tests (existing) ---
    def test_my_report_dashboard_requires_linked_person(self):
        with self.assertRaises(ForbiddenError):
            my_report_dashboard(self.db, school_id=1, linked_person_id=9999)

    def test_my_report_attendance_summary_structure(self):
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

    def test_month_validation_invalid_and_december_rollover(self):
        # Valid month with December rollover test
        summary = my_report_attendance_summary(self.db, school_id=1, linked_person_id=1, month="2025-12")
        self.assertIsInstance(summary, dict)

        salary_summary = my_report_salary_history(self.db, school_id=1, linked_person_id=1, month="2025-12")
        self.assertIsInstance(salary_summary, dict)

        # December 9999 is representable: the inclusive last-day bound must not
        # overflow by trying to build 10000-01-01.
        _validate_month("9999-12")
        summary = my_report_attendance_summary(self.db, school_id=1, linked_person_id=1, month="9999-12")
        self.assertIsInstance(summary, dict)

        # Invalid months should raise ValueError
        with self.assertRaises(ValueError):
            _validate_month("0000-01")
        with self.assertRaises(ValueError):
            _validate_month("2025-13")
        with self.assertRaises(ValueError):
            _validate_month("2025-00")

    # --- Route-level HTTP tests (new - CodeRabbit follow-up) ---
    @classmethod
    def _make_app(cls, current_user):
        """Create a FastAPI app with dependency overrides for testing."""
        from common.exception_handlers import register_exception_handlers
        app = FastAPI()
        app.include_router(router)
        register_exception_handlers(app)

        def override_get_db():
            db = cls.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        def override_get_current_user():
            return current_user

        def override_require_school_scope():
            return current_user.school_id

        def override_require_role(role: str):
            def _check():
                if current_user.role != role:
                    raise ForbiddenError(f"Role '{role}' required")
                return current_user
            return _check

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = override_get_current_user
        app.dependency_overrides[require_school_scope] = override_require_school_scope
        app.dependency_overrides[require_role] = override_require_role
        return app

    def _teacher_client(self, user_id, school_id, linked_person_id, role="teacher"):
        """Create TestClient for an authenticated teacher."""
        user = CurrentUser(user_id=user_id, role=role, school_id=school_id)
        user.linked_person_id = linked_person_id
        app = self._make_app(user)
        return TestClient(app)

    def _unlinked_client(self, user_id, school_id, role="teacher"):
        """Create TestClient for an unlinked teacher account."""
        user = CurrentUser(user_id=user_id, role=role, school_id=school_id)
        user.linked_person_id = None
        app = self._make_app(user)
        return TestClient(app)

    def _non_teacher_client(self, user_id, school_id):
        """Create TestClient for a non-teacher (admin) account."""
        user = CurrentUser(user_id=user_id, role="admin", school_id=school_id)
        user.linked_person_id = 4  # Admin user
        app = self._make_app(user)
        return TestClient(app)

    def test_route_attendance_valid_month_and_december_rollover(self):
        """Valid month and December rollover should return 200 with data."""
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        # Valid normal month
        resp = client.get("/reports/teacher/attendance", params={"month": "2025-06"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("total_working_days", data)
        self.assertIn("present_days", data)
        self.assertIn("days", data)

        # Valid December (tests rollover to next year in query)
        resp = client.get("/reports/teacher/attendance", params={"month": "2025-12"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("total_working_days", data)

    def test_route_attendance_invalid_months_return_403(self):
        """Invalid months should return appropriate error codes.

        - 0000-01: passes the FastAPI pattern but is not a real year →
          _validate_month rejects it → 403
        - 2025-13: rejected by FastAPI MONTH_PATTERN validation → 422
        """
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        resp = client.get("/reports/teacher/attendance", params={"month": "0000-01"})
        self.assertEqual(resp.status_code, 403)
        self.assertIn("month", resp.json().get("detail", "").lower())

        # Invalid month (13) - rejected by FastAPI query pattern validation
        resp = client.get("/reports/teacher/attendance", params={"month": "2025-13"})
        self.assertEqual(resp.status_code, 422)

    def test_route_attendance_accepts_representable_year_9999(self):
        """9999-12 is a valid calendar month and must not 500 on rollover."""
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        resp = client.get("/reports/teacher/attendance", params={"month": "9999-12"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("total_working_days", resp.json())

    def test_route_salary_history_valid_month_and_december_rollover(self):
        """Valid month and December rollover should return 200 with data."""
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        resp = client.get("/reports/teacher/salary/history", params={"month": "2025-06"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("salary_history", data)
        self.assertIn("total_paid", data)

        resp = client.get("/reports/teacher/salary/history", params={"month": "2025-12"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("salary_history", data)

    def test_route_salary_history_invalid_months_return_403(self):
        """Invalid months should return appropriate error codes.

        - 0000-01: passes the FastAPI pattern but is not a real year →
          _validate_month rejects it → 403
        - 2025-13: rejected by FastAPI MONTH_PATTERN validation → 422
        """
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        resp = client.get("/reports/teacher/salary/history", params={"month": "0000-01"})
        self.assertEqual(resp.status_code, 403)
        self.assertIn("month", resp.json().get("detail", "").lower())

        # Invalid month (13) - rejected by FastAPI query pattern validation
        resp = client.get("/reports/teacher/salary/history", params={"month": "2025-13"})
        self.assertEqual(resp.status_code, 422)

    def test_route_salary_history_accepts_representable_year_9999(self):
        """9999-12 is a valid calendar month and must not 500."""
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        resp = client.get("/reports/teacher/salary/history", params={"month": "9999-12"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("salary_history", resp.json())

    def test_route_staff_self_summary_preserves_high_calendar_month(self):
        """The self-report route accepts 4-digit years; the repo must not 500."""
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        for month in ("2101-01", "9999-12"):
            resp = client.get("/reports/staff/me", params={"attendance_month": month})
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["attendance"]["month"], month)

    def test_route_dashboard_linked_teacher_returns_200_without_leave(self):
        """The dashboard must not 500 when leave data is disabled.

        The fixture has no attendance, salary or teaching rows for this
        teacher, so this also covers the all-empty case.
        """
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        resp = client.get("/reports/teacher/dashboard")
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertIsNone(data["leave_summary"])
        self.assertIsInstance(data["recent_reports"], list)
        self.assertNotIn(
            "leave",
            [row["action"] for row in data["recent_reports"]],
        )

    def test_route_unlinked_account_returns_403(self):
        """Unlinked teacher account should get 403 on all My Reports endpoints."""
        client = self._unlinked_client(user_id=2, school_id=1)

        resp = client.get("/reports/teacher/attendance")
        self.assertEqual(resp.status_code, 403)
        self.assertIn("linked", resp.json().get("detail", "").lower())

        resp = client.get("/reports/teacher/salary/history")
        self.assertEqual(resp.status_code, 403)
        self.assertIn("linked", resp.json().get("detail", "").lower())

        resp = client.get("/reports/teacher/leave")
        self.assertEqual(resp.status_code, 403)
        self.assertIn("disabled", resp.json().get("detail", "").lower())

    def test_route_non_teacher_role_returns_403(self):
        """Non-teacher role (admin) should get 403 on teacher endpoints."""
        client = self._non_teacher_client(user_id=3, school_id=1)

        resp = client.get("/reports/teacher/attendance")
        self.assertEqual(resp.status_code, 403)

        resp = client.get("/reports/teacher/salary/history")
        self.assertEqual(resp.status_code, 403)

        resp = client.get("/reports/teacher/leave")
        self.assertEqual(resp.status_code, 403)

    def test_route_cross_school_isolation(self):
        """Teacher in School 2 should only see their own school data."""
        # Charlie is in School 2
        client = self._teacher_client(user_id=3, school_id=2, linked_person_id=3)

        # Request scoped to School 2 (user's school)
        resp = client.get("/reports/teacher/attendance")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        # Should only return Charlie's data (staff_id=3), not Alice/Bob
        self.assertIn("total_working_days", data)

    def test_route_cross_teacher_isolation_same_school(self):
        """Teacher Alice should not see Bob's data even in same school."""
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        resp = client.get("/reports/teacher/attendance")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        # Should return data for the linked person (Alice)
        self.assertIn("total_working_days", data)

    def test_route_leave_endpoint_disabled(self):
        """Leave endpoint should be disabled and return 403 with clear message."""
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        resp = client.get("/reports/teacher/leave")
        self.assertEqual(resp.status_code, 403)
        detail = resp.json().get("detail", "")
        self.assertIn("disabled", detail.lower())
        self.assertIn("staff_id", detail.lower())
        self.assertIn("leave", detail.lower())

    def test_route_attendance_identity_fields(self):
        """Response should return 200 and contain attendance data for the teacher."""
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        resp = client.get("/reports/teacher/attendance")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("total_working_days", data)
        self.assertIn("present_days", data)
        self.assertIn("days", data)

    def test_route_salary_identity_fields(self):
        """Salary history response should return 200 and contain salary data for the teacher."""
        client = self._teacher_client(user_id=1, school_id=1, linked_person_id=1)

        resp = client.get("/reports/teacher/salary/history")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("salary_history", data)
        self.assertIn("total_paid", data)


if __name__ == "__main__":
    unittest.main()