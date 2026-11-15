"""Tests for the session roster endpoint (Marks Entry redesign).

The roster is the single source of truth for the dense marks entry grid.
It must:
- Return every active, enrolled student in the session's class.
- Distinguish missing (no score), zero (valid score), and absent/exempt.
- Compute summary counts over the full result set, not a page slice.
- Exclude inactive students, other-class students, and non-enrolled students.
- Resolve grades only from the examination's configured scale.
- Report last_saved as the most recent updated_at among the session's marks.
"""
import os
import unittest
from datetime import datetime

# Set DATABASE_URL before importing common modules to use SQLite for tests
os.environ["DATABASE_URL"] = "sqlite://"

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from common.models import (
    AcademicPeriod,
    AcademicYear,
    Examination,
    ExaminationSession,
    ExaminationType,
    GradeLevel,
    GradeScale,
    Mark,
    School,
    SchoolClass,
    Staff,
    Student,
    Subject,
    TeacherClassSubject,
    User,
    Base,
    StudentSubject,
)
from services.marks_service import repository as repo
from services.marks_service.schemas import SessionRosterRead


# Tables needed for the roster tests
TABLES = [
    "schools",
    "users",
    "staff",
    "academic_years",
    "classes",
    "subjects",
    "examination_types",
    "examinations",
    "examination_sessions",
    "students",
    "marks",
    "grade_scales",
    "grade_levels",
    "student_subjects",
    "teacher_class_subjects",
    "class_enrollments",
]


def _mk_school(db: Session, name="Test School"):
    school = School(
        name=name,
        address="Test Address",
        pincode="12345",
        city="Test City",
        state="Test State",
        primary_contact="1234567890",
        primary_email="test@test.com",
        examinations_enabled=True,
    )
    db.add(school)
    db.flush()
    return school


def _mk_user(db: Session, school_id: int, username="teacher", role="teacher"):
    user = User(username=username, password_hash="x", role=role, school_id=school_id)
    db.add(user)
    db.flush()
    return user


def _mk_staff(db: Session, school_id: int, user_id: int):
    staff = Staff(school_id=school_id, user_id=user_id, name="Teacher One", email="t1@test.com")
    db.add(staff)
    db.flush()
    return staff


def _mk_year(db: Session, school_id: int, name="2024-25", active=True):
    from datetime import date
    year = AcademicYear(
        school_id=school_id,
        name=name,
        is_active=active,
        start_date=date(2024, 6, 1),
        end_date=date(2025, 5, 31),
    )
    db.add(year)
    db.flush()
    return year


def _mk_class(db: Session, school_id: int, name="Grade 5"):
    cls = SchoolClass(school_id=school_id, name=name)
    db.add(cls)
    db.flush()
    return cls


def _mk_subject(db: Session, school_id: int, name="Mathematics"):
    subj = Subject(school_id=school_id, name=name)
    db.add(subj)
    db.flush()
    return subj


def _mk_student(db: Session, school_id: int, class_id: int, admission_no="S001", name="Student One", active=True):
    student = Student(
        school_id=school_id,
        class_id=class_id,
        admission_no=admission_no,
        name=name,
        is_active=active,
    )
    db.add(student)
    db.flush()
    return student


def _mk_exam_type(db: Session, school_id: int, name="Unit Test"):
    et = ExaminationType(school_id=school_id, name=name)
    db.add(et)
    db.flush()
    return et


def _mk_exam(db: Session, school_id: int, year_id: int, type_id: int, name="Unit Test 1", status="published", grade_scale_id=None):
    exam = Examination(
        school_id=school_id,
        year_id=year_id,
        type_id=type_id,
        name=name,
        status=status,
        result_format_expectation="marks",
        grade_scale_id=grade_scale_id,
    )
    db.add(exam)
    db.flush()
    return exam


def _mk_session(db: Session, exam_id: int, class_id: int, subject_id: int, max_marks=100):
    from datetime import date, time
    session = ExaminationSession(
        exam_id=exam_id,
        class_id=class_id,
        subject_id=subject_id,
        date=date(2024, 12, 15),
        start_time=time(9, 0),
        end_time=time(12, 0),
        max_marks=max_marks,
    )
    db.add(session)
    db.flush()
    return session


def _mk_grade_scale(db: Session, school_id: int, name="Default"):
    scale = GradeScale(school_id=school_id, name=name)
    db.add(scale)
    db.flush()
    return scale


def _mk_grade_level(db: Session, scale_id: int, label="A", min_score=90, max_score=100, rank=1):
    level = GradeLevel(scale_id=scale_id, label=label, min_score=min_score, max_score=max_score, rank=rank)
    db.add(level)
    db.flush()
    return level


def _mk_tcs(db: Session, staff_id: int, class_id: int, subject_id: int):
    tcs = TeacherClassSubject(staff_id=staff_id, class_id=class_id, subject_id=subject_id)
    db.add(tcs)
    db.flush()
    return tcs


class RosterTests(unittest.TestCase):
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

    def tearDown(self):
        self.db.close()

    def test_roster_missing_zero_absent_exempt_distinct(self):
        """Missing, zero, absent, and exempt are distinct states in the roster."""
        school = _mk_school(self.db)
        year = _mk_year(self.db, school.school_id)
        cls = _mk_class(self.db, school.school_id)
        subj = _mk_subject(self.db, school.school_id)
        et = _mk_exam_type(self.db, school.school_id)
        exam = _mk_exam(self.db, school.school_id, year.year_id, et.type_id)
        session = _mk_session(self.db, exam.exam_id, cls.class_id, subj.subject_id)

        # Student A: no mark row -> missing
        s_a = _mk_student(self.db, school.school_id, cls.class_id, "S001", "Student A")

        # Student B: mark with score=0 -> valid (zero is a real score)
        s_b = _mk_student(self.db, school.school_id, cls.class_id, "S002", "Student B")
        mark_b = Mark(
            student_id=s_b.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session.session_id,
            score=0,
            max_marks=100,
            assessment_status="present",
            workflow_status="draft",
        )
        self.db.add(mark_b)

        # Student C: absent
        s_c = _mk_student(self.db, school.school_id, cls.class_id, "S003", "Student C")
        mark_c = Mark(
            student_id=s_c.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session.session_id,
            score=None,
            max_marks=None,
            assessment_status="absent",
            workflow_status="draft",
        )
        self.db.add(mark_c)

        # Student D: exempt
        s_d = _mk_student(self.db, school.school_id, cls.class_id, "S004", "Student D")
        mark_d = Mark(
            student_id=s_d.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session.session_id,
            score=None,
            max_marks=None,
            assessment_status="exempt",
            workflow_status="draft",
        )
        self.db.add(mark_d)

        self.db.commit()

        roster = repo.session_roster(self.db, session, exam)

        statuses = {s["admission_no"]: s["status"] for s in roster["students"]}
        self.assertEqual(statuses["S001"], "missing")  # no row
        self.assertEqual(statuses["S002"], "valid")    # score=0 is valid
        self.assertEqual(statuses["S003"], "absent")   # absent
        self.assertEqual(statuses["S004"], "exempt")   # exempt

    def test_roster_summary_counts(self):
        """Summary counts match: entered = total - missing; absent counts as entered."""
        school = _mk_school(self.db)
        year = _mk_year(self.db, school.school_id)
        cls = _mk_class(self.db, school.school_id)
        subj = _mk_subject(self.db, school.school_id)
        et = _mk_exam_type(self.db, school.school_id)
        exam = _mk_exam(self.db, school.school_id, year.year_id, et.type_id)
        session = _mk_session(self.db, exam.exam_id, cls.class_id, subj.subject_id)

        # 3 students: 1 missing, 1 valid (score=50), 1 absent
        s1 = _mk_student(self.db, school.school_id, cls.class_id, "S001", "One")
        s2 = _mk_student(self.db, school.school_id, cls.class_id, "S002", "Two")
        mark2 = Mark(
            student_id=s2.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session.session_id,
            score=50,
            max_marks=100,
            assessment_status="present",
            workflow_status="draft",
        )
        self.db.add(mark2)
        s3 = _mk_student(self.db, school.school_id, cls.class_id, "S003", "Three")
        mark3 = Mark(
            student_id=s3.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session.session_id,
            score=None,
            max_marks=None,
            assessment_status="absent",
            workflow_status="draft",
        )
        self.db.add(mark3)

        self.db.commit()

        roster = repo.session_roster(self.db, session, exam)
        summary = roster["summary"]

        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["missing"], 1)  # s1
        self.assertEqual(summary["absent"], 1)   # s3
        self.assertEqual(summary["entered"], 2)  # s2 + s3 (absent counts as entered)
        self.assertAlmostEqual(summary["entered_pct"], 66.7, delta=0.1)
        self.assertAlmostEqual(summary["missing_pct"], 33.3, delta=0.1)

    def test_roster_excludes_inactive_and_other_class(self):
        """Inactive students and students in other classes are excluded."""
        school = _mk_school(self.db)
        year = _mk_year(self.db, school.school_id)
        cls = _mk_class(self.db, school.school_id)
        other_cls = _mk_class(self.db, school.school_id, "Grade 6")
        subj = _mk_subject(self.db, school.school_id)
        et = _mk_exam_type(self.db, school.school_id)
        exam = _mk_exam(self.db, school.school_id, year.year_id, et.type_id)
        session = _mk_session(self.db, exam.exam_id, cls.class_id, subj.subject_id)

        # Active in correct class -> included
        _mk_student(self.db, school.school_id, cls.class_id, "S001", "Active")

        # Inactive in correct class -> excluded
        _mk_student(self.db, school.school_id, cls.class_id, "S002", "Inactive", active=False)

        # Active in other class -> excluded
        _mk_student(self.db, school.school_id, other_cls.class_id, "S003", "Other Class")

        self.db.commit()

        roster = repo.session_roster(self.db, session, exam)
        self.assertEqual(len(roster["students"]), 1)
        self.assertEqual(roster["students"][0]["admission_no"], "S001")

    def test_roster_grade_resolved_from_scale(self):
        """Grades come only from the examination's configured scale."""
        school = _mk_school(self.db)
        year = _mk_year(self.db, school.school_id)
        cls = _mk_class(self.db, school.school_id)
        subj = _mk_subject(self.db, school.school_id)
        et = _mk_exam_type(self.db, school.school_id)

        # Exam WITH a grade scale
        scale = _mk_grade_scale(self.db, school.school_id)
        _mk_grade_level(self.db, scale.scale_id, "A", 90, 100)
        _mk_grade_level(self.db, scale.scale_id, "B", 70, 89)
        exam = _mk_exam(self.db, school.school_id, year.year_id, et.type_id, grade_scale_id=scale.scale_id)
        session = _mk_session(self.db, exam.exam_id, cls.class_id, subj.subject_id)

        s = _mk_student(self.db, school.school_id, cls.class_id, "S001", "Student")
        mark = Mark(
            student_id=s.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session.session_id,
            score=95,
            max_marks=100,
            assessment_status="present",
            workflow_status="draft",
        )
        self.db.add(mark)
        self.db.commit()

        roster = repo.session_roster(self.db, session, exam)
        student = roster["students"][0]
        self.assertEqual(student["grade"], "A")
        self.assertEqual(student["percentage"], 95.0)

        # Exam WITHOUT a grade scale -> no grade
        exam2 = _mk_exam(self.db, school.school_id, year.year_id, et.type_id, name="Unit Test 2", grade_scale_id=None)
        session2 = _mk_session(self.db, exam2.exam_id, cls.class_id, subj.subject_id)
        s2 = _mk_student(self.db, school.school_id, cls.class_id, "S002", "Student 2")
        mark2 = Mark(
            student_id=s2.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session2.session_id,
            score=95,
            max_marks=100,
            assessment_status="present",
            workflow_status="draft",
        )
        self.db.add(mark2)
        self.db.commit()

        roster2 = repo.session_roster(self.db, session2, exam2)
        # Find S002 in the roster (students ordered by admission_no, so S001 comes first)
        student2 = next(s for s in roster2["students"] if s["admission_no"] == "S002")
        self.assertIsNone(student2["grade"])
        self.assertEqual(student2["percentage"], 95.0)

    def test_roster_grade_format_exam(self):
        """Grade-format exams show the pinned grade label, no percentage."""
        school = _mk_school(self.db)
        year = _mk_year(self.db, school.school_id)
        cls = _mk_class(self.db, school.school_id)
        subj = _mk_subject(self.db, school.school_id)
        et = _mk_exam_type(self.db, school.school_id)

        scale = _mk_grade_scale(self.db, school.school_id)
        _mk_grade_level(self.db, scale.scale_id, "A", 90, 100)
        _mk_grade_level(self.db, scale.scale_id, "B", 70, 89)

        exam = _mk_exam(self.db, school.school_id, year.year_id, et.type_id, grade_scale_id=scale.scale_id)
        exam.result_format_expectation = "grade"
        session = _mk_session(self.db, exam.exam_id, cls.class_id, subj.subject_id)

        s = _mk_student(self.db, school.school_id, cls.class_id, "S001", "Student")
        # Grade-format mark stores grade_level_id, not score
        level = self.db.query(GradeLevel).filter(GradeLevel.scale_id == scale.scale_id, GradeLevel.label == "A").first()
        mark = Mark(
            student_id=s.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session.session_id,
            score=None,
            max_marks=None,
            grade_level_id=level.level_id,
            assessment_status="present",
            workflow_status="draft",
            result_format="grade",
        )
        self.db.add(mark)
        self.db.commit()

        roster = repo.session_roster(self.db, session, exam)
        student = roster["students"][0]
        self.assertEqual(student["grade"], "A")
        self.assertIsNone(student["percentage"])
        self.assertIsNone(student["score"])

    def test_roster_withheld_students_included(self):
        """Withheld students appear in the roster with their status."""
        school = _mk_school(self.db)
        year = _mk_year(self.db, school.school_id)
        cls = _mk_class(self.db, school.school_id)
        subj = _mk_subject(self.db, school.school_id)
        et = _mk_exam_type(self.db, school.school_id)
        exam = _mk_exam(self.db, school.school_id, year.year_id, et.type_id)
        session = _mk_session(self.db, exam.exam_id, cls.class_id, subj.subject_id)

        s = _mk_student(self.db, school.school_id, cls.class_id, "S001", "Student")
        mark = Mark(
            student_id=s.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session.session_id,
            score=80,
            max_marks=100,
            assessment_status="present",
            workflow_status="published",
            is_withheld=True,
        )
        self.db.add(mark)
        self.db.commit()

        roster = repo.session_roster(self.db, session, exam)
        student = roster["students"][0]
        self.assertEqual(student["status"], "valid")  # withheld rows still have valid marks
        self.assertTrue(student["is_withheld"])
        self.assertEqual(student["workflow_status"], "published")

    def test_roster_enrollment_gate(self):
        """Students not enrolled in the subject for the year are excluded."""
        school = _mk_school(self.db)
        year = _mk_year(self.db, school.school_id)
        cls = _mk_class(self.db, school.school_id)
        subj = _mk_subject(self.db, school.school_id)
        subj2 = _mk_subject(self.db, school.school_id, "Science")
        et = _mk_exam_type(self.db, school.school_id)
        exam = _mk_exam(self.db, school.school_id, year.year_id, et.type_id)
        session = _mk_session(self.db, exam.exam_id, cls.class_id, subj.subject_id)

        # Enrolled in Mathematics (session subject) -> included
        s1 = _mk_student(self.db, school.school_id, cls.class_id, "S001", "Enrolled")
        self.db.add(StudentSubject(student_id=s1.student_id, subject_id=subj.subject_id, academic_year_id=year.year_id, state="enrolled"))

        # Enrolled in Science only -> excluded (not enrolled in Mathematics)
        s2 = _mk_student(self.db, school.school_id, cls.class_id, "S002", "Not Enrolled")
        self.db.add(StudentSubject(student_id=s2.student_id, subject_id=subj2.subject_id, academic_year_id=year.year_id, state="enrolled"))

        # No enrollment rows at all -> included (school hasn't adopted enrollment)
        s3 = _mk_student(self.db, school.school_id, cls.class_id, "S003", "No Enrollment Data")

        self.db.commit()

        roster = repo.session_roster(self.db, session, exam)
        codes = {s["admission_no"] for s in roster["students"]}
        self.assertIn("S001", codes)
        self.assertNotIn("S002", codes)
        self.assertIn("S003", codes)

    def test_roster_last_saved(self):
        """last_saved is the most recent updated_at among the session's marks."""
        school = _mk_school(self.db)
        year = _mk_year(self.db, school.school_id)
        cls = _mk_class(self.db, school.school_id)
        subj = _mk_subject(self.db, school.school_id)
        et = _mk_exam_type(self.db, school.school_id)
        exam = _mk_exam(self.db, school.school_id, year.year_id, et.type_id)
        session = _mk_session(self.db, exam.exam_id, cls.class_id, subj.subject_id)

        s1 = _mk_student(self.db, school.school_id, cls.class_id, "S001", "One")
        s2 = _mk_student(self.db, school.school_id, cls.class_id, "S002", "Two")

        # First mark
        mark1 = Mark(
            student_id=s1.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session.session_id,
            score=50,
            max_marks=100,
            assessment_status="present",
            workflow_status="draft",
        )
        self.db.add(mark1)
        self.db.commit()

        # Second mark (later updated_at)
        mark2 = Mark(
            student_id=s2.student_id,
            subject_id=subj.subject_id,
            term="Term 1",
            examination_session_id=session.session_id,
            score=60,
            max_marks=100,
            assessment_status="present",
            workflow_status="draft",
        )
        self.db.add(mark2)
        self.db.commit()

        roster = repo.session_roster(self.db, session, exam)
        self.assertIsNotNone(roster["last_saved"])
        # The second mark should be the latest
        self.assertGreaterEqual(roster["last_saved"], mark1.updated_at)
        self.assertGreaterEqual(roster["last_saved"], mark2.updated_at)

    def test_roster_schema_validation(self):
        """The roster output validates against SessionRosterRead."""
        school = _mk_school(self.db)
        year = _mk_year(self.db, school.school_id)
        cls = _mk_class(self.db, school.school_id)
        subj = _mk_subject(self.db, school.school_id)
        et = _mk_exam_type(self.db, school.school_id)
        exam = _mk_exam(self.db, school.school_id, year.year_id, et.type_id)
        session = _mk_session(self.db, exam.exam_id, cls.class_id, subj.subject_id)

        s = _mk_student(self.db, school.school_id, cls.class_id, "S001", "Student")
        self.db.commit()

        roster = repo.session_roster(self.db, session, exam)
        validated = SessionRosterRead.model_validate(roster)
        self.assertEqual(validated.session_id, session.session_id)
        self.assertEqual(len(validated.students), 1)
        self.assertEqual(validated.summary.total, 1)


if __name__ == "__main__":
    unittest.main()