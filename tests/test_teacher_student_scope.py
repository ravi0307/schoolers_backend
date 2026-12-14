"""Teacher Portal student directory / profile scope tests.

The teacher endpoints must derive school and staff identity from the JWT,
restrict rows to current class responsibilities, hide family and identity data,
and keep unrelated read endpoints from becoming an authorization bypass.
"""
import importlib
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from common.database import get_db
from common.dependencies import CurrentUser, get_current_user
from common.exception_handlers import register_exception_handlers
from common.exceptions import ForbiddenError, NotFoundError
from common.models import (
    AcademicYear, Attendance, Base, ClassEnrollment, ClassSubject,
    ClassTeacherAssignment, Mark, Parent, ParentStudent, School, SchoolClass,
    Staff, Student, Subject, TeacherClassSubject,
)

TABLES = [
    "schools", "staff", "classes", "students", "subjects", "academic_years",
    "teacher_class_subjects", "class_teacher_assignments", "teacher_permissions",
    "class_subjects", "class_enrollments", "parents", "parent_student",
    "attendance", "marks", "users",
]

SAFE_FIELDS = {
    "student_id", "school_id", "class_id", "class_name", "admission_no",
    "roll_number", "name", "date_of_birth", "gender", "photo_url",
    "present_today", "attendance_status", "is_active",
}
FORBIDDEN_FIELDS = {
    "aadhaar_number", "birth_certificate_number", "documents",
    "parent_id", "parent_name", "parent_phone", "parent_email",
    "parent_address", "parent_emergency_number",
}


def _load_router(package: str):
    """Load a service router with its flat `import repository` resolution."""
    path = f"services/{package}"
    sys.path.insert(0, path)
    try:
        for name in ("repository", "schemas", "bulk"):
            sys.modules.pop(name, None)
        return importlib.import_module(f"services.{package}.router")
    finally:
        sys.path.pop(0)
        for name in ("repository", "schemas", "bulk"):
            sys.modules.pop(name, None)


class TeacherStudentScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(cls.engine, "connect")
        def _sqlite_helpers(dbapi_connection, _record):
            dbapi_connection.create_function(
                "now", 0, lambda: datetime.now().isoformat()
            )
            dbapi_connection.create_function(
                "timezone", 2, lambda _zone, stamp: stamp
            )

        Base.metadata.create_all(
            cls.engine,
            tables=[Base.metadata.tables[name] for name in TABLES],
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)
        cls.people_router = _load_router("people_service")
        cls.reports_router = _load_router("reports_service")
        cls.attendance_router = _load_router("attendance_service")
        cls.marks_router = _load_router("marks_service")

        cls.app = FastAPI()
        cls.app.include_router(cls.people_router.router)
        register_exception_handlers(cls.app)
        cls.current = {"user": None}
        cls.app.dependency_overrides[get_db] = lambda: cls._session
        cls.app.dependency_overrides[get_current_user] = lambda: cls.current["user"]

    def setUp(self):
        self.db = self.Session()
        type(self)._session = self.db
        for name in reversed(TABLES):
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self.today = datetime.now().date()
        self._seed()

        self.teacher7 = CurrentUser(101, "teacher", 1, 7)     # class teacher + maths
        self.teacher8 = CurrentUser(102, "teacher", 1, 8)     # science in 8-B
        self.teacher9 = CurrentUser(103, "teacher", 2, 9)     # other school
        self.teacher10 = CurrentUser(104, "teacher", 1, 10)   # no responsibilities
        self.teacher11 = CurrentUser(105, "teacher", 1, 11)   # expired assignment
        self.teacher12 = CurrentUser(106, "teacher", 1, 12)   # deactivated class teacher
        self.admin1 = CurrentUser(201, "admin", 1, None)
        self.admin2 = CurrentUser(202, "admin", 2, None)

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    @classmethod
    def tearDownClass(cls):
        cls.app.dependency_overrides.clear()
        cls.engine.dispose()

    def _seed(self):
        db = self.db
        db.add_all([
            School(school_id=1, name="Green Valley", address="A", pincode="1",
                   city="C", state="S", primary_contact="P", primary_email="a@x.io",
                   examinations_enabled=True, marking_system="grades"),
            School(school_id=2, name="Other School", address="B", pincode="2",
                   city="D", state="S", primary_contact="Q", primary_email="b@x.io",
                   examinations_enabled=True, marking_system="grades"),
            Staff(staff_id=7, school_id=1, name="Deepa Iyer", role="Teacher", person_type="teacher"),
            Staff(staff_id=8, school_id=1, name="Arun Rao", role="Teacher", person_type="teacher"),
            Staff(staff_id=9, school_id=2, name="Foreign Teacher", role="Teacher", person_type="teacher"),
            Staff(staff_id=10, school_id=1, name="No Classes", role="Teacher", person_type="teacher"),
            Staff(staff_id=11, school_id=1, name="Expired Teacher", role="Teacher", person_type="teacher"),
            Staff(staff_id=12, school_id=1, name="Former Class Teacher", role="Teacher", person_type="teacher"),
            SchoolClass(class_id=1, school_id=1, name="8-A"),
            SchoolClass(class_id=2, school_id=1, name="8-B", class_teacher_staff_id=12),
            SchoolClass(class_id=3, school_id=1, name="8-C"),
            SchoolClass(class_id=9, school_id=2, name="9-A"),
            Student(student_id=1, school_id=1, class_id=1, admission_no="A1", name="Riya",
                    aadhaar_number="secret-aadhaar", birth_certificate_number="secret-cert"),
            Student(student_id=2, school_id=1, class_id=1, admission_no="A2", name="Dev"),
            Student(student_id=5, school_id=1, class_id=1, admission_no="A5", name="Meera"),
            Student(student_id=3, school_id=1, class_id=2, admission_no="A3", name="Una"),
            Student(student_id=4, school_id=1, class_id=3, admission_no="A4", name="Kabir"),
            Student(student_id=9, school_id=2, class_id=9, admission_no="B1", name="Zara"),
            Parent(parent_id=225, school_id=1, name="Mrs Sinha", phone="9000000001",
                   email="parent@example.com", address="Secret address", emergency_number="9000000002"),
            ParentStudent(parent_id=225, student_id=1),
            Subject(subject_id=3, school_id=1, name="Maths"),
            Subject(subject_id=4, school_id=1, name="Science"),
            Subject(subject_id=9, school_id=2, name="Robotics"),
            ClassSubject(class_id=1, subject_id=3),
            ClassSubject(class_id=1, subject_id=4),
            ClassSubject(class_id=2, subject_id=4),
            AcademicYear(year_id=1, school_id=1, name="2026-27",
                         start_date=self.today - timedelta(days=60),
                         end_date=self.today + timedelta(days=200), is_active=True),
            ClassTeacherAssignment(school_id=1, staff_id=7, class_id=1,
                                   academic_year_id=1, responsibility_type="primary"),
            # An explicit deactivated record must suppress the legacy pointer.
            ClassTeacherAssignment(school_id=1, staff_id=12, class_id=2,
                                   academic_year_id=1, is_active=False),
            TeacherClassSubject(staff_id=7, class_id=1, subject_id=3),
            TeacherClassSubject(staff_id=8, class_id=2, subject_id=4),
            TeacherClassSubject(staff_id=8, class_id=1, subject_id=4, is_active=False),
            TeacherClassSubject(staff_id=9, class_id=9, subject_id=9),
            TeacherClassSubject(staff_id=11, class_id=3, subject_id=3,
                                valid_from=self.today - timedelta(days=30),
                                valid_to=self.today - timedelta(days=1)),
        ])
        db.add_all([
            ClassEnrollment(student_id=sid, class_id=cid, academic_year_id=1,
                            status="enrolled")
            for sid, cid in ((1, 1), (2, 1), (5, 1), (3, 2), (4, 3))
        ])
        db.add_all([
            Attendance(student_id=1, class_id=1, date=self.today, status="Present"),
            Attendance(student_id=2, class_id=1, date=self.today, status="Absent"),
            Attendance(student_id=1, class_id=1,
                       date=self.today - timedelta(days=1), status="Present"),
            Attendance(student_id=2, class_id=1,
                       date=self.today - timedelta(days=1), status="Absent"),
        ])
        db.add_all([
            Mark(student_id=sid, subject_id=subid, term="Term 1", score=score,
                 max_marks=100, result_format="marks",
                 workflow_status="published", is_withheld=False)
            for sid, subid, score in (
                (1, 3, 80), (1, 4, 70), (3, 4, 90), (3, 3, 60),
            )
        ])
        db.commit()

    def _as(self, user):
        type(self).current["user"] = user
        return TestClient(self.app)

    # ---- Student directory ---------------------------------------------------
    def test_class_teacher_sees_only_class_students_and_no_sensitive_fields(self):
        resp = self._as(self.teacher7).get("/teacher/me/students")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers["cache-control"], "no-store")
        body = resp.json()
        self.assertEqual({row["student_id"] for row in body["students"]}, {1, 2, 5})
        self.assertEqual(body["total"], 3)
        self.assertEqual(body["summary"]["my_classes"], 1)
        self.assertEqual(body["summary"]["total_students"], 3)
        self.assertEqual(body["summary"]["average_attendance"], 50.0)
        self.assertIsNone(body["summary"]["class_average"])
        for row in body["students"]:
            self.assertEqual(set(row), SAFE_FIELDS)
            self.assertFalse(FORBIDDEN_FIELDS & set(row))

    def test_subject_teacher_sees_only_assigned_class(self):
        resp = self._as(self.teacher8).get("/teacher/me/students")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual([row["student_id"] for row in body["students"]], [3])
        self.assertEqual(body["summary"]["my_classes"], 1)
        self.assertIsNone(body["summary"]["average_attendance"])

    def test_no_responsibilities_returns_empty_directory(self):
        for user in (self.teacher10, self.teacher11, self.teacher12):
            with self.subTest(staff_id=user.linked_person_id):
                resp = self._as(user).get("/teacher/me/students")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["students"], [])
                self.assertEqual(body["total"], 0)
                self.assertEqual(body["summary"], {
                    "my_classes": 0, "total_students": 0,
                    "average_attendance": None, "class_average": None,
                })

    def test_search_attendance_filter_and_pagination_are_server_side(self):
        client = self._as(self.teacher7)
        resp = client.get("/teacher/me/students", params={"search": "ri"})
        body = resp.json()
        self.assertEqual([row["student_id"] for row in body["students"]], [1])
        self.assertEqual(body["total"], 1)
        # Summary counts the scoped roster before search/attendance filters.
        self.assertEqual(body["summary"]["total_students"], 3)

        absent = client.get(
            "/teacher/me/students",
            params={"attendance_category": "absent", "attendance_date": self.today.isoformat()},
        ).json()
        self.assertEqual([row["student_id"] for row in absent["students"]], [2])
        unmarked = client.get(
            "/teacher/me/students",
            params={"attendance_category": "not_marked"},
        ).json()
        # An unmarked student is not an absent student.
        self.assertEqual([row["student_id"] for row in unmarked["students"]], [5])

        page2 = client.get(
            "/teacher/me/students", params={"page": 2, "page_size": 2, "sort_by": "admission_no"}
        ).json()
        self.assertEqual(page2["page"], 2)
        self.assertEqual(len(page2["students"]), 1)
        self.assertEqual(page2["total"], 3)

    def test_query_parameters_cannot_widen_school_scope(self):
        resp = self._as(self.teacher7).get(
            "/teacher/me/students",
            params={"school_id": 2, "staff_id": 9, "teacher_id": 9, "class_id": 9},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["students"], [])
        self.assertEqual(body["summary"]["my_classes"], 1)

    # ---- Student detail ------------------------------------------------------
    def test_cross_school_student_detail_is_uniform_404(self):
        client = self._as(self.teacher7)
        for student_id in (9, 4242):
            with self.subTest(student_id=student_id):
                resp = client.get(f"/teacher/me/students/{student_id}")
                self.assertEqual(resp.status_code, 404, resp.text)
                self.assertEqual(resp.json()["detail"], "Student not found")

    def test_detail_has_safe_fields_class_teacher_and_subject_ownership(self):
        resp = self._as(self.teacher7).get("/teacher/me/students/1")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers["cache-control"], "no-store")
        body = resp.json()
        self.assertTrue(SAFE_FIELDS <= set(body))
        self.assertFalse(FORBIDDEN_FIELDS & set(body))
        self.assertEqual(body["class_teacher_name"], "Deepa Iyer")
        self.assertEqual(body["academic_year_name"], "2026-27")
        self.assertEqual(
            body["subjects"],
            [
                {"subject_id": 3, "subject_name": "Maths", "ownership": "teaches"},
                {"subject_id": 4, "subject_name": "Science", "ownership": "read_only"},
            ],
        )
        attendance = body["attendance"]
        # This is student 1's own summary (two Present rows), not the whole roster.
        self.assertEqual((attendance["present"], attendance["absent"]), (2, 0))
        self.assertEqual(attendance["total_marked"], 2)
        self.assertEqual(attendance["percent"], 100.0)

    def test_subject_teacher_detail_only_lists_owned_subjects(self):
        resp = self._as(self.teacher8).get("/teacher/me/students/3")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["subjects"], [
            {"subject_id": 4, "subject_name": "Science", "ownership": "teaches"}
        ])
        self.assertFalse(FORBIDDEN_FIELDS & set(body))

    def test_historical_year_uses_enrollment_class_not_cached_class(self):
        # Student 1 has been promoted into 8-A, but in year 1 was enrolled in
        # 8-B: teacher 8 may see the historical profile, teacher 7 may not.
        self.db.query(ClassEnrollment).filter(
            ClassEnrollment.student_id == 1
        ).update({"class_id": 2})
        self.db.commit()
        denied = self._as(self.teacher7).get(
            "/teacher/me/students/1", params={"academic_year_id": 1}
        )
        self.assertEqual(denied.status_code, 404, denied.text)
        allowed = self._as(self.teacher8).get(
            "/teacher/me/students/1", params={"academic_year_id": 1}
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json()["class_id"], 2)
        self.assertEqual(allowed.json()["class_name"], "8-B")

    def test_legacy_only_class_pointer_still_authorizes(self):
        self.db.query(SchoolClass).filter(SchoolClass.class_id == 3).update(
            {"class_teacher_staff_id": 10}
        )
        self.db.commit()
        resp = self._as(self.teacher10).get(
            "/teacher/me/students", params={"class_id": 3}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            [row["student_id"] for row in resp.json()["students"]], [4]
        )

    def test_legacy_pointer_superseded_by_another_teacher_assignment(self):
        self.db.query(SchoolClass).filter(SchoolClass.class_id == 3).update(
            {"class_teacher_staff_id": 10}
        )
        self.db.add(ClassTeacherAssignment(
            school_id=1, staff_id=8, class_id=3, academic_year_id=1,
            responsibility_type="primary",
        ))
        self.db.commit()

        denied = self._as(self.teacher10).get(
            "/teacher/me/students", params={"class_id": 3}
        )
        self.assertEqual(denied.status_code, 200, denied.text)
        self.assertEqual(denied.json()["students"], [])

        allowed = self._as(self.teacher8).get(
            "/teacher/me/students", params={"class_id": 3}
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(
            [row["student_id"] for row in allowed.json()["students"]], [4]
        )

    def test_historical_year_directory_uses_enrollment_class(self):
        self.db.query(ClassEnrollment).filter(
            ClassEnrollment.student_id == 1
        ).update({"class_id": 2})
        self.db.commit()
        client = self._as(self.teacher8)

        historical = client.get(
            "/teacher/me/students", params={"academic_year_id": 1}
        ).json()
        self.assertEqual(
            {row["student_id"] for row in historical["students"]}, {1, 3}
        )
        row = next(r for r in historical["students"] if r["student_id"] == 1)
        self.assertEqual((row["class_id"], row["class_name"]), (2, "8-B"))

        filtered = client.get(
            "/teacher/me/students",
            params={"academic_year_id": 1, "class_id": 2},
        ).json()
        self.assertEqual(
            {row["student_id"] for row in filtered["students"]}, {1, 3}
        )

        current = client.get("/teacher/me/students").json()
        self.assertEqual([row["student_id"] for row in current["students"]], [3])

        other_teacher = self._as(self.teacher7).get(
            "/teacher/me/students", params={"academic_year_id": 1}
        ).json()
        self.assertNotIn(1, {row["student_id"] for row in other_teacher["students"]})

    def test_historical_not_marked_uses_each_students_enrollment_class(self):
        self.db.add(ClassTeacherAssignment(
            school_id=1, staff_id=7, class_id=2, academic_year_id=1,
            responsibility_type="primary",
        ))
        self.db.add(Attendance(
            student_id=3, class_id=2, date=self.today, status="Present"
        ))
        self.db.commit()

        resp = self._as(self.teacher7).get(
            "/teacher/me/students",
            params={
                "academic_year_id": 1,
                "attendance_date": self.today.isoformat(),
                "attendance_category": "not_marked",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        # Student 3 is marked in 8-B. An uncorrelated scalar would compare
        # their attendance with class 1 and wrongly call them not_marked.
        self.assertEqual([row["student_id"] for row in body["students"]], [5])
        self.assertEqual(body["total"], 1)

    def test_stored_unmarked_row_stays_in_not_marked_category(self):
        self.db.add(Attendance(
            student_id=5, class_id=1, date=self.today, status="Unmarked"
        ))
        self.db.commit()
        client = self._as(self.teacher7)
        params = {"attendance_date": self.today.isoformat()}

        unmarked = client.get(
            "/teacher/me/students",
            params={**params, "attendance_category": "not_marked"},
        ).json()
        self.assertEqual([row["student_id"] for row in unmarked["students"]], [5])

        present = client.get(
            "/teacher/me/students",
            params={**params, "attendance_category": "present"},
        ).json()
        self.assertEqual([row["student_id"] for row in present["students"]], [1])

        absent = client.get(
            "/teacher/me/students",
            params={**params, "attendance_category": "absent"},
        ).json()
        self.assertEqual([row["student_id"] for row in absent["students"]], [2])

    def test_minimum_attendance_date_does_not_underflow_lookback(self):
        resp = self._as(self.teacher7).get(
            "/teacher/me/students", params={"attendance_date": "0001-01-01"}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["total"], 3)

    def test_fallback_subjects_respect_requested_year(self):
        self.db.add_all([
            AcademicYear(
                year_id=2, school_id=1, name="2027-28",
                start_date=self.today + timedelta(days=300),
                end_date=self.today + timedelta(days=400), is_active=False,
            ),
            ClassTeacherAssignment(
                school_id=1, staff_id=7, class_id=3, academic_year_id=1,
                responsibility_type="primary",
            ),
            TeacherClassSubject(
                staff_id=7, class_id=3, subject_id=3, academic_year_id=2
            ),
            TeacherClassSubject(staff_id=7, class_id=3, subject_id=4),
        ])
        self.db.commit()

        resp = self._as(self.teacher7).get(
            "/teacher/me/students/4", params={"academic_year_id": 1}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            [row["subject_id"] for row in resp.json()["subjects"]], [4]
        )

    def test_attendance_reads_are_bound_to_authorized_class(self):
        self.db.query(ClassEnrollment).filter(
            ClassEnrollment.student_id == 1
        ).update({"class_id": 2})
        self.db.add(Attendance(
            student_id=3, class_id=2, date=self.today, status="Present"
        ))
        self.db.commit()

        client = self._as(self.teacher8)
        directory = client.get(
            "/teacher/me/students", params={"academic_year_id": 1}
        ).json()
        rows = {row["student_id"]: row for row in directory["students"]}
        self.assertIsNone(rows[1]["attendance_status"])
        self.assertEqual(rows[3]["attendance_status"], "present")
        self.assertEqual(directory["summary"]["average_attendance"], 100.0)

        detail1 = client.get(
            "/teacher/me/students/1", params={"academic_year_id": 1}
        ).json()
        self.assertIsNone(detail1["attendance"])
        detail3 = client.get(
            "/teacher/me/students/3", params={"academic_year_id": 1}
        ).json()
        self.assertEqual(detail3["attendance"]["present"], 1)

    def test_reversed_effective_date_range_is_rejected(self):
        client = self._as(self.teacher7)
        future = (self.today + timedelta(days=300)).isoformat()
        with_year = client.get(
            "/teacher/me/students/1",
            params={"academic_year_id": 1, "date_from": future},
        )
        self.assertEqual(with_year.status_code, 400, with_year.text)

        no_year = client.get(
            "/teacher/me/students/1", params={"date_from": future}
        )
        self.assertEqual(no_year.status_code, 400, no_year.text)

    # ---- Other read endpoints ------------------------------------------------
    def test_class_attendance_trend_is_school_and_assignment_scoped(self):
        router = type(self).reports_router
        with self.assertRaises(NotFoundError):
            router.class_attendance_trend(1, self.db, 2, self.admin2)
        with self.assertRaises(NotFoundError):
            router.class_attendance_trend(1, self.db, 2, self.teacher9)
        with self.assertRaises(NotFoundError):
            router.class_attendance_trend(1, self.db, 1, self.teacher8)
        self.assertEqual(
            router.class_attendance_trend(2, self.db, 1, self.teacher8), []
        )
        trend = router.class_attendance_trend(1, self.db, 1, self.admin1)
        self.assertEqual(
            {point["date"] for point in trend},
            {self.today.isoformat(), (self.today - timedelta(days=1)).isoformat()},
        )

    def test_attendance_sheet_checks_school_for_teachers_too(self):
        router = type(self).attendance_router
        with self.assertRaises(NotFoundError):
            router.class_attendance_sheet(1, self.today, self.db, 2, self.teacher9)
        sheet = router.class_attendance_sheet(1, self.today, self.db, 1, self.teacher7)
        self.assertEqual({row["student_id"] for row in sheet}, {1, 2, 5})
        self.assertEqual(
            next(row["status"] for row in sheet if row["student_id"] == 1), "Present"
        )

    def test_subject_teacher_cannot_read_unowned_marks(self):
        router = type(self).marks_router
        subject_teacher_rows = router.get_student_marks(3, None, self.db, self.teacher8)
        self.assertEqual({row["subject_id"] for row in subject_teacher_rows}, {4})
        class_teacher_rows = router.get_student_marks(1, None, self.db, self.teacher7)
        self.assertEqual({row["subject_id"] for row in class_teacher_rows}, {3, 4})

        subject_results = router.get_student_results(
            3, None, None, None, self.db, self.teacher8
        )
        self.assertEqual(
            {row["subject_id"] for row in subject_results["legacy_terms"][0]["subjects"]},
            {4},
        )
        class_results = router.get_student_results(
            1, None, None, None, self.db, self.teacher7
        )
        self.assertEqual(
            {row["subject_id"] for row in class_results["legacy_terms"][0]["subjects"]},
            {3, 4},
        )

    def test_deactivated_assignment_denies_legacy_marks_access(self):
        router = type(self).marks_router
        with self.assertRaises(ForbiddenError):
            router.get_student_marks(3, None, self.db, self.teacher12)


if __name__ == "__main__":
    unittest.main()
