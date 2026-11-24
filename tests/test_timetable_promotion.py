"""
Test that timetable endpoints correctly handle promotion scenarios.

A parent should see their child's exam sessions for classes they were enrolled in
during each academic year, even after promotion.
"""
import sys
import unittest
from datetime import date, time

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from common.dependencies import CurrentUser
from common.exceptions import ForbiddenError
from common.models import (
    Base, Parent, ParentStudent, Student, School, SchoolClass, Subject,
    AcademicYear, ExaminationType, Examination, ExaminationSession,
    ClassEnrollment, PromotionBatch,
)
import services.academics_service.repository as academics_repo


TABLES = [
    "schools", "classes", "subjects",
    "parents", "students", "parent_student",
    "academic_years", "examination_types", "examinations",
    "examination_sessions", "class_enrollments", "promotion_batches",
]


def _load_academics_router():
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


def seed_with_promotion(db: Session):
    """Seed data for testing promotion year-scoping."""
    db.add_all([
        School(school_id=1, name="Green Valley", address="A", pincode="1",
               city="C", state="S", primary_contact="P", primary_email="e@x.io",
               examinations_enabled=True),
        # Two academic years
        AcademicYear(year_id=1, school_id=1, name="2026-27",
                     start_date=date(2026, 6, 1), end_date=date(2027, 5, 31)),
        AcademicYear(year_id=2, school_id=1, name="2027-28",
                     start_date=date(2027, 6, 1), end_date=date(2028, 5, 31)),
        # Classes: 8-A, 9-A
        SchoolClass(class_id=1, school_id=1, name="8-A"),
        SchoolClass(class_id=2, school_id=1, name="9-A"),
        # Subject
        Subject(subject_id=3, school_id=1, name="Maths"),
        # Exam types
        ExaminationType(type_id=1, school_id=1, name="Half-Yearly", default_max_marks=100),
        # Year 1 exam in class 1 (student's class then)
        Examination(exam_id=1, school_id=1, year_id=1, type_id=1, period_id=1,
                    name="Half-Yearly", description=None, status="published",
                    created_by=100),
        # Year 2 exam in class 2 (student's class after promotion)
        Examination(exam_id=2, school_id=1, year_id=2, type_id=1, period_id=1,
                    name="Half-Yearly Y2", description=None, status="published",
                    created_by=100),
        # Sessions
        ExaminationSession(session_id=1, exam_id=1, class_id=1, subject_id=3,
                          date=date(2026, 12, 15), start_time=time(9, 0), end_time=time(12, 0),
                          venue="Hall A", max_marks=100, status="completed"),
        ExaminationSession(session_id=2, exam_id=2, class_id=2, subject_id=3,
                          date=date(2027, 12, 15), start_time=time(9, 0), end_time=time(12, 0),
                          venue="Hall B", max_marks=100, status="scheduled"),
        # Parent and student
        Parent(parent_id=225, school_id=1, name="Mrs Sinha", phone="9000000001"),
        # Student currently in class 2 (after promotion)
        Student(student_id=10, school_id=1, class_id=2, admission_no="A10", name="Student A"),
        ParentStudent(parent_id=225, student_id=10),
        # Promotion batch for founding
        PromotionBatch(batch_id=1, school_id=1, source_year_id=None, target_year_id=1,
                       created_by=100, idempotency_key="founding-1"),
        # Enrollment: student in class 1 for year 1
        ClassEnrollment(enroll_id=1, student_id=10, class_id=1, academic_year_id=1,
                         status="enrolled", batch_id=1),
        # Promotion batch
        PromotionBatch(batch_id=2, school_id=1, source_year_id=1, target_year_id=2,
                       created_by=100, idempotency_key="promotion-1"),
        # Enrollment: student in class 2 for year 2
        ClassEnrollment(enroll_id=2, student_id=10, class_id=2, academic_year_id=2,
                         status="promoted", batch_id=2),
    ])
    db.commit()


class TimetablePromotionTests(unittest.TestCase):
    """Test timetable access handles promotion correctly."""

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
        seed_with_promotion(self.db)
        self.router, self.schemas = _load_academics_router()

        self.parent = CurrentUser(user_id=225, role="parent", school_id=1, linked_person_id=225)

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_parent_sees_prior_year_for_promoted_student(self):
        """A promoted student's prior-year sessions appear with year context.
        
        Student 10 was in class 1 for year 1 (enrolled), then promoted to class 2 for year 2.
        Parent 225 should see class 1 sessions for year 1, and class 2 sessions for year 2.
        """
        # Year 1: parent should see sessions in class 1 (student's class at that time)
        rows = self.router.examination_timetable(
            1, None, None, None, self.db, 1, self.parent
        )
        class_ids = {row["class_id"] for row in rows}
        self.assertEqual(class_ids, {1})  # only class 1, student was in class 1 during year 1
        
        # Year 2: parent should see sessions in class 2 (student's class at that time)
        rows = self.router.examination_timetable(
            2, None, None, None, self.db, 1, self.parent
        )
        class_ids = {row["class_id"] for row in rows}
        self.assertEqual(class_ids, {2})  # only class 2, student was in class 2 during year 2

    def test_class_ids_for_parent_with_year_context(self):
        """class_ids_for_parent returns correct classes for historical years."""
        # Year 1: student was in class 1
        class_ids = academics_repo.class_ids_for_parent(self.db, 1, 225, year_id=1)
        self.assertEqual(class_ids, [1])
        
        # Year 2: student was in class 2 (promoted)
        class_ids = academics_repo.class_ids_for_parent(self.db, 1, 225, year_id=2)
        self.assertEqual(class_ids, [2])

    def test_class_ids_for_parent_without_year_context(self):
        """Without year context, class_ids_for_parent returns current class."""
        # No year_id: returns current class (class 2, student was promoted)
        class_ids = academics_repo.class_ids_for_parent(self.db, 1, 225)
        self.assertEqual(class_ids, [2])

    def test_parent_sees_both_children_when_one_has_no_enrollment_for_year(self):
        self.db.add_all([
            Student(student_id=11, school_id=1, class_id=2, admission_no="A11", name="Student B"),
            ParentStudent(parent_id=225, student_id=11),
            ClassEnrollment(student_id=11, class_id=2, academic_year_id=2, status="enrolled"),
            ExaminationSession(exam_id=1, class_id=2, subject_id=3,
                               date=date(2026, 12, 15), start_time=time(9, 0), end_time=time(12, 0),
                               max_marks=100, status="scheduled"),
        ])
        self.db.commit()

        rows = self.router.examination_timetable(1, None, None, None, self.db, 1, self.parent)
        self.assertEqual({row["class_id"] for row in rows}, {1, 2})

    def test_withdrawn_enrollment_does_not_allow_current_class_fallback(self):
        self.db.get(ClassEnrollment, 1).status = "withdrawn"
        self.db.commit()

        self.assertEqual(academics_repo.class_ids_for_parent(self.db, 1, 225, year_id=1), [])

    def test_parent_cannot_access_other_class_in_own_year(self):
        """Even with year context, parent cannot request a class they don't own."""
        # Parent's child is in class 1 during year 1, not class 2
        with self.assertRaises(ForbiddenError) as ctx:
            self.router.examination_timetable(
                1, 2, None, None, self.db, 1, self.parent
            )
        self.assertIn("own children", str(ctx.exception))

    def test_parent_can_access_explicit_own_class_in_year(self):
        """Parent can explicitly request their child's class for a given year."""
        # Parent's child is in class 1 during year 1
        rows = self.router.examination_timetable(
            1, 1, None, None, self.db, 1, self.parent
        )
        # Should succeed and return class 1 sessions
        class_ids = {row["class_id"] for row in rows}
        self.assertEqual(class_ids, {1})


if __name__ == "__main__":
    unittest.main()
