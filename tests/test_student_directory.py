"""Behaviour tests for the admin student directory.

Covers the paginated ``list_students`` contract, the batched
``student_responses`` serialiser (which replaced the per-row N+1 helper), and
the dashboard ``students_summary`` counts that distinguish marked attendance
from "not marked yet".
"""
import unittest
from datetime import date

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from common.models import Attendance, Base, Parent, ParentStudent, School, SchoolClass, Student
import services.people_service.repository as people_repo

TABLES = [
    "schools",
    "classes",
    "parents",
    "students",
    "parent_student",
    "attendance",
]

TODAY = date(2026, 11, 10)


def seed(db: Session):
    db.add_all(
        [
            School(
                school_id=1,
                name="Blue Horizon",
                address="1 Main Road",
                pincode="560001",
                city="Bengaluru",
                state="Karnataka",
                primary_contact="9000000000",
                primary_email="office@blue.example",
            ),
            School(
                school_id=2,
                name="Other School",
                address="2 Side Road",
                pincode="560002",
                city="Bengaluru",
                state="Karnataka",
                primary_contact="9000000009",
                primary_email="office@other.example",
            ),
            SchoolClass(class_id=1, school_id=1, name="Class 5"),
            SchoolClass(class_id=2, school_id=1, name="Class 6"),
            SchoolClass(class_id=10, school_id=2, name="Class 5"),
            # Chosen so alphabetical order is deterministic and unrelated to id.
            Student(student_id=1, school_id=1, class_id=1, admission_no="ADM-001",
                    roll_number="R-01", name="Aarav Mehta", gender="Male",
                    documents=[{"name": "birth.pdf", "url": "/media/birth.pdf"}]),
            Student(student_id=2, school_id=1, class_id=1, admission_no="ADM-002",
                    roll_number="R-02", name="Bhavna Rao", gender="Female"),
            Student(student_id=3, school_id=1, class_id=2, admission_no="ADM-003",
                    roll_number="R-03", name="Chirag Shah", gender="Male"),
            Student(student_id=4, school_id=1, class_id=2, admission_no="ADM-004",
                    roll_number="R-04", name="Diya Nair", gender="Female"),
            Student(student_id=5, school_id=1, class_id=1, admission_no="ADM-005",
                    roll_number="R-05", name="Eshan Kapoor", gender="Male"),
            # Inactive: never part of the directory or the summary totals.
            Student(student_id=6, school_id=1, class_id=1, admission_no="ADM-006",
                    roll_number="R-06", name="Farah Khan", gender="Female",
                    is_active=False),
            # Other tenant: must never leak into school 1 results.
            Student(student_id=9, school_id=2, class_id=10, admission_no="OTH-001",
                    roll_number="R-90", name="Zoya Sheikh", gender="Female"),
            Parent(parent_id=20, school_id=1, name="Meera Mehta", phone="9111111111"),
            Parent(parent_id=21, school_id=1, name="Rakesh Rao", phone="9222222222"),
            Parent(parent_id=22, school_id=1, name="Sunita Shah", phone="9333333333"),
            ParentStudent(parent_id=20, student_id=1),
            ParentStudent(parent_id=21, student_id=2),
            ParentStudent(parent_id=22, student_id=3),
            Attendance(student_id=1, class_id=1, date=TODAY, status="Present"),
            Attendance(student_id=2, class_id=1, date=TODAY, status="Absent"),
            # Inactive and other-tenant attendance must not inflate the counts.
            Attendance(student_id=6, class_id=1, date=TODAY, status="Present"),
            Attendance(student_id=9, class_id=10, date=TODAY, status="Present"),
        ]
    )
    db.commit()


class StudentDirectoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        Base.metadata.create_all(
            cls.engine, tables=[Base.metadata.tables[name] for name in TABLES]
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    def setUp(self):
        self.db: Session = self.Session()
        for name in TABLES:
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        seed(self.db)

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    # ---- pagination -----------------------------------------------------
    def test_pagination_returns_page_slice_and_true_total(self):
        rows, total = people_repo.list_students(self.db, school_id=1, page=1, page_size=2)
        self.assertEqual(total, 5)  # inactive + other tenant excluded
        self.assertEqual([s.name for s in rows], ["Aarav Mehta", "Bhavna Rao"])

        rows, total = people_repo.list_students(self.db, school_id=1, page=3, page_size=2)
        self.assertEqual(total, 5)
        self.assertEqual([s.name for s in rows], ["Eshan Kapoor"])

    def test_page_beyond_last_returns_no_rows_but_keeps_total(self):
        rows, total = people_repo.list_students(self.db, school_id=1, page=9, page_size=2)
        self.assertEqual(rows, [])
        self.assertEqual(total, 5)

    def test_include_inactive_includes_inactive_rows_for_the_admin_directory(self):
        rows, total = people_repo.list_students(
            self.db, school_id=1, page_size=50, include_inactive=True
        )
        self.assertEqual(total, 6)
        self.assertIn(6, [s.student_id for s in rows])

        rows, total = people_repo.list_students(self.db, school_id=1, page_size=50)
        self.assertEqual(total, 5)
        self.assertNotIn(6, [s.student_id for s in rows])

    # ---- filtering ------------------------------------------------------
    def test_search_matches_name_admission_and_roll_number(self):
        by_name, _ = people_repo.list_students(self.db, school_id=1, search="diya")
        self.assertEqual([s.student_id for s in by_name], [4])

        by_admission, _ = people_repo.list_students(self.db, school_id=1, search="ADM-003")
        self.assertEqual([s.student_id for s in by_admission], [3])

        by_roll, _ = people_repo.list_students(self.db, school_id=1, search="r-05")
        self.assertEqual([s.student_id for s in by_roll], [5])

    def test_search_is_tenant_scoped(self):
        rows, total = people_repo.list_students(self.db, school_id=1, search="Zoya")
        self.assertEqual((rows, total), ([], 0))

        rows, total = people_repo.list_students(self.db, school_id=2, search="Zoya")
        self.assertEqual([s.student_id for s in rows], [9])
        self.assertEqual(total, 1)

    def test_class_filter_combines_with_search(self):
        rows, total = people_repo.list_students(
            self.db, school_id=1, class_id=1, search="R-0"
        )
        self.assertEqual(total, 3)
        self.assertEqual(
            [s.student_id for s in rows], [1, 2, 5]
        )

    def test_other_tenant_never_appears(self):
        rows, total = people_repo.list_students(self.db, school_id=1, page_size=50)
        self.assertEqual(total, 5)
        self.assertNotIn(9, [s.student_id for s in rows])

    # ---- serialisation -------------------------------------------------
    def test_student_responses_include_parent_class_and_attendance(self):
        rows, _ = people_repo.list_students(
            self.db, school_id=1, search="Aarav", attendance_date=TODAY
        )
        [payload] = people_repo.student_responses(self.db, rows, TODAY)

        self.assertEqual(payload["class_name"], "Class 5")
        self.assertEqual(payload["parent_name"], "Meera Mehta")
        self.assertEqual(payload["parent_phone"], "9111111111")
        self.assertEqual(payload["attendance_status"], "present")
        self.assertEqual(payload["documents"], [{"name": "birth.pdf", "url": "/media/birth.pdf"}])

        absent_rows, _ = people_repo.list_students(
            self.db, school_id=1, search="Bhavna", attendance_date=TODAY
        )
        [absent] = people_repo.student_responses(self.db, absent_rows, TODAY)
        self.assertEqual(absent["attendance_status"], "absent")

    def test_unmarked_students_serialise_as_none(self):
        rows, _ = people_repo.list_students(
            self.db, school_id=1, search="Chirag", attendance_date=TODAY
        )
        [payload] = people_repo.student_responses(self.db, rows, TODAY)
        self.assertIsNone(payload["attendance_status"])

    def test_students_without_parent_get_none_fields(self):
        rows, _ = people_repo.list_students(self.db, school_id=1, search="Eshan")
        [payload] = people_repo.student_responses(self.db, rows, TODAY)
        self.assertIsNone(payload["parent_id"])
        self.assertIsNone(payload["parent_name"])
        self.assertIsNone(payload["parent_phone"])

    def test_attendance_is_only_read_when_a_date_is_requested(self):
        rows, _ = people_repo.list_students(self.db, school_id=1, search="Aarav")
        [payload] = people_repo.student_responses(self.db, rows)
        self.assertIsNone(payload["attendance_status"])

    def test_response_lookup_is_batched_not_per_student(self):
        rows, _ = people_repo.list_students(self.db, school_id=1, page_size=50)
        statements = []

        def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(self.engine, "before_cursor_execute", before_cursor_execute)
        try:
            payloads = people_repo.student_responses(self.db, rows, TODAY)
        finally:
            event.remove(self.engine, "before_cursor_execute", before_cursor_execute)

        self.assertEqual(len(payloads), 5)
        # class names + parents + attendance: a fixed number of queries no
        # matter how many rows the page holds. The old helper issued 3 per row.
        self.assertLessEqual(len(statements), 3, statements)

    # ---- summary --------------------------------------------------------
    def test_summary_distinguishes_present_absent_and_unmarked(self):
        summary = people_repo.students_summary(self.db, school_id=1, the_date=TODAY)
        self.assertEqual(
            summary,
            {
                "total_students": 6,
                "active_students": 5,
                "present_today": 1,
                "absent_today": 1,
                "not_marked_today": 3,
            },
        )

    def test_summary_is_tenant_scoped(self):
        summary = people_repo.students_summary(self.db, school_id=2, the_date=TODAY)
        self.assertEqual(summary["total_students"], 1)
        self.assertEqual(summary["active_students"], 1)
        self.assertEqual(summary["present_today"], 1)
        self.assertEqual(summary["not_marked_today"], 0)

    def test_summary_counts_an_activated_student_as_active(self):
        active_student = self.db.query(Student).filter(Student.student_id == 6).one()
        active_student.is_active = True
        self.db.commit()

        summary = people_repo.students_summary(self.db, school_id=1, the_date=TODAY)
        self.assertEqual(summary["total_students"], 6)
        self.assertEqual(summary["active_students"], 6)
        self.assertEqual(summary["present_today"], 2)
        self.assertEqual(summary["not_marked_today"], 3)

    def test_summary_on_a_day_without_attendance_marks_everyone_unmarked(self):
        summary = people_repo.students_summary(
            self.db, school_id=1, the_date=date(2026, 11, 11)
        )
        self.assertEqual(summary["present_today"], 0)
        self.assertEqual(summary["absent_today"], 0)
        self.assertEqual(summary["not_marked_today"], 5)


if __name__ == "__main__":
    unittest.main()
