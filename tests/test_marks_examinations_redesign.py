"""Tests for the scoped teacher examinations and shared marks policy.

The teacher list is a live-authorization view, not a raw examination feed: a
class+subject assignment for the examination year grants entry, while a
class-teacher responsibility only grants a read-only row. Everything is bound
to the school on the token. Pass/fail, grades, and percentages are derived from
configuration only, with no legacy "Term 1" or global-threshold guessing.
"""
import json
import os
import sys
import unittest
from datetime import date, time

os.environ.setdefault("DATABASE_URL", "sqlite://")

from pydantic import ValidationError
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from common import marks_policy
from common.dependencies import CurrentUser
from common.exceptions import ForbiddenError
from common.models import (
    AcademicPeriod, AcademicYear, Base, ClassTeacherAssignment, Examination,
    ExaminationSession, ExaminationType, GradeLevel, GradeScale, Mark,
    MarkCorrectionRequest, School, SchoolClass, Staff, Student, StudentSubject,
    Subject, TeacherClassSubject, User,
)
from services.academics_service import repository as academics_repo
from services.academics_service.schemas import ExaminationRead
from services.marks_service import repository as repo
from services.marks_service import schemas as marks_schemas
from services.reports_service import repository as reports_repo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TABLES = [
    "schools", "users", "staff", "academic_years", "academic_periods",
    "classes", "subjects", "examination_types", "examinations",
    "examination_sessions", "students", "teacher_class_subjects",
    "class_teacher_assignments", "grade_scales", "grade_levels",
    "student_subjects", "class_enrollments", "marks", "mark_corrections",
    "mark_correction_requests",
]


class _ArrayAgg:
    """SQLite stand-in for the Postgres array_agg used by examination lists."""

    def __init__(self):
        self.values = []

    def step(self, value):
        self.values.append(value)

    def finalize(self):
        # SQLite aggregates may only return scalar values; the examination
        # list only needs a truthy placeholder here because this test asserts
        # period propagation, not the Postgres class-name array.
        return json.dumps(self.values)


def _load_marks_router():
    sys.path.insert(0, os.path.join(ROOT, "services", "marks_service"))
    try:
        for name in ("repository", "schemas", "bulk"):
            sys.modules.pop(name, None)
        from services.marks_service import router as marks_router
        return marks_router
    finally:
        sys.path.pop(0)
        for name in ("repository", "schemas", "bulk"):
            sys.modules.pop(name, None)


class MarksExaminationsRedesignTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")

        @event.listens_for(cls.engine, "connect")
        def _sqlite_helpers(dbapi_connection, _record):
            dbapi_connection.create_aggregate("array_agg", 1, _ArrayAgg)

        Base.metadata.create_all(
            cls.engine,
            tables=[Base.metadata.tables[name] for name in TABLES],
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    def setUp(self):
        self.db: Session = self.Session()
        for name in reversed(TABLES):
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self._seed()
        self.teacher7 = CurrentUser(
            user_id=101, role="teacher", school_id=1, linked_person_id=7
        )
        self.teacher_unlinked = CurrentUser(
            user_id=105, role="teacher", school_id=1, linked_person_id=None
        )
        self.admin1 = CurrentUser(
            user_id=103, role="admin", school_id=1, linked_person_id=None
        )

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def _seed(self):
        self.db.add_all([
            School(school_id=1, name="Green Valley", address="A", pincode="1",
                   city="C", state="S", primary_contact="P", primary_email="e@x.io",
                   examinations_enabled=True),
            School(school_id=2, name="Other School", address="B", pincode="2",
                   city="D", state="S", primary_contact="Q", primary_email="o@x.io",
                   examinations_enabled=True),
            AcademicYear(year_id=1, school_id=1, name="2026-27",
                         start_date=date(2026, 6, 1), end_date=date(2027, 5, 31)),
            AcademicYear(year_id=2, school_id=2, name="2026-27",
                         start_date=date(2026, 6, 1), end_date=date(2027, 5, 31)),
            AcademicPeriod(period_id=1, year_id=1, name="Term 1",
                           start_date=date(2026, 6, 1), end_date=date(2026, 9, 30)),
            AcademicPeriod(period_id=2, year_id=1, name="Term 2",
                           start_date=date(2026, 10, 1), end_date=date(2026, 12, 31)),
            ExaminationType(type_id=1, school_id=1, name="Unit Test",
                            default_max_marks=100),
            ExaminationType(type_id=2, school_id=1, name="Midterm",
                            default_max_marks=100),
            ExaminationType(type_id=3, school_id=2, name="Unit Test",
                            default_max_marks=100),
            GradeScale(scale_id=1, school_id=1, name="Alpha", version=1),
            GradeLevel(level_id=1, scale_id=1, label="Pass", rank=1,
                       min_score=0, max_score=100, is_passing=None),
            SchoolClass(class_id=1, school_id=1, name="8-A"),
            SchoolClass(class_id=2, school_id=1, name="8-B"),
            SchoolClass(class_id=3, school_id=2, name="9-A"),
            Subject(subject_id=3, school_id=1, name="Maths"),
            Subject(subject_id=4, school_id=1, name="Science"),
            Subject(subject_id=5, school_id=2, name="English"),
            Student(student_id=1, school_id=1, class_id=1,
                    admission_no="A1", name="Riya", is_active=True),
            Student(student_id=2, school_id=1, class_id=1,
                    admission_no="A2", name="Dev", is_active=True),
            Student(student_id=3, school_id=1, class_id=2,
                    admission_no="A3", name="Una", is_active=True),
            Student(student_id=4, school_id=2, class_id=3,
                    admission_no="B1", name="Zara", is_active=True),
            # Staff 7 teaches Maths and Science in 8-A and coordinates 8-B.
            # The 9-A assignment is deliberately cross-school: it must never
            # pull the other school's examination into this teacher's list.
            TeacherClassSubject(staff_id=7, class_id=1, subject_id=3,
                                academic_year_id=1,
                                valid_from=date(2026, 6, 1),
                                valid_to=date(2027, 5, 31), is_active=True),
            TeacherClassSubject(staff_id=7, class_id=1, subject_id=4,
                                academic_year_id=1,
                                valid_from=date(2026, 6, 1),
                                valid_to=date(2027, 5, 31), is_active=True),
            TeacherClassSubject(staff_id=7, class_id=3, subject_id=5,
                                academic_year_id=2,
                                valid_from=date(2026, 6, 1),
                                valid_to=date(2027, 5, 31), is_active=True),
            TeacherClassSubject(staff_id=8, class_id=2, subject_id=3,
                                academic_year_id=1, is_active=True),
            ClassTeacherAssignment(assignment_id=1, school_id=1, staff_id=7,
                                   class_id=2, academic_year_id=1,
                                   responsibility_type="primary",
                                   valid_from=date(2026, 6, 1),
                                   valid_to=date(2027, 5, 31), is_active=True),
            Examination(exam_id=1, school_id=1, type_id=1, year_id=1,
                        period_id=2, name="Unit Test 1", status="published",
                        result_format_expectation="marks", grade_scale_id=1),
            Examination(exam_id=2, school_id=1, type_id=2, year_id=1,
                        period_id=1, name="Midterm", status="draft",
                        result_format_expectation="marks", grade_scale_id=1),
            Examination(exam_id=3, school_id=1, type_id=1, year_id=1,
                        period_id=2, name="Science Quiz", status="published",
                        result_format_expectation="marks", grade_scale_id=1),
            Examination(exam_id=4, school_id=2, type_id=3, year_id=2,
                        name="Foreign Exam", status="published",
                        result_format_expectation="marks"),
            Examination(exam_id=5, school_id=1, type_id=1, year_id=1,
                        period_id=2, name="8-B Check", status="published",
                        result_format_expectation="marks", grade_scale_id=1),
            ExaminationSession(session_id=1, exam_id=1, class_id=1,
                               subject_id=3, date=date(2026, 12, 10),
                               start_time=time(9, 0), end_time=time(12, 0),
                               max_marks=100, status="scheduled"),
            ExaminationSession(session_id=2, exam_id=2, class_id=1,
                               subject_id=3, date=date(2026, 12, 11),
                               start_time=time(9, 0), end_time=time(12, 0),
                               max_marks=100, status="scheduled"),
            ExaminationSession(session_id=3, exam_id=3, class_id=1,
                               subject_id=4, date=date(2026, 12, 12),
                               start_time=time(9, 0), end_time=time(12, 0),
                               max_marks=100, status="scheduled"),
            ExaminationSession(session_id=4, exam_id=4, class_id=3,
                               subject_id=5, date=date(2026, 12, 13),
                               start_time=time(9, 0), end_time=time(12, 0),
                               max_marks=100, status="scheduled"),
            ExaminationSession(session_id=5, exam_id=5, class_id=2,
                               subject_id=3, date=date(2026, 12, 14),
                               start_time=time(9, 0), end_time=time(12, 0),
                               max_marks=100, status="scheduled"),
        ])
        self.db.commit()

    def _add_mark(self, session_id, student_id, score, workflow="draft", **extra):
        session = self.db.get(ExaminationSession, session_id)
        exam = self.db.get(Examination, session.exam_id)
        payload = {"assessment_status": "present", "score": score, **extra}
        mark = repo.create_session_mark(self.db, session, exam, student_id,
                                        session.subject_id, payload, 101)
        mark.workflow_status = workflow
        self.db.commit()
        self.db.refresh(mark)
        return mark

    def test_teacher_examinations_are_scoped_and_filterable(self):
        result = repo.teacher_examinations(self.db, 1, 7)
        exams = {e["exam_id"]: e for e in result["examinations"]}
        # 9-A belongs to another school; 8-B is visible but read-only because
        # staff 7 coordinates it without a subject assignment there.
        self.assertEqual(set(exams), {1, 2, 3, 5})
        self.assertTrue(all(e["can_enter"] for e in exams[1]["sessions"]))
        self.assertFalse(exams[5]["sessions"][0]["can_enter"])
        self.assertEqual(exams[1]["exam_type"], "Unit Test")
        self.assertEqual(exams[1]["academic_year"], "2026-27")
        self.assertEqual(exams[1]["academic_period"], "Term 2")
        self.assertEqual(exams[1]["exam_date"], "2026-12-10")
        self.assertEqual(exams[1]["sessions"][0]["exam_date"], "2026-12-10")
        self.assertEqual(exams[1]["status"], "published")
        self.assertEqual(exams[1]["result_format"], "marks")
        self.assertEqual(exams[1]["grade_scale_id"], 1)
        session = exams[1]["sessions"][0]
        self.assertEqual((session["class_name"], session["subject_name"]),
                         ("8-A", "Maths"))
        self.assertEqual((session["total_students"], session["entered"],
                          session["missing"]), (2, 0, 2))
        self.assertEqual(session["workflow_status"], "not_started")
        marks_schemas.TeacherExaminationsRead.model_validate(result)

        filters = [
            ({"year_id": 1}, {1, 2, 3, 5}),
            ({"year_id": 2}, set()),
            ({"period_id": 1}, {2}),
            ({"period_id": 2}, {1, 3, 5}),
            ({"type_id": 1}, {1, 3, 5}),
            ({"type_id": 2}, {2}),
            ({"class_id": 1}, {1, 2, 3}),
            ({"class_id": 2}, {5}),
            ({"subject_id": 3}, {1, 2, 5}),
            ({"subject_id": 4}, {3}),
            ({"status": "published"}, {1, 3, 5}),
            ({"status": "draft"}, {2}),
        ]
        for kwargs, expected in filters:
            with self.subTest(filters=kwargs):
                filtered = repo.teacher_examinations(self.db, 1, 7, **kwargs)
                self.assertEqual(
                    {e["exam_id"] for e in filtered["examinations"]}, expected
                )

    def test_teacher_examination_summary_reflects_live_entry_state(self):
        draft = self._add_mark(1, 1, 80)
        submitted = self._add_mark(2, 1, 70, workflow="submitted")
        published = self._add_mark(3, 1, 90, workflow="published")
        self.db.add(MarkCorrectionRequest(
            request_id=1, school_id=1, mark_id=published.mark_id,
            requested_score=92, reason="Keying error", status="pending",
            requested_by=101, requested_by_staff=7,
        ))
        self.db.commit()

        result = repo.teacher_examinations(self.db, 1, 7)
        self.assertEqual(result["summary"], {
            "total_examinations": 4,
            "upcoming": 1,
            "active": 2,
            "pending_marks": 4,
            "drafts": 1,
            "submitted": 1,
            "published": 1,
            "pending_corrections": 1,
        })
        exams = {e["exam_id"]: e for e in result["examinations"]}
        sessions = {
            exam_id: exam["sessions"][0] for exam_id, exam in exams.items()
        }
        self.assertEqual(sessions[1]["workflow_status"], "draft")
        self.assertEqual(sessions[2]["workflow_status"], "submitted")
        self.assertEqual(sessions[3]["workflow_status"], "published")
        self.assertEqual(sessions[5]["workflow_status"], "not_started")
        self.assertEqual((sessions[1]["entered"], sessions[1]["missing"]), (1, 1))
        self.assertEqual(exams[3]["pending_corrections"], 1)
        self.assertEqual(sessions[3]["pending_corrections"], 1)
        self.assertEqual((draft.score, submitted.score, published.score),
                         (80, 70, 90))

    def test_teacher_endpoint_requires_flag_and_uses_token_school(self):
        marks_router = _load_marks_router()
        self.db.get(School, 1).examinations_enabled = False
        self.db.commit()
        with self.assertRaises(ForbiddenError):
            marks_router.get_teacher_examinations(
                db=self.db, current_user=self.teacher7
            )

        self.db.get(School, 1).examinations_enabled = True
        self.db.commit()
        result = marks_router.get_teacher_examinations(
            db=self.db, current_user=self.teacher7
        )
        self.assertEqual({e["exam_id"] for e in result["examinations"]},
                         {1, 2, 3, 5})

        missing_school = CurrentUser(
            user_id=106, role="teacher", school_id=999, linked_person_id=7
        )
        with self.assertRaises(ForbiddenError):
            marks_router.get_teacher_examinations(
                db=self.db, current_user=missing_school
            )
        with self.assertRaises(ForbiddenError):
            marks_router.get_teacher_examinations(
                db=self.db, current_user=self.teacher_unlinked
            )

    def test_legacy_teacher_routes_ignore_flag_after_authorization(self):
        marks_router = _load_marks_router()
        self.db.add(Mark(student_id=1, subject_id=3, term="Term 1",
                         score=70, max_marks=100, assessment_status="present",
                         workflow_status="published", is_withheld=False))
        self.db.commit()
        self.db.get(School, 1).examinations_enabled = False
        self.db.commit()

        # Unknown or unlinked teachers keep their established uniform errors.
        with self.assertRaisesRegex(ForbiddenError, "students you teach"):
            marks_router.get_student_marks(
                student_id=999, school_id=None, db=self.db,
                current_user=self.teacher7,
            )
        with self.assertRaisesRegex(ForbiddenError, "isn't linked"):
            marks_router.get_class_marks(
                class_id=1, term=None, school_id=None, db=self.db,
                current_user=self.teacher_unlinked,
            )

        # Authorized teachers keep the legacy paths even with the flag off.
        self.assertEqual(len(marks_router.get_student_marks(
            student_id=1, school_id=None, db=self.db,
            current_user=self.teacher7,
        )), 1)
        self.assertEqual(len(marks_router.get_class_marks(
            class_id=1, term=None, school_id=None, db=self.db,
            current_user=self.teacher7,
        )), 1)
        updated = marks_router.upsert_mark(
            student_id=1, subject_id=3,
            payload=marks_router.MarkUpsert(term="Term 2", score=90),
            db=self.db, current_user=self.teacher7,
        )
        self.assertEqual(updated.score, 90)

        # The new examination/results paths still fail closed.
        with self.assertRaisesRegex(ForbiddenError, "not enabled"):
            marks_router.get_teacher_examinations(
                db=self.db, current_user=self.teacher7,
            )
        with self.assertRaisesRegex(ForbiddenError, "not enabled"):
            marks_router.get_student_results(
                student_id=1, year_id=None, exam_id=None, school_id=None,
                db=self.db, current_user=self.admin1, period_id=None,
            )

    def test_academic_examination_read_propagates_period_name(self):
        rows = academics_repo.list_examinations(self.db, 1, year_id=1)
        by_id = {row["exam_id"]: row for row in rows}
        self.assertEqual(by_id[1]["period_name"], "Term 2")
        self.assertEqual(by_id[2]["period_name"], "Term 1")
        read = ExaminationRead.model_validate(by_id[1])
        self.assertEqual(read.period_name, "Term 2")

    def test_no_hardcoded_term_fallback_and_explicit_legacy_term(self):
        period_mark = self._add_mark(1, 1, 70)
        self.assertEqual(period_mark.term, "Term 2")
        self.assertEqual(repo.default_term_for_exam(
            self.db, self.db.get(Examination, 1)
        ), "Term 2")

        self.db.add_all([
            Examination(exam_id=6, school_id=1, type_id=1, year_id=1,
                         name="No Period Exam", status="draft",
                         result_format_expectation="marks"),
            ExaminationSession(session_id=6, exam_id=6, class_id=1,
                               subject_id=3, date=date(2026, 12, 15),
                               start_time=time(9, 0), end_time=time(12, 0),
                               max_marks=100, status="scheduled"),
        ])
        self.db.commit()
        exam = self.db.get(Examination, 6)
        session = self.db.get(ExaminationSession, 6)
        self.assertIsNone(repo.default_term_for_exam(self.db, exam))
        mark = repo.create_session_mark(
            self.db, session, exam, 2, 3,
            {"assessment_status": "present", "score": 65}, 101,
        )
        self.assertEqual(mark.term, "No Period Exam")
        self.assertNotEqual(mark.term, "Term 1")

        with self.assertRaises(ValidationError):
            marks_schemas.MarkUpsert(score=80)
        self.assertEqual(marks_schemas.MarkUpsert(term="Term 1", score=80).term,
                         "Term 1")

    def test_shared_policy_and_report_rounding_agree(self):
        self.assertEqual(marks_policy.round_percentage(2, 3), 66.67)
        self.assertIsNone(marks_policy.round_percentage(2, 0))
        band = marks_policy.grade_for_percentage(self.db, 1, 95)
        self.assertEqual(band.level_id, 1)
        self.assertIsNone(marks_policy.grade_for_percentage(self.db, None, 95))
        self.assertIsNone(marks_policy.grade_for_percentage(self.db, 1, 101))

        mark = Mark(student_id=1, subject_id=3, term="Term 2", score=2,
                    max_marks=3, assessment_status="present",
                    result_format="marks", workflow_status="draft",
                    is_withheld=False, examination_session_id=1)
        repo_summary = repo._summarize_marks_rows([mark])
        report_summary = reports_repo._summarize_marks([mark])
        self.assertEqual(repo_summary["percentage"], 66.67)
        self.assertEqual(report_summary["percentage"], repo_summary["percentage"])
        self.assertEqual(report_summary["percentage"],
                         marks_policy.round_percentage(2, 3))

    def test_pass_fail_is_configured_only_and_propagates_to_reads(self):
        mark = self._add_mark(1, 1, 45, workflow="published")
        session = self.db.get(ExaminationSession, 1)
        level = self.db.get(GradeLevel, 1)
        exam = self.db.get(Examination, 1)

        def read_status():
            return repo.mark_read_views(self.db, 1, [mark])[0]["result_status"]

        def roster_status():
            roster = repo.session_roster(self.db, session, exam)
            row = next(r for r in roster["students"]
                       if r["student_id"] == 1)
            return row["result_status"]

        def detail_status():
            detail = repo.exam_results_student_detail(self.db, 1, exam, 1)
            subject = next(s for s in detail["subjects"]
                           if s["subject_id"] == 3)
            marks_schemas.SubjectWiseResult.model_validate(subject)
            return subject["result_status"]

        # Unconfigured means no label, even though the mark is present.
        self.assertIsNone(read_status())
        self.assertIsNone(roster_status())
        self.assertIsNone(detail_status())

        session.passing_marks = 40
        self.db.commit()
        self.assertEqual(read_status(), "pass")
        self.assertEqual(roster_status(), "pass")
        self.assertEqual(detail_status(), "pass")

        session.passing_marks = 50
        self.db.commit()
        self.assertEqual(read_status(), "fail")
        self.assertEqual(roster_status(), "fail")
        self.assertEqual(detail_status(), "fail")

        absent = repo.create_session_mark(
            self.db, session, exam, 2, 3,
            {"assessment_status": "absent"}, 101,
        )
        absent_view = next(
            row for row in repo.mark_read_views(self.db, 1, [absent])
            if row["student_id"] == 2
        )
        self.assertEqual(absent_view["assessment_status"], "absent")
        self.assertIsNone(absent_view["result_status"])

        # With no session threshold, a configured grade band decides.
        session.passing_marks = None
        level.is_passing = True
        self.db.commit()
        self.assertEqual(read_status(), "pass")
        self.assertEqual(detail_status(), "pass")
        level.is_passing = False
        self.db.commit()
        self.assertEqual(read_status(), "fail")
        self.assertEqual(detail_status(), "fail")
        level.is_passing = None
        self.db.commit()
        self.assertIsNone(read_status())
        self.assertIsNone(detail_status())

        # Results listing keeps its workflow status; pass/fail is a separate
        # field on the subject rows.
        session.passing_marks = 50
        self.db.commit()
        listing = repo.exam_results_listing(self.db, 1, exam)
        marks_schemas.ExamResultsListingRead.model_validate(listing)
        row = next(item for item in listing["items"]
                   if item["student_id"] == 1)
        self.assertEqual(row["result_status"], "published")
        self.assertEqual(detail_status(), "fail")

    def test_missing_numerator_rounds_to_none_and_zero_stays_zero(self):
        self.assertIsNone(marks_policy.round_percentage(None, 100))
        self.assertIsNone(marks_policy.round_percentage(None, None))
        self.assertEqual(marks_policy.round_percentage(0, 100), 0.0)

        mark = self._add_mark(1, 1, 80, workflow="published")
        mark.assessment_status = "missing"
        mark.score = None
        self.db.commit()

        # The detail calculation round-percentages every published row; a
        # missing row keeps max_marks and must not raise or become zero.
        exam = self.db.get(Examination, 1)
        detail = repo.exam_results_student_detail(self.db, 1, exam, 1)
        subject = next(s for s in detail["subjects"] if s["subject_id"] == 3)
        self.assertIsNone(subject["percentage"])
        self.assertIsNone(subject["score"])
        self.assertIsNone(detail["overall"]["percentage"])

    def test_session_threshold_only_applies_to_numeric_marks(self):
        self.db.add_all([
            Examination(exam_id=6, school_id=1, type_id=1, year_id=1,
                         name="Grade Exam", status="published",
                         result_format_expectation="grade", grade_scale_id=1),
            ExaminationSession(session_id=6, exam_id=6, class_id=1,
                               subject_id=3, date=date(2026, 12, 16),
                               start_time=time(9, 0), end_time=time(12, 0),
                               max_marks=100, passing_marks=40, status="scheduled"),
        ])
        self.db.commit()
        exam = self.db.get(Examination, 6)
        session = self.db.get(ExaminationSession, 6)
        mark = repo.create_session_mark(
            self.db, session, exam, 1, 3,
            {"assessment_status": "present", "grade_label": "Pass"}, 101,
        )

        def statuses():
            view = repo.mark_read_views(self.db, 1, [mark])[0]["result_status"]
            roster_row = next(
                row for row in repo.session_roster(self.db, session, exam)["students"]
                if row["student_id"] == 1
            )
            return view, roster_row["result_status"]

        level = self.db.get(GradeLevel, 1)
        level.is_passing = True
        self.db.commit()
        self.assertEqual(statuses(), ("pass", "pass"))
        level.is_passing = False
        self.db.commit()
        self.assertEqual(statuses(), ("fail", "fail"))

    def test_long_exam_name_fits_term_on_create_and_update(self):
        self.assertEqual(Mark.__table__.c.term.type.length, 120)
        long_name = "Annual " + "Final " * 17 + "Examination"
        self.assertEqual(len(long_name), 120)
        self.db.add_all([
            Examination(exam_id=6, school_id=1, type_id=1, year_id=1,
                         name=long_name, status="draft",
                         result_format_expectation="marks"),
            ExaminationSession(session_id=6, exam_id=6, class_id=1,
                               subject_id=3, date=date(2026, 12, 17),
                               start_time=time(9, 0), end_time=time(12, 0),
                               max_marks=100, status="scheduled"),
        ])
        self.db.commit()
        exam = self.db.get(Examination, 6)
        session = self.db.get(ExaminationSession, 6)

        mark = repo.create_session_mark(
            self.db, session, exam, 1, 3,
            {"assessment_status": "present", "score": 65}, 101,
        )
        self.assertEqual(mark.term, long_name)
        self.assertEqual(len(mark.term), 120)

        explicit_term = "Custom " + "Label " * 18 + "Value"
        self.assertEqual(len(explicit_term), 120)
        updated = repo.update_session_mark(
            self.db, mark, {"term": explicit_term, "assessment_status": "present",
                            "score": 70},
        )
        self.assertEqual(updated.term, explicit_term)

    def test_teacher_examination_counts_follow_subject_enrollment(self):
        self._add_mark(1, 1, 80)
        self._add_mark(1, 2, 70)
        self.db.add_all([
            StudentSubject(student_id=1, subject_id=3, academic_year_id=1,
                           state="enrolled"),
            StudentSubject(student_id=2, subject_id=3, academic_year_id=1,
                           state="dropped"),
        ])
        self.db.commit()

        result = repo.teacher_examinations(
            self.db, 1, 7, class_id=1, subject_id=3, status="published",
        )
        session = result["examinations"][0]["sessions"][0]
        self.assertEqual(
            (session["total_students"], session["entered"], session["missing"]),
            (1, 1, 0),
        )
        self.assertEqual(session["draft"], 1)

        exam = self.db.get(Examination, 1)
        exam_session = self.db.get(ExaminationSession, 1)
        roster = repo.session_roster(self.db, exam_session, exam)
        self.assertEqual(roster["summary"]["total"], 1)
        self.assertEqual(roster["summary"]["missing"], 0)

    def test_history_orders_by_start_date_before_year_identifier(self):
        self._add_mark(1, 1, 80, workflow="published")
        self.db.add_all([
            AcademicYear(year_id=10, school_id=1, name="2024-25",
                         start_date=date(2024, 6, 1), end_date=date(2025, 5, 31)),
            Examination(exam_id=7, school_id=1, type_id=1, year_id=10,
                         name="Older Exam", status="published",
                         result_format_expectation="marks"),
            ExaminationSession(session_id=7, exam_id=7, class_id=1,
                               subject_id=3, date=date(2024, 12, 1),
                               start_time=time(9, 0), end_time=time(12, 0),
                               max_marks=100, status="scheduled"),
        ])
        self.db.commit()
        older_mark = repo.create_session_mark(
            self.db, self.db.get(ExaminationSession, 7),
            self.db.get(Examination, 7), 1, 3,
            {"assessment_status": "present", "score": 55}, 101,
        )
        older_mark.workflow_status = "published"
        self.db.commit()

        history = repo.exam_results_history(self.db, 1, 1)
        self.assertEqual(
            [item["exam_id"] for item in history["history"]], [1, 7]
        )


if __name__ == "__main__":
    unittest.main()
