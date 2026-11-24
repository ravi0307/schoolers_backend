"""
Privacy/scoping tests for parent-facing reads.

A parent must never be able to read another family's data by guessing ids.
These cover the parent_student link checks used by the marks and attendance
services (`is_parent_of`), which back the router-level guards.
"""
import sys
import unittest
from datetime import date, time

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from common.dependencies import CurrentUser
from common.exceptions import ForbiddenError, NotFoundError
from common.models import (
    Base, Parent, ParentStudent, Student, School, SchoolClass, Subject,
    AcademicYear, ExaminationType, Examination, ExaminationSession,
)
import services.academics_service.repository as academics_repo
import services.marks_service.repository as marks_repo
import services.attendance_service.repository as attendance_repo
import services.people_service.repository as people_repo

TABLES = [
    "schools", "classes", "subjects",
    "parents", "students", "parent_student", "marks", "attendance",
    "academic_years", "examination_types", "examinations",
    "examination_sessions",
]


def _load_academics_router():
    # Isolated router import: `import repository` / `from schemas import`
    # inside the router resolve via sys.path, which other service-router
    # tests also use, so evict the shared top-level names around the import
    # and again afterwards to avoid cross-test module poisoning.
    sys.path.insert(0, "services/academics_service")
    try:
        for mod in ("repository", "schemas"):
            sys.modules.pop(mod, None)
        from services.academics_service import router as academics_router
        from services.academics_service import schemas as academics_schemas
        return academics_router, academics_schemas
    finally:
        sys.path.pop(0)
        for mod in ("repository", "schemas"):
            sys.modules.pop(mod, None)


def seed(db: Session):
    db.add_all(
        [
            Parent(parent_id=225, school_id=1, name="Mrs Sinha", phone="9000000001"),
            Parent(parent_id=999, school_id=1, name="Mr Choudhry", phone="9000000002"),
            Parent(parent_id=777, school_id=1, name="Ms Rao", phone="9000000003"),
            Student(student_id=1, school_id=1, class_id=1, admission_no="A1", name="Riya"),
            Student(student_id=2, school_id=1, class_id=1, admission_no="A2", name="Arjun"),
            Student(student_id=3, school_id=1, class_id=2, admission_no="A3", name="Zoya"),
            ParentStudent(parent_id=225, student_id=2),
            ParentStudent(parent_id=777, student_id=3),
            ParentStudent(parent_id=999, student_id=1),
        ]
    )
    db.commit()


def seed_full(db: Session):
    """Seed a complete school with examinations for timetable tests."""
    db.add_all([
        School(school_id=1, name="Green Valley", address="A", pincode="1",
               city="C", state="S", primary_contact="P", primary_email="e@x.io",
               examinations_enabled=True),
        School(school_id=2, name="Blue Horizon", address="B", pincode="2",
               city="D", state="T", primary_contact="Q", primary_email="q@x.io",
               examinations_enabled=True),
        AcademicYear(year_id=1, school_id=1, name="2026-27",
                     start_date=date(2026, 6, 1), end_date=date(2027, 5, 31)),
        AcademicYear(year_id=2, school_id=2, name="2026-27",
                     start_date=date(2026, 6, 1), end_date=date(2027, 5, 31)),
        ExaminationType(type_id=1, school_id=1, name="Half-Yearly", default_max_marks=100),
        ExaminationType(type_id=2, school_id=1, name="Annual", default_max_marks=100),
        ExaminationType(type_id=3, school_id=2, name="Half-Yearly", default_max_marks=100),
        SchoolClass(class_id=1, school_id=1, name="8-A"),
        SchoolClass(class_id=2, school_id=1, name="8-B"),
        SchoolClass(class_id=9, school_id=2, name="8-A"),
        Subject(subject_id=3, school_id=1, name="Maths"),
        Subject(subject_id=5, school_id=1, name="Science"),
        Subject(subject_id=7, school_id=2, name="Maths"),
        Examination(exam_id=1, school_id=1, year_id=1, type_id=1, period_id=1,
                    name="Half-Yearly", description=None, status="published",
                    created_by=100),
        Examination(exam_id=2, school_id=1, year_id=1, type_id=2, period_id=1,
                    name="Annual", description=None, status="published",
                    created_by=100),
        Examination(exam_id=3, school_id=2, year_id=2, type_id=3, period_id=1,
                    name="Half-Yearly", description=None, status="published",
                    created_by=101),
        ExaminationSession(session_id=1, exam_id=1, class_id=1, subject_id=3,
                          date=date(2026, 12, 15), start_time=time(9, 0), end_time=time(12, 0),
                          venue="Hall A", max_marks=100, status="completed"),
        ExaminationSession(session_id=2, exam_id=1, class_id=2, subject_id=3,
                          date=date(2026, 12, 16), start_time=time(9, 0), end_time=time(12, 0),
                          venue="Hall B", max_marks=100, status="completed"),
        # Parent-student relationships for timetable tests
        Parent(parent_id=225, school_id=1, name="Mrs Sinha", phone="9000000001"),
        Parent(parent_id=444, school_id=1, name="Mrs Khan", phone="9000000004"),
        Student(student_id=10, school_id=1, class_id=1, admission_no="A10", name="Student A"),
        Student(student_id=11, school_id=1, class_id=2, admission_no="A11", name="Student B"),
        ParentStudent(parent_id=225, student_id=10),  # parent 225 -> class 1
        ParentStudent(parent_id=444, student_id=11),  # parent 444 -> class 2
    ])
    db.commit()


class ParentScopingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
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
        seed(self.db)

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_marks_is_parent_of_accepts_own_child(self):
        self.assertTrue(marks_repo.is_parent_of(self.db, parent_id=225, student_id=2))

    def test_marks_is_parent_of_rejects_other_family(self):
        # Parent 225 must not claim Arjun's classmate Riya (student 1).
        self.assertFalse(marks_repo.is_parent_of(self.db, parent_id=225, student_id=1))

    def test_marks_is_parent_of_rejects_unknown_student(self):
        self.assertFalse(marks_repo.is_parent_of(self.db, parent_id=225, student_id=4242))

    def test_attendance_is_parent_of_accepts_own_child(self):
        self.assertTrue(attendance_repo.is_parent_of(self.db, parent_id=225, student_id=2))

    def test_attendance_is_parent_of_rejects_other_family(self):
        self.assertFalse(attendance_repo.is_parent_of(self.db, parent_id=225, student_id=1))

    def test_each_student_is_owned_by_exactly_their_parent(self):
        self.assertTrue(marks_repo.is_parent_of(self.db, parent_id=999, student_id=1))
        self.assertFalse(marks_repo.is_parent_of(self.db, parent_id=999, student_id=2))
        self.assertTrue(attendance_repo.is_parent_of(self.db, parent_id=999, student_id=1))
        self.assertFalse(attendance_repo.is_parent_of(self.db, parent_id=999, student_id=2))

    def test_get_parent_scopes_to_school(self):
        self.assertIsNotNone(people_repo.get_parent(self.db, school_id=1, parent_id=225))
        # Same parent, different school -> treated as not found.
        self.assertIsNone(people_repo.get_parent(self.db, school_id=2, parent_id=225))
        self.assertIsNone(people_repo.get_parent(self.db, school_id=1, parent_id=4242))

    def test_get_parent_ignores_inactive_records(self):
        parent = self.db.query(Parent).filter(Parent.parent_id == 225).one()
        parent.is_active = False
        self.db.commit()
        self.assertIsNone(people_repo.get_parent(self.db, school_id=1, parent_id=225))

    def test_children_of_parent_returns_only_that_familys_students(self):
        self.assertEqual(
            [s.student_id for s in people_repo.children_of_parent(self.db, 225)], [2]
        )
        self.assertEqual(
            [s.student_id for s in people_repo.children_of_parent(self.db, 999)], [1]
        )
        self.assertEqual(people_repo.children_of_parent(self.db, 4242), [])

    def test_children_of_parent_excludes_cross_school_linkage(self):
        # Phase 0 school guard: a linkage row spanning schools must not leak
        # the other school's child, even if the link row exists (corrupt data
        # or a guessed parent id must both stay silent).
        self.db.add(Student(student_id=9, school_id=2, class_id=9, admission_no="B1", name="Zara"))
        self.db.add(ParentStudent(parent_id=225, student_id=9))
        self.db.commit()
        self.assertEqual(
            [s.student_id for s in people_repo.children_of_parent(self.db, 225)], [2]
        )

    def test_academics_class_ids_for_parent_only_own_children(self):
        # The timetable guard filters on these ids. Each parent sees exactly
        # their own children's classes, never the whole school.
        self.assertEqual(academics_repo.class_ids_for_parent(self.db, 1, 225), [1])
        self.assertEqual(academics_repo.class_ids_for_parent(self.db, 1, 777), [2])
        self.assertEqual(academics_repo.class_ids_for_parent(self.db, 1, 999), [1])
        self.assertEqual(academics_repo.class_ids_for_parent(self.db, 1, 4242), [])
        # A parent id from another school contributes no classes.
        self.assertEqual(academics_repo.class_ids_for_parent(self.db, 2, 225), [])


class ExaminationTimetableParentScopeTests(unittest.TestCase):
    """Endpoint behavior tests for parent class isolation on /examinations/timetable."""

    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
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
        seed_full(self.db)
        self.router, self.schemas = _load_academics_router()

        # Users with different roles
        self.admin = CurrentUser(user_id=11, role="admin", school_id=1, linked_person_id=None)
        self.teacher = CurrentUser(user_id=12, role="teacher", school_id=1, linked_person_id=None)
        self.parent = CurrentUser(user_id=21, role="parent", school_id=1, linked_person_id=225)

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_parent_sees_only_linked_classes_timetable(self):
        """A parent receives timetable rows only for their linked children's classes."""
        # Parent 225 is linked to student 2 (class_id=1)
        rows = self.router.examination_timetable(
            None, None, None, None, self.db, 1, self.parent
        )
        # Should only see sessions for class_id=1
        class_ids = {row["class_id"] for row in rows}
        self.assertEqual(class_ids, {1})

    def test_parent_with_unrelated_class_id_gets_forbidden(self):
        """An explicit class_id for a class the parent doesn't own raises ForbiddenError."""
        # Parent 225 is linked to class 1, but we request class 2 explicitly
        with self.assertRaises(ForbiddenError) as ctx:
            self.router.examination_timetable(
                None, 2, None, None, self.db, 1, self.parent
            )
        self.assertIn("own children", str(ctx.exception))

    def test_parent_empty_auth_list_sees_no_sessions(self):
        """A parent with no linked students sees no timetable rows."""
        # Create a parent with no children
        self.db.add(Parent(parent_id=888, school_id=1, name="No Children", phone="9000000008"))
        self.db.commit()
        parent_no_children = CurrentUser(user_id=888, role="parent", school_id=1, linked_person_id=888)

        rows = self.router.examination_timetable(
            None, None, None, None, self.db, 1, parent_no_children
        )
        self.assertEqual(rows, [])

    def test_parent_unlinked_account_rejected(self):
        """A parent without a linked_person_id entry is rejected."""
        parent_unlinked = CurrentUser(user_id=225, role="parent", school_id=1, linked_person_id=None)
        with self.assertRaises(ForbiddenError) as ctx:
            self.router.examination_timetable(
                None, None, None, None, self.db, 1, parent_unlinked
            )
        self.assertIn("linked to a parent record", str(ctx.exception))

    def test_teacher_sees_unrestricted_timetable(self):
        """A teacher sees all sessions in the school, regardless of class."""
        rows = self.router.examination_timetable(
            None, None, None, None, self.db, 1, self.teacher
        )
        # Teacher should see sessions from both class 1 and class 2
        class_ids = {row["class_id"] for row in rows}
        self.assertEqual(class_ids, {1, 2})

    def test_admin_sees_unrestricted_timetable(self):
        """An admin sees all sessions in the school, regardless of class."""
        rows = self.router.examination_timetable(
            None, None, None, None, self.db, 1, self.admin
        )
        # Admin should see sessions from both class 1 and class 2
        class_ids = {row["class_id"] for row in rows}
        self.assertEqual(class_ids, {1, 2})

    def test_cross_school_parent_sees_nothing(self):
        """A parent from another school sees no sessions (school-scoped)."""
        cross_school_parent = CurrentUser(user_id=21, role="parent", school_id=2, linked_person_id=225)
        rows = self.router.examination_timetable(
            None, None, None, None, self.db, 2, cross_school_parent
        )
        # The parent's students belong to school 1, but the request is for school 2
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()