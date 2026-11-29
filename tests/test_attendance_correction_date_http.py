"""HTTP contract for the target date in the admin correction queue.

The router previously returned only the request timestamp. This test drives
the real FastAPI route so the response shape is verified over JSON, not just
by calling the handler directly.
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
    Attendance,
    AttendanceCorrectionRequest,
    AttendanceSession,
    Base,
    School,
    SchoolClass,
    Staff,
    Student,
    User,
)

TABLES = [
    "schools", "users", "staff", "classes", "students",
    "attendance_sessions", "attendance", "attendance_correction_requests",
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


class AttendanceCorrectionDateHttpTests(unittest.TestCase):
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
        self.target_date = date(2026, 11, 29)
        self.db.add_all([
            School(school_id=1, name="Green Valley", address="A", pincode="1",
                   city="C", state="S", primary_contact="P", primary_email="a@x.io"),
            User(user_id=103, school_id=1, role="admin", username="admin1",
                 password_hash="x", linked_person_id=None),
            Staff(staff_id=7, school_id=1, name="Deepa Iyer", role="Teacher",
                  person_type="teacher"),
            SchoolClass(class_id=1, school_id=1, name="Grade 6"),
            Student(student_id=10, school_id=1, class_id=1, admission_no="BHA-010",
                    name="Aarav Sharma"),
        ])
        self.db.flush()
        attendance = Attendance(
            student_id=10, class_id=1, date=self.target_date, status="Absent",
            marked_by=7, workflow_status="locked",
        )
        self.db.add(attendance)
        self.db.flush()
        self.attendance_id = attendance.attendance_id
        self.db.add(AttendanceCorrectionRequest(
            school_id=1, attendance_id=self.attendance_id, student_id=10,
            requested_status="Present", reason="Bus delay", requested_by=103,
            status="pending",
        ))
        self.db.commit()
        type(self).current["user"] = CurrentUser(
            user_id=103, role="admin", school_id=1, linked_person_id=None
        )

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_correction_list_returns_the_mark_date_over_http(self):
        response = self.client.get("/attendance/corrections", params={"status": "pending"})
        self.assertEqual(response.status_code, 200)
        rows = response.json()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["attendance_id"], self.attendance_id)
        self.assertEqual(rows[0]["date"], self.target_date.isoformat())
        self.assertIn("created_at", rows[0])


if __name__ == "__main__":
    unittest.main()
