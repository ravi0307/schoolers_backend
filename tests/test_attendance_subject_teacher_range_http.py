"""HTTP proof that assigned Subject Teachers can read class attendance.

The teacher workspace renders the monthly roll-up from
``GET /attendance/classes/{class_id}/range``. A subject-only assignment was
previously rejected by the report scope with 403 even though the same teacher
was allowed to read the daily sheet, leaving the page blank with an error
banner. This drives the real FastAPI route to pin the read-only grant.
"""
import importlib
import sys
import unittest
from datetime import date

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from common.database import get_db
from common.dependencies import CurrentUser, get_current_user
from common.exception_handlers import register_exception_handlers
from common.models import (
    AcademicYear,
    Base,
    ClassTeacherAssignment,
    School,
    SchoolClass,
    Staff,
    Student,
    TeacherClassSubject,
    User,
)

TABLES = [
    "schools", "users", "staff", "classes", "students",
    "teacher_class_subjects", "class_teacher_assignments", "academic_years",
    "attendance_sessions", "attendance",
]


def _load_attendance_router():
    """Import the router with the bare service-local imports it expects."""
    path = "services/attendance_service"
    sys.path.insert(0, path)
    try:
        for name in ("repository", "schemas", "bulk"):
            sys.modules.pop(name, None)
        return importlib.import_module("services.attendance_service.router")
    finally:
        sys.path.pop(0)
        for name in ("repository", "schemas", "bulk"):
            sys.modules.pop(name, None)


class AttendanceSubjectTeacherRangeHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(
            cls.engine,
            tables=[Base.metadata.tables[name] for name in TABLES],
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)
        router = _load_attendance_router()
        cls.app = FastAPI()
        cls.app.include_router(router.router)
        register_exception_handlers(cls.app)
        cls.current = {"user": None}
        cls.app.dependency_overrides[get_db] = lambda: cls._session
        cls.app.dependency_overrides[get_current_user] = lambda: cls.current["user"]
        cls.client = TestClient(cls.app)

    def setUp(self):
        self.db = self.Session()
        type(self)._session = self.db
        for name in reversed(TABLES):
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self.db.add_all([
            School(school_id=1, name="Blue Horizon", address="A", pincode="1",
                   city="C", state="S", primary_contact="P", primary_email="a@x.io"),
            AcademicYear(year_id=1, school_id=1, name="2026-27",
                         start_date=date(2026, 6, 1), end_date=date(2027, 5, 31),
                         is_active=True),
            User(user_id=281, school_id=1, role="teacher", username="deepa.iyer",
                 password_hash="x", linked_person_id=6),
            Staff(staff_id=6, school_id=1, name="Deepa Iyer", role="Teacher",
                  person_type="teacher"),
            SchoolClass(class_id=1, school_id=1, name="Grade 1"),
            SchoolClass(class_id=2, school_id=1, name="Grade 2"),
            SchoolClass(class_id=3, school_id=1, name="Grade 3",
                        class_teacher_staff_id=9),
            Student(student_id=10, school_id=1, class_id=1, admission_no="BHA-010",
                    name="Aarav Sharma"),
            # Subject-only assignments in two classes; class 3 belongs to
            # another teacher and must stay outside this teacher's read scope.
            TeacherClassSubject(staff_id=6, class_id=1, subject_id=4, is_active=True),
            TeacherClassSubject(staff_id=6, class_id=2, subject_id=7, is_active=True),
        ])
        self.db.commit()
        type(self).current["user"] = CurrentUser(
            user_id=281, role="teacher", school_id=1, linked_person_id=6
        )

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_assigned_classes_return_rollups_and_unassigned_class_is_403(self):
        params = {"date_from": "2026-11-01", "date_to": "2026-11-29"}
        for class_id in (1, 2):
            response = self.client.get(
                f"/attendance/classes/{class_id}/range", params=params
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["class_id"], class_id)
            self.assertEqual(body["date_from"], params["date_from"])
            self.assertEqual(body["date_to"], params["date_to"])

        forbidden = self.client.get("/attendance/classes/3/range", params=params)
        self.assertEqual(forbidden.status_code, 403, forbidden.text)

    def test_assigned_class_sheet_and_summary_are_readable(self):
        sheet = self.client.get(
            "/attendance/classes/1/sheet", params={"date": "2026-11-29"}
        )
        self.assertEqual(sheet.status_code, 200, sheet.text)
        self.assertEqual([row["student_id"] for row in sheet.json()], [10])

        summary = self.client.get(
            "/attendance/class/1/summary", params={"date": "2026-11-29"}
        )
        self.assertEqual(summary.status_code, 200, summary.text)
        self.assertEqual(summary.json()["class_id"], 1)


if __name__ == "__main__":
    unittest.main()
