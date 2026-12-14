"""Security and workflow tests for the Teacher Portal redesign.

These tests deliberately work at the repository/handler boundary: payloads may
contain hostile ids, but actor identity always comes from CurrentUser (the JWT
equivalent), and school scope always comes from require_school_scope (the token
equivalent).
"""
import importlib
import sys
import unittest
from datetime import date, datetime, time, timedelta
from unittest.mock import patch

from pydantic import ValidationError
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from common.dependencies import CurrentUser
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError
from common.models import (
    AcademicYear, Attendance, AttendanceHistory, Base, Broadcast,
    ClassTeacherAssignment, Examination, ExaminationSession, ExaminationType,
    GalleryAlbum, GradeLevel, GradeScale, Mark, MarkCorrection,
    MarkCorrectionRequest, Media, School, SchoolClass, SchoolNotification,
    Staff, Student, Subject, TeacherNotification, TeacherPermission, User,
)
from common import teacher_scope
from common.teacher_notifications import notify_teacher
import services.attendance_service.repository as attendance_repo
import services.marks_service.repository as marks_repo
import services.communication_service.repository as communication_repo
import services.media_service.repository as media_repo

TABLES = [
    "schools", "users", "staff", "classes", "students", "subjects",
    "academic_years", "teacher_class_subjects", "class_teacher_assignments",
    "teacher_permissions", "attendance", "attendance_sessions",
    "attendance_history", "attendance_correction_requests",
    "school_notifications",
    "examination_types", "examinations", "examination_sessions",
    "grade_scales", "grade_levels", "student_subjects", "marks",
    "mark_corrections", "mark_correction_requests", "teacher_notifications",
    "broadcasts",
    "gallery_categories", "gallery_albums", "media", "gallery_media_students",
]


def _load_router(service: str):
    """Import a service router without leaking its generic module aliases."""
    path = f"services/{service}_service"
    sys.path.insert(0, path)
    try:
        for name in ("repository", "schemas", "bulk"):
            sys.modules.pop(name, None)
        return importlib.import_module(f"services.{service}_service.router")
    finally:
        sys.path.pop(0)
        for name in ("repository", "schemas", "bulk"):
            sys.modules.pop(name, None)


class TeacherPortalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")

        @event.listens_for(cls.engine, "connect")
        def _sqlite_helpers(dbapi_connection, _record):
            # Broadcast.created_at uses Postgres timezone()/now(). SQLite
            # needs the same shim the existing broadcast tests register.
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
        cls.attendance_router = _load_router("attendance")
        cls.communication_router = _load_router("communication")
        cls.marks_router = _load_router("marks")
        cls.media_router = _load_router("media")
        cls.attendance_schemas = importlib.import_module(
            "services.attendance_service.schemas"
        )
        cls.communication_schemas = importlib.import_module(
            "services.communication_service.schemas"
        )

    def setUp(self):
        self.db: Session = self.Session()
        for name in reversed(TABLES):
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self._seed()
        self.teacher7 = CurrentUser(
            user_id=101, role="teacher", school_id=1, linked_person_id=7
        )
        self.teacher8 = CurrentUser(
            user_id=102, role="teacher", school_id=1, linked_person_id=8
        )
        self.teacher99 = CurrentUser(
            user_id=104, role="teacher", school_id=1, linked_person_id=99
        )
        self.unlinked = CurrentUser(
            user_id=105, role="teacher", school_id=1, linked_person_id=None
        )
        self.admin1 = CurrentUser(
            user_id=103, role="admin", school_id=1, linked_person_id=None
        )

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def _seed(self):
        today = date.today()
        self.db.add_all([
            School(school_id=1, name="Green Valley", address="A", pincode="1",
                   city="C", state="S", primary_contact="P", primary_email="a@x.io",
                   examinations_enabled=True),
            School(school_id=2, name="Other School", address="B", pincode="2",
                   city="D", state="S", primary_contact="Q", primary_email="b@x.io",
                   examinations_enabled=True),
            Staff(staff_id=7, school_id=1, name="Deepa Iyer", role="Teacher",
                  person_type="teacher"),
            Staff(staff_id=8, school_id=1, name="Arun Rao", role="Teacher",
                  person_type="teacher"),
            Staff(staff_id=9, school_id=2, name="Foreign Teacher", role="Teacher",
                  person_type="teacher"),
            Staff(staff_id=99, school_id=1, name="Class Only Teacher", role="Teacher",
                  person_type="teacher"),
            User(user_id=101, school_id=1, role="teacher", username="deepa.iyer",
                 password_hash="x", linked_person_id=7),
            User(user_id=102, school_id=1, role="teacher", username="arun.rao",
                 password_hash="x", linked_person_id=8),
            User(user_id=103, school_id=1, role="admin", username="admin1",
                 password_hash="x"),
            User(user_id=104, school_id=1, role="teacher", username="class.only",
                 password_hash="x", linked_person_id=99),
            User(user_id=105, school_id=1, role="teacher", username="unlinked",
                 password_hash="x"),
            SchoolClass(class_id=1, school_id=1, name="8-A", class_teacher_staff_id=7),
            SchoolClass(class_id=2, school_id=1, name="8-B"),
            SchoolClass(class_id=3, school_id=1, name="8-C", class_teacher_staff_id=99),
            SchoolClass(class_id=9, school_id=2, name="9-A"),
            Student(student_id=1, school_id=1, class_id=1, admission_no="A1",
                    name="Riya"),
            Student(student_id=2, school_id=1, class_id=1, admission_no="A2",
                    name="Dev"),
            Student(student_id=3, school_id=1, class_id=2, admission_no="A3",
                    name="Una"),
            Student(student_id=4, school_id=1, class_id=3, admission_no="A4",
                    name="Meera"),
            Student(student_id=9, school_id=2, class_id=9, admission_no="B1",
                    name="Other Student"),
            Subject(subject_id=3, school_id=1, name="Maths"),
            Subject(subject_id=4, school_id=1, name="Science"),
            Subject(subject_id=9, school_id=2, name="Other Subject"),
            AcademicYear(year_id=1, school_id=1, name="2026-27",
                         start_date=today - timedelta(days=30),
                         end_date=today + timedelta(days=300)),
            ClassTeacherAssignment(school_id=1, staff_id=7, class_id=1,
                                   academic_year_id=1, responsibility_type="primary"),
            ClassTeacherAssignment(school_id=1, staff_id=7, class_id=2,
                                   responsibility_type="primary",
                                   valid_from=today - timedelta(days=10),
                                   valid_to=today - timedelta(days=1)),
            TeacherPermission(school_id=1, staff_id=7,
                              permission_key="school_broadcast"),
        ])
        # Teacher 7 teaches Maths in 8-A; teacher 8 teaches Science there.
        # Imports are deferred to avoid colliding with the generic repository
        # aliases used by service routers.
        from common.models import TeacherClassSubject
        self.db.add_all([
            TeacherClassSubject(staff_id=7, class_id=1, subject_id=3),
            TeacherClassSubject(staff_id=8, class_id=1, subject_id=4),
            TeacherClassSubject(staff_id=9, class_id=9, subject_id=9),
        ])
        self.db.commit()

    # ---- Responsibility resolution -----------------------------------------
    def test_responsibilities_are_explicit_and_effective_dated(self):
        self.assertTrue(teacher_scope.is_class_teacher(self.db, 7, 1))
        # The expired explicit assignment must not be treated as current.
        self.assertFalse(teacher_scope.is_class_teacher(self.db, 7, 2))
        # The legacy pointer is a read-only compatibility fallback.
        self.assertTrue(teacher_scope.is_class_teacher(self.db, 99, 3))
        self.assertTrue(teacher_scope.can_monitor_class(self.db, 99, 3))
        # Attendance writes belong to the Class Teacher. A subject-only
        # assignment never grants a write, even in the same class.
        self.assertTrue(
            teacher_scope.can_mark_attendance(self.db, 99, 3, school_id=1)
        )
        self.assertTrue(
            teacher_scope.can_mark_attendance(self.db, 7, 1, 3, school_id=1)
        )
        self.assertTrue(
            teacher_scope.can_mark_attendance(self.db, 7, 1, 4, school_id=1)
        )
        self.assertFalse(
            teacher_scope.can_mark_attendance(self.db, 8, 1, 4, school_id=1)
        )
        # A responsibility from another school cannot authorize this writer.
        self.assertFalse(
            teacher_scope.can_mark_attendance(self.db, 7, 9, 3, school_id=1)
        )

    def test_permissions_and_tenant_isolation(self):
        self.assertTrue(
            teacher_scope.has_permission(self.db, 7, 1, "school_broadcast")
        )
        self.assertFalse(
            teacher_scope.has_permission(self.db, 8, 1, "school_broadcast")
        )
        # A permission granted in school 1 never applies in school 2.
        self.assertFalse(
            teacher_scope.has_permission(self.db, 7, 2, "school_broadcast")
        )
        snapshot = teacher_scope.responsibilities(self.db, 7, 1)
        self.assertEqual(snapshot["staff_id"], 7)
        self.assertEqual(snapshot["permissions"], ["school_broadcast"])
        self.assertEqual(
            [row["class_id"] for row in snapshot["class_teacher_classes"]], [1]
        )

    def test_unlinked_teacher_cannot_resolve_as_an_actor(self):
        with self.assertRaises(ForbiddenError):
            teacher_scope.require_teacher_actor(self.unlinked)

    def test_class_teacher_reads_other_subject_marks_read_only(self):
        # Teacher 8 teaches Science in 8-A but nothing in 8-C. Teacher 99
        # coordinates 8-C, so they can monitor that class's marks without
        # gaining any write access to another teacher's subject.
        self.db.add(Mark(student_id=4, subject_id=3, term="Term 1", score=88, max_marks=100))
        self.db.commit()
        rows = self.marks_router.get_class_marks(
            class_id=3, term="Term 1", school_id=None,
            db=self.db, current_user=self.teacher99,
        )
        self.assertEqual([row.score for row in rows], [88])
        other = self.marks_router.get_class_marks(
            class_id=3, term="Term 1", school_id=None,
            db=self.db, current_user=self.teacher8,
        )
        self.assertEqual(other, [])
        with self.assertRaises(ForbiddenError):
            self.marks_router.upsert_mark(
                student_id=4, subject_id=3,
                payload=self.marks_router.MarkUpsert(term="Term 1", score=99),
                db=self.db, current_user=self.teacher99,
            )

    # ---- Attendance workflow ------------------------------------------------
    def _draft_attendance(self):
        session = attendance_repo.get_or_create_session(
            self.db, school_id=1, class_id=1, subject_id=None,
            attendance_date=date.today(), staff_id=7,
        )
        attendance_repo.save_session_draft(
            self.db, session,
            [
                {"student_id": 1, "status": "Present"},
                {"student_id": 2, "status": "Absent"},
            ],
            staff_id=7, user_id=101,
        )
        return session

    def test_attendance_draft_submission_is_owner_only(self):
        session = self._draft_attendance()
        with self.assertRaises(ForbiddenError):
            # Teacher 8 teaches another subject in this class and must not
            # submit teacher 7's sheet.
            self.attendance_router.submit_attendance_session(
                session.session_id, self.db, 1, self.teacher8
            )
        result = self.attendance_router.submit_attendance_session(
            session.session_id, self.db, 1, self.teacher7
        )
        self.assertEqual(result["workflow_status"], "submitted")

    def test_submitted_attendance_cannot_be_overwritten_or_mass_assigned(self):
        session = self._draft_attendance()
        attendance_repo.submit_session(self.db, session, 101)
        with self.assertRaises(ForbiddenError):
            attendance_repo.mark_bulk(
                self.db, 1, date.today(),
                [{"student_id": 1, "status": "Absent"}], 7,
            )
        payload = self.attendance_schemas.AttendanceSessionCreate(
            class_id=1, date=date.today() - timedelta(days=1), subject_id=None,
            entries=[{"student_id": 3, "status": "Present"}],
        )
        # Student 3 belongs to another class: mass assignment is rejected.
        with self.assertRaises(NotFoundError):
            self.attendance_router.save_attendance_session(
                payload, self.db, 1, self.teacher7
            )

    def test_attendance_correction_requires_approval_and_appends_history(self):
        session = self._draft_attendance()
        attendance_repo.submit_session(self.db, session, 101)
        rows = attendance_repo.session_rows(self.db, session.session_id)
        row = next(item for item in rows if item.student_id == 2)
        request = attendance_repo.create_attendance_correction_request(
            self.db, school_id=1, attendance=row, requested_status="Present",
            reason="Bus delay", user_id=101, staff_id=7,
        )
        self.assertEqual(row.status, "Absent")
        approved = attendance_repo.decide_attendance_correction_request(
            self.db, 1, request.request_id, True, 103, "Verified"
        )
        self.assertEqual(approved.status, "approved")
        self.db.refresh(row)
        self.assertEqual((row.status, row.workflow_status), ("Present", "locked"))

    def test_subject_teacher_cannot_write_or_correct_attendance(self):
        session_payload = self.attendance_schemas.AttendanceSessionCreate(
            class_id=1, date=date.today(), subject_id=None,
            entries=[{"student_id": 1, "status": "Present"}],
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.save_attendance_session(
                session_payload, self.db, 1, self.teacher8
            )
        subject_scoped = self.attendance_schemas.AttendanceSessionCreate(
            class_id=1, date=date.today(), subject_id=3,
            entries=[{"student_id": 1, "status": "Present"}],
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.save_attendance_session(
                subject_scoped, self.db, 1, self.teacher7
            )

        mark_payload = self.attendance_schemas.AttendanceMarkBulk(
            class_id=1, date=date.today(),
            entries=[{"student_id": 1, "status": "Present"}],
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.mark_attendance(
                mark_payload, self.db, 1, self.teacher8
            )

        submitted = self._draft_attendance()
        attendance_repo.submit_session(self.db, submitted, 101)
        row = next(
            item for item in attendance_repo.session_rows(self.db, submitted.session_id)
            if item.student_id == 2
        )
        correction = self.attendance_schemas.AttendanceCorrectionCreate(
            attendance_id=row.attendance_id, requested_status="Present",
            reason="Bus delay",
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.create_attendance_correction(
                correction, self.db, 1, self.teacher8
            )

    def test_direct_writes_reject_cross_school_and_future_dates(self):
        foreign_teacher = CurrentUser(
            user_id=106, role="teacher", school_id=2, linked_person_id=9
        )
        payload = self.attendance_schemas.AttendanceMarkBulk(
            class_id=1, date=date.today(),
            entries=[{"student_id": 1, "status": "Present"}],
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.mark_attendance(
                payload, self.db, 2, foreign_teacher
            )

        foreign_class = self.attendance_schemas.AttendanceMarkBulk(
            class_id=9, date=date.today(),
            entries=[{"student_id": 9, "status": "Present"}],
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.mark_attendance(
                foreign_class, self.db, 2, foreign_teacher
            )

        future = self.attendance_schemas.AttendanceMarkBulk(
            class_id=1, date=date.today() + timedelta(days=1),
            entries=[{"student_id": 1, "status": "Present"}],
        )
        with self.assertRaises(AppError):
            self.attendance_router.mark_attendance(
                future, self.db, 1, self.teacher7
            )

    def test_submitted_sheet_locks_edits_and_unmarked_blocks_submission(self):
        submitted = self._draft_attendance()
        result = self.attendance_router.submit_attendance_session(
            submitted.session_id, self.db, 1, self.teacher7
        )
        self.assertEqual(result["workflow_status"], "submitted")

        edit = self.attendance_schemas.AttendanceSessionCreate(
            class_id=1, date=date.today(), subject_id=None,
            entries=[{"student_id": 1, "status": "Absent"}],
        )
        with self.assertRaises(ConflictError):
            self.attendance_router.save_attendance_session(
                edit, self.db, 1, self.teacher7
            )

        earlier = date.today() - timedelta(days=1)
        unmarked = attendance_repo.get_or_create_session(
            self.db, school_id=1, class_id=1, subject_id=None,
            attendance_date=earlier, staff_id=7,
        )
        attendance_repo.save_session_draft(
            self.db, unmarked,
            [{"student_id": 1, "status": "Unmarked"}],
            staff_id=7, user_id=101,
        )
        with self.assertRaises(ConflictError):
            self.attendance_router.submit_attendance_session(
                unmarked.session_id, self.db, 1, self.teacher7
            )

    def test_correction_route_notifies_admin_and_is_school_scoped(self):
        submitted = self._draft_attendance()
        attendance_repo.submit_session(self.db, submitted, 101)
        row = next(
            item for item in attendance_repo.session_rows(self.db, submitted.session_id)
            if item.student_id == 2
        )
        payload = self.attendance_schemas.AttendanceCorrectionCreate(
            attendance_id=row.attendance_id, requested_status="Present",
            reason="Bus delay",
        )
        created = self.attendance_router.create_attendance_correction(
            payload, self.db, 1, self.teacher7
        )
        self.assertEqual(created["status"], "pending")
        listed = self.attendance_router.list_attendance_corrections(
            status="pending", db=self.db, school_id=1, current_user=self.admin1
        )
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["date"], row.date.isoformat())
        notice = self.db.query(SchoolNotification).one()
        self.assertEqual(notice.school_id, 1)
        self.assertEqual(notice.type, "Attendance")

        foreign_admin = CurrentUser(
            user_id=107, role="admin", school_id=2, linked_person_id=None
        )
        decision = self.attendance_schemas.AttendanceCorrectionDecision(
            approve=True, decision_note="Verified"
        )
        with self.assertRaises(NotFoundError):
            self.attendance_router.decide_attendance_correction(
                created["request_id"], decision, self.db, 2, foreign_admin
            )
        approved = self.attendance_router.decide_attendance_correction(
            created["request_id"], decision, self.db, 1, self.admin1
        )
        self.assertEqual(approved["status"], "approved")

    def test_history_and_monthly_range_are_school_and_assignment_scoped(self):
        submitted = self._draft_attendance()
        attendance_repo.submit_session(self.db, submitted, 101)
        attendance_row = next(
            item for item in attendance_repo.session_rows(self.db, submitted.session_id)
            if item.student_id == 2
        )

        today = date.today()
        summary = self.attendance_router.class_attendance_range(
            class_id=1, date_from=today, date_to=today,
            db=self.db, school_id=1, current_user=self.teacher7,
        )
        self.assertEqual(summary["present"], 1)
        self.assertEqual(summary["absent"], 1)
        self.assertEqual(summary["marked_days"], 2)
        self.assertEqual(
            sorted(student["student_id"] for student in summary["students"]), [1, 2]
        )

        # A Subject Teacher gets the same read-only roll-up for classes they
        # teach. Write and correction authority remains Class Teacher-only.
        roster = self.attendance_router.class_attendance_sheet(
            class_id=1, on_date=today, db=self.db, school_id=1,
            current_user=self.teacher8,
        )
        self.assertEqual(len(roster), 2)
        subject_range = self.attendance_router.class_attendance_range(
            class_id=1, date_from=today, date_to=today,
            db=self.db, school_id=1, current_user=self.teacher8,
        )
        self.assertEqual(subject_range["present"], 1)
        self.assertEqual(subject_range["absent"], 1)
        subject_summary = self.attendance_router.class_summary(
            class_id=1, on_date=today, db=self.db, school_id=1,
            current_user=self.teacher8,
        )
        self.assertEqual(subject_summary["class_id"], 1)
        with self.assertRaises(ForbiddenError):
            self.attendance_router.class_attendance_range(
                class_id=2, date_from=today, date_to=today,
                db=self.db, school_id=1, current_user=self.teacher8,
            )

        request = attendance_repo.create_attendance_correction_request(
            self.db, school_id=1, attendance=attendance_row, requested_status="Present",
            reason="Bus delay", user_id=101, staff_id=7,
        )
        attendance_repo.decide_attendance_correction_request(
            self.db, 1, request.request_id, True, 103, "Verified"
        )
        history = self.attendance_router.attendance_history(
            student_id=2, class_id=None, date_from=None, date_to=None,
            db=self.db, school_id=1, current_user=self.teacher7,
        )
        self.assertTrue(
            any("correction approved" in (item["reason"] or "") for item in history)
        )
        self.assertTrue(all(item["student_id"] == 2 for item in history))

        foreign = CurrentUser(
            user_id=108, role="teacher", school_id=2, linked_person_id=9
        )
        with self.assertRaises(NotFoundError):
            self.attendance_router.class_attendance_range(
                class_id=1, date_from=today, date_to=today,
                db=self.db, school_id=2, current_user=foreign,
            )

    def test_subject_teacher_reads_reports_for_every_assigned_class(self):
        """A teacher with several subject assignments sees each class roll-up."""
        from common.models import TeacherClassSubject

        self.db.add(TeacherClassSubject(staff_id=8, class_id=2, subject_id=3))
        self.db.commit()
        today = date.today()
        for class_id in (1, 2):
            rollup = self.attendance_router.class_attendance_range(
                class_id=class_id, date_from=today, date_to=today,
                db=self.db, school_id=1, current_user=self.teacher8,
            )
            self.assertEqual(rollup["class_id"], class_id)
        with self.assertRaises(ForbiddenError):
            self.attendance_router.class_attendance_range(
                class_id=3, date_from=today, date_to=today,
                db=self.db, school_id=1, current_user=self.teacher8,
            )

    def test_draft_records_committed_status_transition_after_refresh(self):
        session = attendance_repo.get_or_create_session(
            self.db, school_id=1, class_id=1, subject_id=None,
            attendance_date=date.today(), staff_id=7,
        )
        attendance_repo.save_session_draft(
            self.db, session,
            [
                {"student_id": 1, "status": "Present"},
                {"student_id": 2, "status": "Absent"},
            ],
            staff_id=7, user_id=101,
        )
        row = next(
            item for item in attendance_repo.session_rows(self.db, session.session_id)
            if item.student_id == 1
        )

        # Another writer commits Absent after this session loaded the row. The
        # draft must refresh under its lock before recording the transition.
        writer = self.Session()
        try:
            external = writer.query(Attendance).filter_by(
                attendance_id=row.attendance_id
            ).one()
            external.status = "Absent"
            external.marked_by = 7
            writer.commit()
        finally:
            writer.close()

        payload = self.attendance_schemas.AttendanceSessionCreate(
            class_id=1, date=date.today(), subject_id=None,
            entries=[{"student_id": 1, "status": "Present"}],
        )
        self.attendance_router.save_attendance_session(
            payload, self.db, 1, self.teacher7
        )
        history = (
            self.db.query(AttendanceHistory)
            .filter_by(attendance_id=row.attendance_id)
            .order_by(AttendanceHistory.history_id.desc())
            .first()
        )
        self.assertIsNotNone(history)
        self.assertEqual((history.old_status, history.new_status), ("Absent", "Present"))

    def test_draft_rejects_existing_mark_from_another_class(self):
        earlier = date.today() - timedelta(days=1)
        self.db.add(Attendance(
            student_id=1, class_id=2, date=earlier, status="Present",
            marked_by=None, workflow_status="legacy",
        ))
        self.db.commit()
        payload = self.attendance_schemas.AttendanceSessionCreate(
            class_id=1, date=earlier, subject_id=None,
            entries=[{"student_id": 1, "status": "Present"}],
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.save_attendance_session(
                payload, self.db, 1, self.teacher7
            )
        stored = self.db.query(Attendance).filter_by(
            student_id=1, date=earlier
        ).one()
        self.assertEqual(stored.class_id, 2)

    def test_correction_reason_length_and_locked_status_refresh(self):
        session = self._draft_attendance()
        attendance_repo.submit_session(self.db, session, 101)
        row = next(
            item for item in attendance_repo.session_rows(self.db, session.session_id)
            if item.student_id == 2
        )
        with self.assertRaises(AppError):
            attendance_repo.create_attendance_correction_request(
                self.db, school_id=1, attendance=row, requested_status="Present",
                reason="R" * 501, user_id=101, staff_id=7,
            )

        # An approval commits after this request read the old Absent status.
        # Locking must refresh the row and reject a request for its new status.
        writer = self.Session()
        try:
            external = writer.query(Attendance).filter_by(
                attendance_id=row.attendance_id
            ).one()
            external.status = "Present"
            writer.commit()
        finally:
            writer.close()

        with self.assertRaises(ConflictError):
            attendance_repo.create_attendance_correction_request(
                self.db, school_id=1, attendance=row, requested_status="Present",
                reason="Valid reason", user_id=101, staff_id=7,
            )

    def test_attendance_writes_are_bound_to_the_academic_year_of_the_date(self):
        past = date.today() - timedelta(days=60)
        self.db.add(AcademicYear(
            year_id=2, school_id=1, name="2025-26",
            start_date=past - timedelta(days=5),
            end_date=date.today() - timedelta(days=31),
        ))
        self.db.commit()

        mark_payload = self.attendance_schemas.AttendanceMarkBulk(
            class_id=1, date=past,
            entries=[{"student_id": 1, "status": "Present"}],
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.mark_attendance(
                mark_payload, self.db, 1, self.teacher7
            )

        draft_payload = self.attendance_schemas.AttendanceSessionCreate(
            class_id=1, date=past, subject_id=None,
            entries=[{"student_id": 1, "status": "Present"}],
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.save_attendance_session(
                draft_payload, self.db, 1, self.teacher7
            )

        sheet = attendance_repo.get_or_create_session(
            self.db, school_id=1, class_id=1, subject_id=None,
            attendance_date=past, staff_id=7,
        )
        attendance_repo.save_session_draft(
            self.db, sheet,
            [
                {"student_id": 1, "status": "Present"},
                {"student_id": 2, "status": "Absent"},
            ],
            staff_id=7, user_id=101,
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.submit_attendance_session(
                sheet.session_id, self.db, 1, self.teacher7
            )
        attendance_repo.submit_session(self.db, sheet, 101)
        row = next(
            item for item in attendance_repo.session_rows(self.db, sheet.session_id)
            if item.student_id == 2
        )
        correction = self.attendance_schemas.AttendanceCorrectionCreate(
            attendance_id=row.attendance_id, requested_status="Present",
            reason="Bus delay",
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.create_attendance_correction(
                correction, self.db, 1, self.teacher7
            )

    def test_unmapped_academic_date_requires_yearless_or_legacy_responsibility(self):
        unmapped = date.today() - timedelta(days=60)
        self.assertEqual(
            attendance_repo.academic_year_for_date(self.db, 1, unmapped),
            attendance_repo.UNRESOLVED_ACADEMIC_YEAR_ID,
        )
        # No school has been configured with years for this date, so school 2
        # stays on the old unconfigured-year behavior.
        self.assertIsNone(
            attendance_repo.academic_year_for_date(self.db, 2, date.today())
        )

        year_scoped = self.attendance_schemas.AttendanceSessionCreate(
            class_id=1, date=unmapped, subject_id=None,
            entries=[{"student_id": 1, "status": "Present"}],
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.save_attendance_session(
                year_scoped, self.db, 1, self.teacher7
            )

        # A yearless assignment is still subject to its validity window.
        expired_yearless = self.attendance_schemas.AttendanceSessionCreate(
            class_id=2, date=unmapped, subject_id=None,
            entries=[{"student_id": 3, "status": "Present"}],
        )
        with self.assertRaises(ForbiddenError):
            self.attendance_router.save_attendance_session(
                expired_yearless, self.db, 1, self.teacher7
            )

        # A yearless class-teacher assignment remains eligible.
        self.db.add(ClassTeacherAssignment(
            school_id=1, staff_id=8, class_id=1, responsibility_type="primary"
        ))
        self.db.commit()
        self.attendance_router.save_attendance_session(
            year_scoped, self.db, 1, self.teacher8
        )

        # A legacy class pointer still works where no explicit record exists.
        legacy = self.attendance_schemas.AttendanceSessionCreate(
            class_id=3, date=unmapped, subject_id=None,
            entries=[{"student_id": 4, "status": "Present"}],
        )
        self.attendance_router.save_attendance_session(
            legacy, self.db, 1, self.teacher99
        )

    def test_history_is_class_scoped_for_teachers_and_historical_for_admins(self):
        today = date.today()
        earlier = today - timedelta(days=1)
        first = Attendance(
            student_id=1, class_id=1, date=today, status="Present",
            workflow_status="submitted",
        )
        second = Attendance(
            student_id=1, class_id=2, date=earlier, status="Absent",
            workflow_status="submitted",
        )
        self.db.add_all([first, second])
        self.db.flush()
        self.db.add_all([
            AttendanceHistory(
                attendance_id=first.attendance_id, student_id=1, school_id=1,
                old_status=None, new_status="Present", reason="class one",
            ),
            AttendanceHistory(
                attendance_id=second.attendance_id, student_id=1, school_id=1,
                old_status=None, new_status="Absent", reason="class two",
            ),
        ])
        self.db.commit()

        teacher_rows = self.attendance_router.attendance_history(
            student_id=1, class_id=None, date_from=None, date_to=None,
            db=self.db, school_id=1, current_user=self.teacher7,
        )
        self.assertTrue(any(row["reason"] == "class one" for row in teacher_rows))
        self.assertFalse(any(row["reason"] == "class two" for row in teacher_rows))
        self.assertTrue(all(row["class_id"] == 1 for row in teacher_rows))

        admin_rows = self.attendance_router.attendance_history(
            student_id=1, class_id=None, date_from=None, date_to=None,
            db=self.db, school_id=1, current_user=self.admin1,
        )
        self.assertEqual({row["class_id"] for row in admin_rows}, {1, 2})

        student = self.db.query(Student).filter_by(student_id=1).one()
        student.class_id = 3
        self.db.commit()
        historical = self.attendance_router.attendance_history(
            student_id=1, class_id=1, date_from=None, date_to=None,
            db=self.db, school_id=1, current_user=self.admin1,
        )
        self.assertTrue(any(row["reason"] == "class one" for row in historical))

    # ---- Marks corrections --------------------------------------------------
    def _published_math_mark(self):
        exam_type = self.db.query(ExaminationType).filter_by(type_id=1).first()
        year = self.db.query(AcademicYear).filter_by(year_id=1).first()
        session = self.db.query(ExaminationSession).filter_by(session_id=1).first()
        exam = self.db.query(Examination).filter_by(exam_id=1).first()
        if exam_type is None:
            self.db.add(ExaminationType(
                type_id=1, school_id=1, name="Half-Yearly", default_max_marks=100
            ))
            self.db.commit()
        if year is None:
            self.db.add(AcademicYear(
                year_id=1, school_id=1, name="2026-27",
                start_date=date.today(), end_date=date.today(),
            ))
            self.db.commit()
        if exam is None:
            self.db.add(Examination(
                exam_id=1, school_id=1, type_id=1, year_id=1,
                name="Half-Yearly", result_format_expectation="marks", status="draft",
            ))
            self.db.commit()
        if session is None:
            self.db.add(ExaminationSession(
                session_id=1, exam_id=1, class_id=1, subject_id=3,
                date=date.today(), start_time=time(9, 0), end_time=time(10, 0),
                max_marks=100, status="scheduled",
            ))
            self.db.commit()
        session = self.db.get(ExaminationSession, 1)
        exam = self.db.get(Examination, 1)
        mark = marks_repo.create_session_mark(
            self.db, session, exam, 1, 3, {"score": 80}, 101
        )
        marks_repo.submit_session_marks(self.db, session)
        marks_repo.publish_session_marks(self.db, session)
        return mark

    def test_mark_correction_is_teacher_requested_and_admin_approved(self):
        mark = self._published_math_mark()
        request = marks_repo.create_mark_correction_request(
            self.db, school_id=1, mark=mark,
            payload={"score": 88, "assessment_status": "present"},
            reason="Totalling error", user_id=101, staff_id=7,
        )
        self.assertEqual(mark.score, 80)
        self.assertEqual(request.status, "pending")
        decided = marks_repo.decide_mark_correction_request(
            self.db, school_id=1, request_id=request.request_id,
            approve=True, user_id=103, decision_note="Verified",
        )
        self.assertEqual(decided.status, "approved")
        self.db.refresh(mark)
        self.assertEqual(mark.score, 88)
        self.assertEqual(
            self.db.query(MarkCorrection).filter_by(mark_id=mark.mark_id).count(), 1
        )
        self.assertEqual(
            self.db.query(MarkCorrectionRequest).filter_by(status="approved").count(), 1
        )

    def test_mark_correction_rejects_foreign_subject_and_foreign_school(self):
        mark = self._published_math_mark()
        # Teacher 8 teaches Science in this class, not Maths: read-only on this
        # mark, including the correction-request workflow.
        with self.assertRaises(ForbiddenError):
            marks_repo.create_mark_correction_request(
                self.db, school_id=1, mark=mark,
                payload={"score": 90, "assessment_status": "present"},
                reason="Not my subject", user_id=102, staff_id=8,
            )
        # Class Teacher responsibility alone is not a mark-write grant either.
        with self.assertRaises(ForbiddenError):
            marks_repo.create_mark_correction_request(
                self.db, school_id=1, mark=mark,
                payload={"score": 90, "assessment_status": "present"},
                reason="Coordinator", user_id=104, staff_id=99,
            )
        self.assertIsNone(marks_repo.get_mark_in_school(self.db, 2, mark.mark_id))

    # ---- Teacher notification inbox ----------------------------------------
    def test_notification_read_state_is_recipient_owned(self):
        notify_teacher(
            self.db, school_id=1, recipient_user_id=101,
            category="marks", title="Mine", message="For teacher 7",
            source_module="marks", source_type="test",
            source_event_key="test:notification:101",
        )
        notify_teacher(
            self.db, school_id=1, recipient_user_id=102,
            category="marks", title="Theirs", message="For teacher 8",
            source_module="marks", source_type="test",
            source_event_key="test:notification:102",
        )
        self.assertEqual(
            communication_repo.unread_teacher_notification_count(self.db, 1, 101), 1
        )
        theirs = self.db.query(TeacherNotification).filter_by(
            recipient_user_id=102
        ).first()
        with self.assertRaises(NotFoundError):
            communication_repo.set_teacher_notification_read(
                self.db, 1, theirs.notification_id, 101, read=True
            )
        communication_repo.mark_all_teacher_notifications_read(self.db, 1, 101)
        self.assertEqual(
            communication_repo.unread_teacher_notification_count(self.db, 1, 101), 0
        )
        self.assertEqual(
            communication_repo.unread_teacher_notification_count(self.db, 1, 102), 1
        )

    # ---- Broadcast permission ----------------------------------------------
    def test_teacher_school_broadcast_requires_explicit_permission(self):
        payload = self.communication_schemas.BroadcastCreate(
            scope="school", message="School-wide announcement"
        )
        with self.assertRaises(ForbiddenError):
            self.communication_router.create_broadcast(
                payload, self.db, 1, self.teacher8, None
            )
        # Teacher 7 has the grant; the handler passes the permission gate and
        # reaches the repository (which needs no extra tables for this payload).
        created = self.communication_router.create_broadcast(
            payload, self.db, 1, self.teacher7, None
        )
        self.assertEqual(created.scope, "school")

    def test_teacher_class_broadcast_is_limited_to_own_classes(self):
        payload = self.communication_schemas.BroadcastCreate(
            scope="class", class_id=2, message="Another class"
        )
        # Teacher 7's expired class-2 assignment must not grant broadcast reach.
        with self.assertRaises(ForbiddenError):
            self.communication_router.create_broadcast(
                payload, self.db, 1, self.teacher7, None
            )

    # ---- Gallery workflow ---------------------------------------------------
    def _media(self, uploader_user_id: int, status: str, school_id: int = 1) -> Media:
        return media_repo.create_media_with_students(
            self.db, school_id,
            {
                "title": "Class photo",
                "posted_by": "Teacher",
                "uploader_user_id": uploader_user_id,
                "file_url": "/api/v1/media/files/photo.jpg",
                "media_kind": "image",
                "visibility": "parents",
                "publication_status": status,
                "allow_download": True,
            },
            [],
        )

    def test_gallery_upload_owner_isolation_and_admin_approval(self):
        draft = self._media(101, "draft")
        colleague = self._media(102, "draft")
        self.assertEqual(len(media_repo.list_pending_gallery_uploads(self.db, 1)), 2)
        with self.assertRaises(ForbiddenError):
            media_repo.get_media_for_write(self.db, 1, draft.media_id, self.teacher8)

        approved = media_repo.decide_gallery_upload(
            self.db, 1, draft.media_id, approve=True, decided_by=103
        )
        self.assertEqual(approved.publication_status, "published")
        self.assertIsNotNone(approved.published_at)
        rejected = media_repo.decide_gallery_upload(
            self.db, 1, colleague.media_id, approve=False, decided_by=103
        )
        self.assertEqual(rejected.publication_status, "archived")
        visible_ids = [row.media_id for row in media_repo.list_media(
            self.db, 1, parent_visible_only=True
        )]
        self.assertEqual(visible_ids, [draft.media_id])

    def test_gallery_cross_school_idor_is_not_found(self):
        other = self._media(101, "draft", school_id=2)
        with self.assertRaises(NotFoundError):
            media_repo.get_media_for_write(self.db, 1, other.media_id, self.admin1)
        with self.assertRaises(NotFoundError):
            media_repo.decide_gallery_upload(
                self.db, 1, other.media_id, approve=True, decided_by=103
            )

    def test_approval_is_idempotent_and_rejects_replay(self):
        draft = self._media(101, "draft")
        media_repo.decide_gallery_upload(
            self.db, 1, draft.media_id, approve=True, decided_by=103
        )
        with self.assertRaises(ForbiddenError):
            media_repo.decide_gallery_upload(
                self.db, 1, draft.media_id, approve=True, decided_by=103
            )

    # ---- Review finding regressions -----------------------------------------
    def test_null_year_primary_assignments_are_unique(self):
        self.db.add(ClassTeacherAssignment(
            school_id=1, staff_id=8, class_id=3, responsibility_type="primary"
        ))
        self.db.flush()
        self.db.add(ClassTeacherAssignment(
            school_id=1, staff_id=99, class_id=3, responsibility_type="primary"
        ))
        with self.assertRaises(IntegrityError):
            self.db.flush()
        self.db.rollback()

    def test_deactivated_explicit_assignment_does_not_revive_legacy_pointer(self):
        legacy = self.db.query(SchoolClass).filter_by(class_id=3).one()
        legacy.class_teacher_staff_id = 7
        self.db.add(ClassTeacherAssignment(
            school_id=1, staff_id=7, class_id=3, is_active=False
        ))
        self.db.commit()
        self.assertFalse(teacher_scope.is_class_teacher(self.db, 7, 3))
        snapshot = teacher_scope.responsibilities(self.db, 7, 1)
        self.assertNotIn(
            3, [row["class_id"] for row in snapshot["class_teacher_classes"]]
        )

    def test_subject_assignment_validity_defaults_to_today(self):
        from common.models import TeacherClassSubject

        row = self.db.query(TeacherClassSubject).filter_by(
            staff_id=7, class_id=1, subject_id=3
        ).one()
        row.valid_to = date.today() - timedelta(days=1)
        self.db.commit()
        self.assertFalse(teacher_scope.teaches_subject(self.db, 7, 1, 3))
        self.assertTrue(
            teacher_scope.teaches_subject(
                self.db, 7, 1, 3, on_date=date.today() - timedelta(days=2)
            )
        )

    def test_year_scoped_authorization_does_not_cross_years(self):
        from common.models import TeacherClassSubject

        row = self.db.query(TeacherClassSubject).filter_by(
            staff_id=8, class_id=1, subject_id=4
        ).one()
        row.academic_year_id = 1
        assignment = self.db.query(ClassTeacherAssignment).filter_by(
            staff_id=7, class_id=1
        ).one()
        assignment.staff_id = 8
        assignment.academic_year_id = 1
        self.db.commit()
        self.assertTrue(teacher_scope.can_monitor_class(self.db, 8, 1, 1))
        self.assertFalse(teacher_scope.can_monitor_class(self.db, 8, 1, 2))
        self.assertTrue(
            teacher_scope.can_mark_attendance(
                self.db, 8, 1, None, 1, school_id=1
            )
        )
        self.assertFalse(
            teacher_scope.can_mark_attendance(
                self.db, 8, 1, None, 2, school_id=1
            )
        )

    def test_responsibilities_honour_requested_academic_year(self):
        self.db.add(AcademicYear(
            year_id=2, school_id=1, name="2027-28",
            start_date=date.today(), end_date=date.today() + timedelta(days=1),
        ))
        self.db.add(ClassTeacherAssignment(
            school_id=1, staff_id=8, class_id=2, academic_year_id=2
        ))
        self.db.commit()
        year_two = teacher_scope.responsibilities(self.db, 8, 1, 2)
        self.assertEqual(
            [row["class_id"] for row in year_two["class_teacher_classes"]], [2]
        )
        year_one = teacher_scope.responsibilities(self.db, 8, 1, 1)
        self.assertEqual(year_one["class_teacher_classes"], [])

    def test_lost_notification_insert_race_keeps_outer_transaction(self):
        key = "test:race:101"
        notify_teacher(
            self.db, school_id=1, recipient_user_id=101,
            category="marks", title="Existing", message="Already sent",
            source_module="marks", source_type="test", source_event_key=key,
        )
        self.db.commit()
        # A pending, unrelated change must survive the savepoint rollback that
        # handles a duplicate insert losing the race.
        self.db.add(TeacherPermission(
            school_id=1, staff_id=8, permission_key="approve_leave"
        ))

        class EmptyQuery:
            def filter(self, *_args, **_kwargs):
                return self

            def first(self):
                return None

        real_query = self.db.query

        def racing_query(*args, **kwargs):
            if args and args[0] is TeacherNotification:
                return EmptyQuery()
            return real_query(*args, **kwargs)

        with patch.object(self.db, "query", side_effect=racing_query):
            result = notify_teacher(
                self.db, school_id=1, recipient_user_id=101,
                category="marks", title="Racing", message="Duplicate event",
                source_module="marks", source_type="test", source_event_key=key,
            )
        self.assertIsNone(result)
        self.assertEqual(
            self.db.query(TeacherNotification).filter_by(source_event_key=key).count(),
            1,
        )
        self.assertEqual(
            self.db.query(TeacherPermission).filter_by(staff_id=8).count(), 1
        )

    def test_submission_requires_full_class_roster(self):
        session = attendance_repo.get_or_create_session(
            self.db, school_id=1, class_id=1, subject_id=None,
            attendance_date=date.today(), staff_id=7,
        )
        attendance_repo.save_session_draft(
            self.db, session,
            [{"student_id": 1, "status": "Present"}],
            staff_id=7, user_id=101,
        )
        with self.assertRaises(ConflictError):
            attendance_repo.submit_session(self.db, session, 101)

    def test_second_attendance_decision_conflicts(self):
        session = self._draft_attendance()
        attendance_repo.submit_session(self.db, session, 101)
        row = next(
            item for item in attendance_repo.session_rows(self.db, session.session_id)
            if item.student_id == 2
        )
        request = attendance_repo.create_attendance_correction_request(
            self.db, school_id=1, attendance=row, requested_status="Present",
            reason="Timing", user_id=101, staff_id=7,
        )
        approved = attendance_repo.decide_attendance_correction_request(
            self.db, 1, request.request_id, True, 103, "Verified"
        )
        self.assertEqual(approved.status, "approved")
        with self.assertRaises(ConflictError):
            attendance_repo.decide_attendance_correction_request(
                self.db, 1, request.request_id, False, 103, "Changed mind"
            )

    def test_history_reason_can_hold_full_correction_reason(self):
        self.assertEqual(AttendanceHistory.__table__.c.reason.type.length, 1000)
        session = self._draft_attendance()
        attendance_repo.submit_session(self.db, session, 101)
        row = next(
            item for item in attendance_repo.session_rows(self.db, session.session_id)
            if item.student_id == 2
        )
        reason = "R" * 500
        request = attendance_repo.create_attendance_correction_request(
            self.db, school_id=1, attendance=row, requested_status="Present",
            reason=reason, user_id=101, staff_id=7,
        )
        attendance_repo.decide_attendance_correction_request(
            self.db, 1, request.request_id, True, 103, "Verified"
        )
        history = (
            self.db.query(AttendanceHistory)
            .filter_by(attendance_id=row.attendance_id)
            .order_by(AttendanceHistory.history_id.desc())
            .first()
        )
        self.assertGreater(len(history.reason), 255)

    def test_notification_listing_paginates_before_loading_rows(self):
        stamp = datetime(2026, 1, 1, 9, 0)
        for index in range(3):
            self.db.add(TeacherNotification(
                school_id=1, recipient_user_id=101,
                category="marks", title=f"Notice {index}", message="Body",
                source_module="marks", source_type="test",
                source_event_key=f"test:page:{index}", created_at=stamp,
            ))
        self.db.commit()
        page = communication_repo.list_teacher_notifications(
            self.db, 1, 101, page=1, page_size=2
        )
        self.assertEqual(page["total"], 3)
        ids = [item["notification_id"] for item in page["items"]]
        self.assertEqual(len(ids), 2)
        self.assertEqual(ids, sorted(ids, reverse=True))

    def test_mark_correction_request_requires_published_mark(self):
        mark = self._published_math_mark()
        session, exam = marks_repo.get_session_with_exam(
            self.db, mark.examination_session_id
        )
        draft = marks_repo.create_session_mark(
            self.db, session, exam, 2, 3, {"score": 70}, 101
        )
        with self.assertRaises(ConflictError):
            marks_repo.create_mark_correction_request(
                self.db, school_id=1, mark=draft,
                payload={"score": 75, "assessment_status": "present"},
                reason="Too early", user_id=101, staff_id=7,
            )

    def test_inactive_teacher_assignment_cannot_request_correction(self):
        from common.models import TeacherClassSubject

        mark = self._published_math_mark()
        assignment = self.db.query(TeacherClassSubject).filter_by(
            staff_id=7, class_id=1, subject_id=3
        ).one()
        assignment.is_active = False
        self.db.commit()
        with self.assertRaises(ForbiddenError):
            marks_repo.create_mark_correction_request(
                self.db, school_id=1, mark=mark,
                payload={"score": 90, "assessment_status": "present"},
                reason="No longer assigned", user_id=101, staff_id=7,
            )

    def test_pending_mark_corrections_are_unique_in_database(self):
        mark = self._published_math_mark()
        values = dict(
            school_id=1, mark_id=mark.mark_id, reason="Queue",
            requested_by=101, requested_by_staff=7, status="pending",
        )
        self.db.add(MarkCorrectionRequest(**values))
        self.db.flush()
        self.db.add(MarkCorrectionRequest(**values))
        with self.assertRaises(IntegrityError):
            self.db.flush()
        self.db.rollback()

    def test_second_mark_decision_conflicts(self):
        mark = self._published_math_mark()
        request = marks_repo.create_mark_correction_request(
            self.db, school_id=1, mark=mark,
            payload={"score": 88, "assessment_status": "present"},
            reason="Totalling", user_id=101, staff_id=7,
        )
        approved = marks_repo.decide_mark_correction_request(
            self.db, school_id=1, request_id=request.request_id,
            approve=True, user_id=103, decision_note="Verified",
        )
        self.assertEqual(approved.status, "approved")
        with self.assertRaises(ConflictError):
            marks_repo.decide_mark_correction_request(
                self.db, school_id=1, request_id=request.request_id,
                approve=False, user_id=103, decision_note="Changed mind",
            )

    def test_mark_decision_stages_until_route_commit(self):
        mark = self._published_math_mark()
        request = marks_repo.create_mark_correction_request(
            self.db, school_id=1, mark=mark,
            payload={"score": 89, "assessment_status": "present"},
            reason="Totalling", user_id=101, staff_id=7,
        )
        self.db.commit()
        # The repository must not commit before the route creates the teacher
        # notification; otherwise a notification failure leaves the decision
        # durable with no inbox item and a retry reports "already decided".
        with patch.object(self.db, "commit") as commit:
            marks_repo.decide_mark_correction_request(
                self.db, school_id=1, request_id=request.request_id,
                approve=True, user_id=103, decision_note="Verified",
            )
        commit.assert_not_called()
        self.assertEqual(
            self.db.query(MarkCorrectionRequest).filter_by(
                request_id=request.request_id
            ).one().status,
            "approved",
        )

    def test_class_teacher_who_also_teaches_sees_whole_class(self):
        self.db.add_all([
            Mark(student_id=2, subject_id=3, term="Term 1", score=91, max_marks=100),
            Mark(student_id=2, subject_id=4, term="Term 1", score=85, max_marks=100),
        ])
        self.db.commit()
        rows = self.marks_router.get_class_marks(
            class_id=1, term="Term 1", school_id=None,
            db=self.db, current_user=self.teacher7,
        )
        self.assertEqual({row.subject_id for row in rows}, {3, 4})

    def test_mark_correction_schema_rejects_bad_status_and_long_reason(self):
        schema = self.marks_router.MarkCorrectionRequestCreate
        with self.assertRaises(ValidationError):
            schema(mark_id=1, assessment_status="absnet")
        with self.assertRaises(ValidationError):
            schema(mark_id=1, reason="x" * 256)

    def test_batch_gallery_title_stays_within_column_limit(self):
        title = "A" * 150
        titled = self.media_router._batch_gallery_title(title, 1, 2)
        self.assertLessEqual(len(titled), 150)
        self.assertTrue(titled.endswith(" (1/2)"))
        self.assertEqual(self.media_router._batch_gallery_title(title, 1, 1), title)


if __name__ == "__main__":
    unittest.main()
