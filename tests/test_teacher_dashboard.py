"""Tests for the teacher dashboard aggregate endpoint.

The dashboard is one read-only snapshot assembled in the reports service. It
must never accept a teacher/class/school id from the caller, must scope every
query to the JWT-derived school, and must not invent data that has no source
row. These tests work at the repository and router-handler boundary, exactly
like the teacher portal workflow tests.
"""
import importlib
import sys
import unittest
from datetime import date, datetime, time, timedelta
from unittest.mock import patch

from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from common.database import get_db
from common.dependencies import CurrentUser, get_current_user
from common.exception_handlers import register_exception_handlers
from common.exceptions import ForbiddenError
from common.models import (
    AcademicEvent, AcademicYear, Attendance, AttendanceSession, Base,
    Broadcast, ClassTeacherAssignment, Examination, ExaminationSession,
    ExaminationType, GradeScale, Holiday, LeaveRequest, Mark, Period, School,
    SchoolClass, Staff, Student, Subject, TeacherClassSubject, TimetableEntry,
)
import services.communication_service.repository as comm_repo
import services.reports_service.repository as reports_repo

TABLES = [
    "schools", "users", "staff", "classes", "students", "subjects",
    "academic_years", "teacher_class_subjects", "class_teacher_assignments",
    "teacher_permissions", "attendance", "attendance_sessions",
    "attendance_history", "attendance_correction_requests",
    "examination_types", "examinations", "examination_sessions",
    "grade_scales", "grade_levels", "student_subjects", "marks",
    "mark_corrections", "mark_correction_requests", "teacher_notifications",
    "broadcasts", "periods", "timetable_entries", "holidays",
    "academic_events", "leave_requests", "route_students",
]


def _load_reports_router():
    path = "services/reports_service"
    sys.path.insert(0, path)
    try:
        for name in ("repository", "schemas"):
            sys.modules.pop(name, None)
        return importlib.import_module("services.reports_service.router")
    finally:
        sys.path.pop(0)
        for name in ("repository", "schemas"):
            sys.modules.pop(name, None)


class TeacherDashboardTests(unittest.TestCase):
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
        cls.router = _load_reports_router()
        cls.app = FastAPI()
        cls.app.include_router(cls.router.router)
        register_exception_handlers(cls.app)
        cls.current = {"user": None}
        cls.app.dependency_overrides[get_db] = lambda: cls._session
        cls.app.dependency_overrides[get_current_user] = lambda: cls.current["user"]

    def setUp(self):
        self.db: sessionmaker = self.Session()
        type(self)._session = self.db
        for name in reversed(TABLES):
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self.today = date(2026, 11, 30)  # a Monday
        self.day_of_week = "Mon"
        self._seed()
        self.teacher7 = CurrentUser(
            user_id=101, role="teacher", school_id=1, linked_person_id=7
        )
        self.teacher8 = CurrentUser(
            user_id=102, role="teacher", school_id=1, linked_person_id=8
        )
        self.unlinked = CurrentUser(
            user_id=105, role="teacher", school_id=1, linked_person_id=None
        )

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    @classmethod
    def tearDownClass(cls):
        cls.app.dependency_overrides.clear()
        cls.engine.dispose()

    def _as(self, user):
        type(self).current["user"] = user
        return TestClient(self.app)

    def _freeze_now(self, moment: datetime):
        frozen = type(
            "FrozenDatetime",
            (datetime,),
            {"now": classmethod(lambda cls, tz=None: moment)},
        )
        return patch.object(reports_repo, "datetime", frozen)

    def _seed(self, *, examinations_enabled=True):
        db = self.db
        db.add_all([
            School(
                school_id=1, name="Green Valley", address="A", pincode="1",
                city="C", state="S", primary_contact="P", primary_email="a@x.io",
                examinations_enabled=examinations_enabled, marking_system="grades",
            ),
            School(
                school_id=2, name="Other School", address="B", pincode="2",
                city="D", state="S", primary_contact="Q", primary_email="b@x.io",
            ),
            Staff(staff_id=7, school_id=1, name="Deepa Iyer", role="Teacher",
                  person_type="teacher"),
            Staff(staff_id=8, school_id=1, name="Arun Rao", role="Teacher",
                  person_type="teacher"),
            Staff(staff_id=9, school_id=2, name="Foreign Teacher", role="Teacher",
                  person_type="teacher"),
            SchoolClass(class_id=1, school_id=1, name="8-A",
                        class_teacher_staff_id=7),
            SchoolClass(class_id=2, school_id=1, name="8-B"),
            SchoolClass(class_id=9, school_id=2, name="9-A"),
            Student(student_id=1, school_id=1, class_id=1, admission_no="A1",
                    name="Riya"),
            Student(student_id=2, school_id=1, class_id=1, admission_no="A2",
                    name="Dev"),
            Student(student_id=3, school_id=1, class_id=2, admission_no="A3",
                    name="Una"),
            Student(student_id=9, school_id=2, class_id=9, admission_no="B1",
                    name="Other Student"),
            Subject(subject_id=3, school_id=1, name="Maths"),
            Subject(subject_id=4, school_id=1, name="Science"),
            Subject(subject_id=9, school_id=2, name="Other Subject"),
            AcademicYear(year_id=1, school_id=1, name="2026-27",
                         start_date=self.today - timedelta(days=30),
                         end_date=self.today + timedelta(days=300)),
            ClassTeacherAssignment(school_id=1, staff_id=7, class_id=1,
                                   academic_year_id=1, responsibility_type="primary"),
            TeacherClassSubject(staff_id=7, class_id=1, subject_id=3),
            TeacherClassSubject(staff_id=7, class_id=2, subject_id=3),
            TeacherClassSubject(staff_id=8, class_id=1, subject_id=4),
            TeacherClassSubject(staff_id=9, class_id=9, subject_id=9),
            Period(period_id=1, period_no=1, period_time="09:00 AM - 09:45 AM"),
            TimetableEntry(school_id=1, class_id=1, day_of_week=self.day_of_week,
                           period_id=1, subject_id=3, staff_id=7),
        ])
        db.commit()

    def _load(self):
        return reports_repo.teacher_dashboard(self.db, 1, 7, today=self.today)

    # ---- Identity and scope -------------------------------------------------
    def test_dashboard_uses_jwt_identity_not_client_ids(self):
        snap = self._load()
        self.assertEqual(snap["staff_id"], 7)
        self.assertEqual(snap["name"], "Deepa Iyer")
        self.assertEqual(snap["marking_system"], "grades")
        # Only teacher 7's classes: 8-A as class teacher, 8-B as subject teacher.
        self.assertEqual(
            {row["class_id"] for row in snap["classes"]}, {1, 2}
        )
        self.assertTrue(
            next(row for row in snap["classes"] if row["class_id"] == 1)["is_class_teacher"]
        )
        self.assertFalse(
            next(row for row in snap["classes"] if row["class_id"] == 2)["is_class_teacher"]
        )
        # The same guarantee must hold at the HTTP boundary: query-string ids
        # are ignored in favour of the JWT-derived school and teacher.
        resp = self._as(self.teacher7).get(
            "/reports/teachers/me/dashboard",
            params={"school_id": 2, "teacher_id": 9, "staff_id": 9, "class_id": 9},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["staff_id"], 7)
        self.assertEqual({row["class_id"] for row in body["classes"]}, {1, 2})
        self.assertEqual(resp.headers["cache-control"], "no-store")

    def test_router_refuses_unlinked_teacher(self):
        with self.assertRaises(ForbiddenError):
            self.router.teacher_dashboard(
                response=Response(), db=self.db, school_id=1, current_user=self.unlinked
            )

    def test_router_refuses_staff_who_is_not_an_active_teacher(self):
        with self.assertRaises(ForbiddenError):
            self.router.teacher_dashboard(
                response=Response(), db=self.db, school_id=1, current_user=CurrentUser(
                    user_id=106, role="teacher", school_id=1, linked_person_id=404
                )
            )

    def test_foreign_school_teacher_cannot_read_own_school_from_other_scope(self):
        self.assertIsNone(
            reports_repo.teacher_dashboard(self.db, 2, 7, today=self.today)
        )

    # ---- Sections -----------------------------------------------------------
    def test_all_sections_present_and_serializable(self):
        snap = self._load()
        for key in (
            "classes", "timetable", "pending_attendance", "pending_marks",
            "class_insights", "subject_insights", "leave_visibility",
            "upcoming_activities", "recent_broadcasts",
        ):
            self.assertIn(key, snap)
        model = self.router.TeacherDashboardRead(**snap)
        self.assertEqual(model.staff_id, 7)
        self.assertEqual(model.today, self.today)

    def test_timetable_is_for_today_and_own_classes_only(self):
        snap = self._load()
        timetable = snap["timetable"]
        self.assertEqual(timetable["date"], self.today)
        self.assertEqual(timetable["day_of_week"], "Mon")
        self.assertEqual(len(timetable["periods"]), 1)
        period = timetable["periods"][0]
        self.assertEqual(period["class_id"], 1)
        self.assertEqual(period["subject_name"], "Maths")
        self.assertEqual(period["start_time"], time(9, 0))

    def test_pending_attendance_lists_unmarked_assignments(self):
        snap = self._load()
        pending = snap["pending_attendance"]
        self.assertEqual(pending["count"], 2)  # one per (class, subject) pair
        pairs = {(row["class_id"], row["subject_id"]) for row in pending["items"]}
        self.assertEqual(pairs, {(1, 3), (2, 3)})
        for row in pending["items"]:
            self.assertEqual(row["workflow_status"], "not_started")
            self.assertEqual(row["total"], 2 if row["class_id"] == 1 else 1)

    def test_pending_attendance_excludes_submitted_sheet(self):
        session = AttendanceSession(
            school_id=1, class_id=1, subject_id=3,
            attendance_date=self.today, scope_key="subject:3",
            responsible_staff_id=7, workflow_status="submitted",
        )
        self.db.add(session)
        self.db.flush()
        self.db.add_all([
            Attendance(student_id=1, class_id=1, date=self.today,
                       status="Present", workflow_status="submitted",
                       marked_by=7, session_id=session.session_id),
            Attendance(student_id=2, class_id=1, date=self.today,
                       status="Present", workflow_status="submitted",
                       marked_by=7, session_id=session.session_id),
        ])
        self.db.commit()
        snap = self._load()
        pairs = {
            (row["class_id"], row["subject_id"])
            for row in snap["pending_attendance"]["items"]
        }
        self.assertEqual(pairs, {(2, 3)})

    def test_draft_progress_counts_only_completed_attendance_choices(self):
        session = AttendanceSession(
            school_id=1, class_id=1, subject_id=3,
            attendance_date=self.today, scope_key="subject:3",
            responsible_staff_id=7, workflow_status="draft",
        )
        self.db.add(session)
        self.db.flush()
        self.db.add_all([
            Attendance(student_id=1, class_id=1, date=self.today,
                       status="Present", workflow_status="draft",
                       marked_by=7, session_id=session.session_id),
            Attendance(student_id=2, class_id=1, date=self.today,
                       status="Unmarked", workflow_status="draft",
                       marked_by=7, session_id=session.session_id),
        ])
        self.db.commit()
        snap = self._load()
        item = next(
            row for row in snap["pending_attendance"]["items"]
            if row["class_id"] == 1 and row["subject_id"] == 3
        )
        self.assertEqual(item["workflow_status"], "draft")
        self.assertEqual(item["marked"], 1)
        self.assertEqual(item["total"], 2)
        self.assertEqual(item["missing"], 1)

    def test_draft_progress_uses_active_roster_for_marked_count(self):
        session = AttendanceSession(
            school_id=1, class_id=1, subject_id=3,
            attendance_date=self.today, scope_key="subject:3",
            responsible_staff_id=7, workflow_status="draft",
        )
        self.db.add(session)
        self.db.flush()
        self.db.add_all([
            Attendance(student_id=1, class_id=1, date=self.today,
                       status="Present", workflow_status="draft",
                       marked_by=7, session_id=session.session_id),
            Attendance(student_id=2, class_id=1, date=self.today,
                       status="Unmarked", workflow_status="draft",
                       marked_by=7, session_id=session.session_id),
        ])
        student1 = self.db.query(Student).filter(Student.student_id == 1).one()
        student1.is_active = False
        self.db.commit()
        snap = self._load()
        item = next(
            row for row in snap["pending_attendance"]["items"]
            if row["class_id"] == 1 and row["subject_id"] == 3
        )
        self.assertEqual(item["workflow_status"], "draft")
        self.assertEqual(item["marked"], 0)
        self.assertEqual(item["total"], 1)
        self.assertEqual(item["missing"], 1)

    def test_today_counts_use_active_roster_and_distinct_students_on_leave(self):
        self.db.add_all([
            Attendance(student_id=1, class_id=1, date=self.today,
                       status="Present", workflow_status="submitted", marked_by=7),
            Attendance(student_id=2, class_id=1, date=self.today,
                       status="Absent", workflow_status="submitted", marked_by=7),
            LeaveRequest(school_id=1, requester_type="student", requester_name="Riya",
                         student_id=1, from_date=self.today, to_date=self.today,
                         status="Approved", leave_type="Sick Leave"),
            LeaveRequest(school_id=1, requester_type="student", requester_name="Riya",
                         student_id=1, from_date=self.today, to_date=self.today,
                         status="Approved", leave_type="Sick Leave"),
        ])
        self.db.flush()
        student2 = self.db.query(Student).filter(Student.student_id == 2).one()
        student2.is_active = False
        self.db.commit()
        snap = self._load()
        row = next(row for row in snap["classes"] if row["class_id"] == 1)
        self.assertEqual(row["student_count"], 1)
        self.assertEqual(row["attendance"]["marked"], 1)
        self.assertEqual(row["attendance"]["present"], 1)
        self.assertEqual(row["attendance"]["absent"], 0)
        self.assertEqual(row["attendance"]["leave"], 1)

    def test_pending_attendance_skips_draft_owned_by_another_teacher(self):
        self.db.add(AttendanceSession(
            school_id=1, class_id=1, subject_id=3, attendance_date=self.today,
            scope_key="subject:3", responsible_staff_id=8, workflow_status="draft",
        ))
        self.db.commit()
        snap = self._load()
        pairs = {
            (row["class_id"], row["subject_id"])
            for row in snap["pending_attendance"]["items"]
        }
        self.assertEqual(pairs, {(2, 3)})
        self.assertFalse(
            any(row["workflow_status"] == "not_started" and row["class_id"] == 1
                for row in snap["pending_attendance"]["items"])
        )

    def test_pending_marks_ignores_marks_from_inactive_students(self):
        exam_type = ExaminationType(school_id=1, name="Unit Test")
        self.db.add(exam_type)
        self.db.flush()
        exam = Examination(
            school_id=1, type_id=exam_type.type_id, year_id=1,
            name="Terminal", status="published",
        )
        self.db.add(exam)
        self.db.flush()
        session = ExaminationSession(
            exam_id=exam.exam_id, class_id=1, subject_id=3,
            date=self.today, start_time=time(10, 0), end_time=time(11, 0),
            max_marks=100, status="scheduled",
        )
        self.db.add(session)
        self.db.flush()
        self.db.add(Mark(
            student_id=2, subject_id=3, term="Terminal", score=80,
            max_marks=100, examination_session_id=session.session_id,
        ))
        self.db.flush()
        student2 = self.db.query(Student).filter(Student.student_id == 2).one()
        student2.is_active = False
        self.db.commit()
        snap = self._load()
        self.assertEqual(snap["pending_marks"]["count"], 1)
        item = snap["pending_marks"]["items"][0]
        self.assertEqual(item["entered"], 0)
        self.assertEqual(item["total"], 1)
        self.assertEqual(item["missing"], 1)

    def test_class_insights_are_class_teacher_only(self):
        snap = self._load()
        self.assertEqual([row["class_id"] for row in snap["class_insights"]], [1])
        insight = snap["class_insights"][0]
        self.assertEqual(insight["total_students"], 2)
        self.assertEqual(len(insight["trend"]), 14)

    def test_subject_insights_follow_assignments(self):
        with self._freeze_now(datetime(2026, 11, 30, 8, 0)):
            snap = self._load()
        self.assertEqual(
            {(row["class_id"], row["subject_id"]) for row in snap["subject_insights"]},
            {(1, 3), (2, 3)},
        )
        insight = next(row for row in snap["subject_insights"] if row["class_id"] == 1)
        self.assertEqual(insight["next_period"]["entry_id"], 1)
        self.assertEqual(insight["next_period"]["date"], self.today)

    def test_leave_visibility_only_for_class_teacher(self):
        self.db.add(LeaveRequest(
            school_id=1, requester_type="student", requester_name="Riya",
            student_id=1, from_date=self.today, to_date=self.today + timedelta(days=2),
            status="Approved", leave_type="Sick Leave",
        ))
        self.db.commit()
        snap = self._load()
        self.assertEqual([row["class_id"] for row in snap["leave_visibility"]], [1])
        self.assertEqual(snap["leave_visibility"][0]["items"][0]["student_name"], "Riya")

    def test_examinations_disabled_suppresses_exam_data(self):
        self.db.execute(
            Base.metadata.tables["schools"].update().where(
                Base.metadata.tables["schools"].c.school_id == 1
            ).values(examinations_enabled=False)
        )
        exam_type = ExaminationType(school_id=1, name="Unit Test")
        self.db.add(exam_type)
        self.db.flush()
        exam = Examination(
            school_id=1, type_id=exam_type.type_id, year_id=1,
            name="Terminal", status="published",
        )
        self.db.add(exam)
        self.db.flush()
        self.db.add(ExaminationSession(
            exam_id=exam.exam_id, class_id=1, subject_id=3,
            date=self.today, start_time=time(10, 0), end_time=time(11, 0),
            max_marks=100, status="scheduled",
        ))
        self.db.commit()
        snap = self._load()
        self.assertEqual(snap["pending_marks"]["count"], 0)
        self.assertFalse(
            any(row["activity_type"] == "exam" for row in snap["upcoming_activities"])
        )

    def test_pending_marks_and_upcoming_activities_use_real_rows(self):
        exam_type = ExaminationType(school_id=1, name="Unit Test")
        self.db.add(exam_type)
        self.db.flush()
        exam = Examination(
            school_id=1, type_id=exam_type.type_id, year_id=1,
            name="Terminal", status="published",
        )
        self.db.add(exam)
        self.db.flush()
        session = ExaminationSession(
            exam_id=exam.exam_id, class_id=1, subject_id=3,
            date=self.today, start_time=time(10, 0), end_time=time(11, 0),
            max_marks=100, status="scheduled",
        )
        self.db.add(session)
        self.db.flush()
        self.db.add_all([
            Mark(student_id=1, subject_id=3, term="Terminal", score=88,
                 max_marks=100, examination_session_id=session.session_id),
            Holiday(school_id=1, occasion="Diwali",
                    holiday_date=self.today + timedelta(days=1)),
            AcademicEvent(
                school_id=1, year_id=1, event_type="revision", title="Revision",
                start_date=self.today + timedelta(days=2),
                end_date=self.today + timedelta(days=3),
                applicable_class_ids=[1], subject_ids=[3],
            ),
        ])
        self.db.commit()
        snap = self._load()
        self.assertEqual(snap["pending_marks"]["count"], 1)
        item = snap["pending_marks"]["items"][0]
        self.assertEqual(item["exam_name"], "Terminal")
        self.assertEqual(item["entered"], 1)
        self.assertEqual(item["missing"], 1)
        types = {row["activity_type"] for row in snap["upcoming_activities"]}
        self.assertIn("exam", types)
        self.assertIn("holiday", types)
        self.assertIn("revision", types)

    def test_percentages_use_captured_max_marks(self):
        exam_type = ExaminationType(school_id=1, name="Unit Test")
        self.db.add(exam_type)
        self.db.flush()
        exam = Examination(
            school_id=1, type_id=exam_type.type_id, year_id=1,
            name="Terminal", status="published",
        )
        self.db.add(exam)
        self.db.flush()
        session = ExaminationSession(
            exam_id=exam.exam_id, class_id=1, subject_id=3,
            date=self.today, start_time=time(10, 0), end_time=time(11, 0),
            max_marks=50, status="scheduled",
        )
        self.db.add(session)
        self.db.flush()
        self.db.add_all([
            Mark(student_id=1, subject_id=3, term="Terminal", score=30,
                 max_marks=50, examination_session_id=session.session_id),
            Mark(student_id=2, subject_id=4, term="Term 1", score=30, max_marks=100),
        ])
        self.db.commit()
        snap = self._load()
        insight = snap["class_insights"][0]
        averages = {
            row["subject_id"]: row["average"]
            for row in insight["subject_performance"]
        }
        self.assertEqual(averages[3], 60.0)  # 30/50, not raw 30
        self.assertEqual(averages[4], 30.0)  # legacy marks stay out of 100
        # Neither student has attendance, but marks alone can put a student on
        # the attention list. 30/50 is 60%, so only the legacy 30% is flagged.
        reasons = {row["student_id"]: row["reason"] for row in insight["attention_students"]}
        self.assertEqual(reasons, {2: "Average 30%"})

    def test_examinations_disabled_gates_insights_and_calendar_events(self):
        self.db.execute(
            Base.metadata.tables["schools"].update().where(
                Base.metadata.tables["schools"].c.school_id == 1
            ).values(examinations_enabled=False)
        )
        exam_type = ExaminationType(school_id=1, name="Unit Test")
        self.db.add(exam_type)
        self.db.flush()
        exam = Examination(
            school_id=1, type_id=exam_type.type_id, year_id=1,
            name="Terminal", status="published",
        )
        self.db.add(exam)
        self.db.flush()
        session = ExaminationSession(
            exam_id=exam.exam_id, class_id=1, subject_id=3,
            date=self.today, start_time=time(10, 0), end_time=time(11, 0),
            max_marks=100, status="scheduled",
        )
        self.db.add(session)
        self.db.flush()
        self.db.add_all([
            Mark(student_id=1, subject_id=3, term="Term 1", score=30, max_marks=100),
            Mark(student_id=2, subject_id=3, term="Terminal", score=90,
                 max_marks=100, examination_session_id=session.session_id),
            AcademicEvent(
                school_id=1, year_id=1, event_type="exam_period",
                title="Exam Week", start_date=self.today + timedelta(days=1),
                end_date=self.today + timedelta(days=2),
            ),
            AcademicEvent(
                school_id=1, year_id=1, event_type="revision",
                title="Revision", start_date=self.today + timedelta(days=3),
                end_date=self.today + timedelta(days=4),
            ),
        ])
        self.db.commit()
        snap = self._load()
        insight = snap["class_insights"][0]
        averages = {
            row["subject_id"]: row["average"]
            for row in insight["subject_performance"]
        }
        self.assertEqual(averages, {3: 30.0})
        reasons = {row["student_id"]: row["reason"] for row in insight["attention_students"]}
        self.assertIn(1, reasons)
        self.assertNotIn(2, reasons)
        titles = {row["title"] for row in snap["upcoming_activities"]}
        self.assertIn("Revision", titles)
        self.assertNotIn("Exam Week", titles)

    def test_next_period_skips_holidays_but_keeps_holiday_overrides(self):
        self.db.query(TimetableEntry).delete()
        self.db.add(TimetableEntry(
            school_id=1, class_id=1, day_of_week="Tue", period_id=1,
            subject_id=3, staff_id=7,
        ))
        self.db.add(Holiday(
            school_id=1, occasion="Diwali", holiday_date=self.today + timedelta(days=1)
        ))
        self.db.commit()
        with self._freeze_now(datetime(2026, 11, 30, 8, 0)):
            snap = self._load()
        insight = next(row for row in snap["subject_insights"] if row["class_id"] == 1)
        self.assertIsNone(insight["next_period"])

        entry = self.db.query(TimetableEntry).one()
        entry.is_holiday_override = True
        self.db.commit()
        with self._freeze_now(datetime(2026, 11, 30, 8, 0)):
            snap = self._load()
        insight = next(row for row in snap["subject_insights"] if row["class_id"] == 1)
        self.assertEqual(insight["next_period"]["date"], self.today + timedelta(days=1))

    def test_next_period_skips_a_period_that_already_started(self):
        self.db.add(TimetableEntry(
            school_id=1, class_id=1, day_of_week="Tue", period_id=1,
            subject_id=3, staff_id=7,
        ))
        self.db.commit()
        with self._freeze_now(datetime(2026, 11, 30, 9, 30)):
            snap = self._load()
        insight = next(row for row in snap["subject_insights"] if row["class_id"] == 1)
        self.assertEqual(insight["next_period"]["date"], self.today + timedelta(days=1))

    def test_academic_event_filters_apply_before_the_limit(self):
        self.db.add_all([
            AcademicEvent(
                school_id=1, year_id=1, event_type="other",
                title=f"Other class {index}", start_date=self.today + timedelta(days=index),
                end_date=self.today + timedelta(days=index), applicable_class_ids=[3],
            )
            for index in range(1, 11)
        ])
        self.db.add(AcademicEvent(
            school_id=1, year_id=1, event_type="revision", title="Teacher Event",
            start_date=self.today + timedelta(days=12),
            end_date=self.today + timedelta(days=12), applicable_class_ids=[1],
        ))
        self.db.commit()
        snap = self._load()
        self.assertIn(
            "Teacher Event",
            {row["title"] for row in snap["upcoming_activities"]},
        )

    def test_recent_broadcasts_follow_teacher_visibility(self):
        self.db.add(SchoolClass(class_id=3, school_id=1, name="8-C"))
        self.db.flush()
        self.db.add_all([
            Broadcast(
                school_id=1, scope="school", role_name="Admin", sender_name="Admin",
                message="School reopening", created_at=datetime(2026, 11, 28, 9, 0),
            ),
            Broadcast(
                school_id=1, class_id=1, scope="class", role_name="Admin",
                sender_name="Admin", message="Class 8-A picnic",
                created_at=datetime(2026, 11, 29, 9, 0),
            ),
            Broadcast(
                school_id=1, class_id=3, scope="class", role_name="Admin",
                sender_name="Admin", message="Class 8-C only",
                created_at=datetime(2026, 11, 29, 10, 0),
            ),
        ])
        self.db.commit()
        snap = self._load()
        messages = {row["message"] for row in snap["recent_broadcasts"]}
        self.assertEqual(messages, {"School reopening", "Class 8-A picnic"})
        model = self.router.TeacherDashboardRead(**snap)
        self.assertEqual(len(model.recent_broadcasts), 2)

    def test_recent_broadcasts_exclude_unpublished_and_expired(self):
        self.db.add_all([
            Broadcast(
                school_id=1, scope="school", role_name="Admin", sender_name="Admin",
                message="Visible notice", publication_status="published",
                expires_at=None, created_at=datetime(2026, 11, 29, 9, 0),
            ),
            Broadcast(
                school_id=1, scope="school", role_name="Admin", sender_name="Admin",
                message="Draft notice", publication_status="draft",
                created_at=datetime(2026, 11, 29, 10, 0),
            ),
            Broadcast(
                school_id=1, scope="school", role_name="Admin", sender_name="Admin",
                message="Expired notice", publication_status="published",
                expires_at=datetime(2026, 11, 1, 9, 0),
                created_at=datetime(2026, 11, 29, 11, 0),
            ),
            Broadcast(
                school_id=1, scope="school", role_name="Admin", sender_name="Admin",
                message="Archived notice", publication_status="archived",
                created_at=datetime(2026, 11, 29, 12, 0),
            ),
        ])
        self.db.commit()
        with patch.object(comm_repo, "_now", return_value=datetime(2026, 11, 30, 8, 0)):
            snap = self._load()
        self.assertEqual(
            {row["message"] for row in snap["recent_broadcasts"]},
            {"Visible notice"},
        )

    def test_recent_broadcasts_ignore_inactive_teaching_assignments(self):
        self.db.add(SchoolClass(class_id=3, school_id=1, name="8-C"))
        self.db.flush()
        self.db.add_all([
            Broadcast(
                school_id=1, scope="school", role_name="Admin", sender_name="Admin",
                message="School note", publication_status="published",
                created_at=datetime(2026, 11, 29, 9, 0),
            ),
            Broadcast(
                school_id=1, class_id=1, scope="class", role_name="Admin",
                sender_name="Admin", message="8-A note", publication_status="published",
                created_at=datetime(2026, 11, 29, 10, 0),
            ),
            Broadcast(
                school_id=1, class_id=2, scope="class", role_name="Admin",
                sender_name="Admin", message="8-B note", publication_status="published",
                created_at=datetime(2026, 11, 29, 11, 0),
            ),
            Broadcast(
                school_id=1, class_id=3, scope="class", role_name="Admin",
                sender_name="Admin", message="8-C note", publication_status="published",
                created_at=datetime(2026, 11, 29, 12, 0),
            ),
        ])
        assignment = (
            self.db.query(TeacherClassSubject)
            .filter_by(staff_id=7, class_id=2, subject_id=3)
            .one()
        )
        assignment.is_active = False
        self.db.commit()
        snap = self._load()
        self.assertEqual(
            {row["message"] for row in snap["recent_broadcasts"]},
            {"School note", "8-A note"},
        )


if __name__ == "__main__":
    unittest.main()
