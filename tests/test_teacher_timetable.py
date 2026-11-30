"""Teacher timetable redesign: own feeds, class scoping and read-only writes.

The new "my timetable" endpoints must derive the staff id from the token alone,
resolve holidays against real calendar dates, and refuse teacher access to
classes they neither coordinate nor teach. Existing class reads and the entry
read share those responsibility rules; period writes stay admin-only.
"""
import importlib
import inspect
import sys
import unittest
from datetime import date, datetime, time, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from common.database import get_db
from common.dependencies import CurrentUser, get_current_user
from common.exception_handlers import register_exception_handlers
from common.models import (
    AcademicEvent, Base, ClassTeacherAssignment, Holiday, Period, School,
    SchoolClass, Staff, Subject, TeacherClassSubject, TeacherPermission,
    TimetableEntry, User,
)

TABLES = [
    "schools", "users", "staff", "classes", "subjects", "periods",
    "timetable_entries", "holidays", "teacher_class_subjects",
    "class_teacher_assignments", "teacher_permissions", "academic_events",
]

# A Monday and the following day we close for a holiday.
WEEK_START = date(2026, 12, 7)
MONDAY = WEEK_START
TUESDAY = WEEK_START + timedelta(days=1)
PAST = date.today() - timedelta(days=30)


def _load_router(service):
    """Import a service router without leaking its generic module aliases."""
    path = f"services/{service}_service"
    sys.path.insert(0, path)
    try:
        for name in ("repository", "schemas"):
            sys.modules.pop(name, None)
        return importlib.import_module(f"services.{service}_service.router")
    finally:
        sys.path.pop(0)
        for name in ("repository", "schemas"):
            sys.modules.pop(name, None)


class TeacherTimetableTests(unittest.TestCase):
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
            dbapi_connection.create_function("timezone", 2, lambda _zone, ts: ts)

        Base.metadata.create_all(
            cls.engine,
            tables=[Base.metadata.tables[name] for name in TABLES],
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

        cls.timetable_router = _load_router("timetable")
        cls.academics_router = _load_router("academics")
        cls.app = FastAPI()
        cls.app.include_router(cls.timetable_router.router, prefix="/api/v1")
        cls.app.include_router(cls.academics_router.router, prefix="/api/v1")
        register_exception_handlers(cls.app)
        cls.current = {"user": None}
        cls.app.dependency_overrides[get_db] = lambda: cls.session
        cls.app.dependency_overrides[get_current_user] = lambda: cls.current["user"]

    @classmethod
    def tearDownClass(cls):
        cls.app.dependency_overrides.clear()
        cls.engine.dispose()

    def setUp(self):
        self.db = self.Session()
        type(self).session = self.db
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
        self.teacher9 = CurrentUser(
            user_id=103, role="teacher", school_id=2, linked_person_id=9
        )
        self.teacher10 = CurrentUser(
            user_id=104, role="teacher", school_id=1, linked_person_id=10
        )
        self.unlinked = CurrentUser(
            user_id=105, role="teacher", school_id=1, linked_person_id=None
        )
        self.parent = CurrentUser(
            user_id=201, role="parent", school_id=1, linked_person_id=301
        )
        self.admin = CurrentUser(
            user_id=202, role="admin", school_id=1, linked_person_id=None
        )

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def _seed(self):
        db = self.db
        db.add_all([
            School(
                school_id=1, name="Green Valley", address="A", pincode="1",
                city="C", state="S", primary_contact="P", primary_email="a@x.io",
            ),
            School(
                school_id=2, name="Other School", address="B", pincode="2",
                city="D", state="S", primary_contact="Q", primary_email="b@x.io",
            ),
            User(user_id=101, school_id=1, role="teacher", username="teacher7",
                 password_hash="hashed", linked_person_id=7),
            Staff(staff_id=7, school_id=1, name="Deepa Iyer", role="Teacher",
                  person_type="teacher"),
            Staff(staff_id=8, school_id=1, name="Arun Rao", role="Teacher",
                  person_type="teacher"),
            Staff(staff_id=9, school_id=2, name="Foreign Teacher", role="Teacher",
                  person_type="teacher"),
            Staff(staff_id=10, school_id=1, name="Inactive Teacher", role="Teacher",
                  person_type="teacher", is_active=False),
            SchoolClass(class_id=1, school_id=1, name="8-A",
                        class_teacher_staff_id=7),
            SchoolClass(class_id=2, school_id=1, name="8-B"),
            SchoolClass(class_id=9, school_id=2, name="9-A"),
            Subject(subject_id=3, school_id=1, name="Maths"),
            Subject(subject_id=4, school_id=1, name="Science"),
            Subject(subject_id=9, school_id=2, name="Other Subject"),
            # Class teacher grant.
            ClassTeacherAssignment(
                school_id=1, staff_id=7, class_id=1, responsibility_type="primary"
            ),
            # Subject teacher grant.
            TeacherClassSubject(staff_id=8, class_id=2, subject_id=4),
            # Expired and inactive grants must not authorize reads.
            TeacherClassSubject(
                staff_id=7, class_id=2, subject_id=3, valid_to=PAST
            ),
            TeacherClassSubject(
                staff_id=10, class_id=1, subject_id=3, is_active=False
            ),
            TeacherPermission(
                school_id=1, staff_id=8, permission_key="manage_timetable"
            ),
            Period(period_id=1, period_no=1, period_time="09:00 AM - 09:45 AM"),
            Period(period_id=2, period_no=2, period_time="10:00 AM - 10:45 AM"),
            Period(period_id=3, period_no=3, period_time="11:00 AM - 11:45 AM"),
            Period(period_id=4, period_no=4, period_time="12:00 PM - 12:45 PM"),
            Period(period_id=5, period_no=5, period_time="01:00 PM - 01:45 PM"),
            Period(period_id=7, period_no=7, period_time="02:00 PM - 02:45 PM"),
            Period(period_id=6, period_no=6, period_time="09:00 AM - 09:45 AM"),
            # Monday: three slots at the same resolved time, so ordering has to
            # fall through period_no and then entry_id.
            TimetableEntry(entry_id=1, school_id=1, class_id=1, day_of_week="Mon",
                           period_id=1, subject_id=3, staff_id=7),
            TimetableEntry(entry_id=2, school_id=1, class_id=2, day_of_week="Mon",
                           period_id=2, subject_id=4, staff_id=8),
            TimetableEntry(entry_id=3, school_id=1, class_id=1, day_of_week="Tue",
                           period_id=3, subject_id=3, staff_id=7,
                           is_holiday_override=True),
            TimetableEntry(entry_id=4, school_id=1, class_id=1, day_of_week="Mon",
                           period_id=4, subject_id=3, staff_id=7,
                           period_start_time=time(9, 0),
                           period_end_time=time(9, 45)),
            TimetableEntry(entry_id=5, school_id=1, class_id=1, day_of_week="Mon",
                           period_id=5, subject_id=3, staff_id=7,
                           period_start_time=time(9, 0),
                           period_end_time=time(9, 45)),
            TimetableEntry(entry_id=6, school_id=2, class_id=9, day_of_week="Mon",
                           period_id=6, subject_id=9, staff_id=9),
            # Tuesday is closed: the regular slot must drop out, the override stays.
            TimetableEntry(entry_id=7, school_id=1, class_id=1, day_of_week="Tue",
                           period_id=7, subject_id=3, staff_id=7),
            Holiday(school_id=1, occasion="Founders Day", holiday_date=TUESDAY),
            Holiday(school_id=2, occasion="Other Holiday", holiday_date=MONDAY),
            AcademicEvent(
                school_id=1, title="Science Fair", event_type="other",
                start_date=MONDAY, end_date=MONDAY, applicable_class_ids=[],
            ),
            AcademicEvent(
                school_id=1, title="Math Olympiad", event_type="exam_period",
                start_date=MONDAY, end_date=MONDAY, applicable_class_ids=[1],
            ),
            AcademicEvent(
                school_id=1, title="Art Day", event_type="other",
                start_date=MONDAY, end_date=MONDAY, applicable_class_ids=[2],
            ),
        ])
        db.commit()

    def _as(self, user):
        type(self).current["user"] = user
        return TestClient(self.app)

    def _get(self, path, user, **params):
        return self._as(user).get(path, params=params)

    # ---- Own week / day feeds ----------------------------------------------

    def test_teacher_gets_own_week_with_resolved_dates_and_flags(self):
        response = self._get(
            "/api/v1/timetable/teacher/me/week", self.teacher7,
            week_start=WEEK_START.isoformat(),
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["school_id"], 1)
        self.assertEqual(body["staff_id"], 7)
        self.assertEqual(body["week_start"], WEEK_START.isoformat())
        self.assertEqual(
            body["week_end"], (WEEK_START + timedelta(days=6)).isoformat()
        )
        self.assertEqual(len(body["days"]), 7)
        self.assertEqual(
            [day["date"] for day in body["days"]],
            [(WEEK_START + timedelta(days=i)).isoformat() for i in range(7)],
        )
        self.assertEqual(
            [day["day_of_week"] for day in body["days"]],
            ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        )
        monday, tuesday = body["days"][0], body["days"][1]
        self.assertFalse(monday["is_holiday"])
        self.assertTrue(monday["is_school_day"])
        self.assertTrue(tuesday["is_holiday"])
        self.assertFalse(tuesday["is_school_day"])
        self.assertEqual(tuesday["holiday_name"], "Founders Day")
        # Recurring template is re-stamped for each displayed date.
        self.assertTrue(all(e["date"] == monday["date"] for e in monday["entries"]))
        self.assertTrue(all(e["date"] == tuesday["date"] for e in tuesday["entries"]))
        self.assertTrue(
            all(e["is_active_on_date"] for e in monday["entries"])
        )
        self.assertEqual(
            [e["is_active_on_date"] for e in tuesday["entries"]], [True, False]
        )

    def test_week_start_accepts_any_day_of_the_week(self):
        body = self._get(
            "/api/v1/timetable/teacher/me/week", self.teacher7,
            week_start=(WEEK_START + timedelta(days=3)).isoformat(),
        ).json()
        self.assertEqual(body["week_start"], WEEK_START.isoformat())
        self.assertEqual(len(body["days"]), 7)

    def test_teacher_gets_own_day_with_active_entries_only(self):
        response = self._get(
            "/api/v1/timetable/teacher/me/day", self.teacher7,
            day=MONDAY.isoformat(),
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["school_id"], 1)
        self.assertEqual(body["staff_id"], 7)
        self.assertEqual(body["day_of_week"], "Mon")
        self.assertFalse(body["is_holiday"])
        self.assertTrue(body["is_school_day"])
        # Same start time: period_no 1, then 4, then 5; ids rise with them.
        self.assertEqual([e["entry_id"] for e in body["entries"]], [1, 4, 5])
        self.assertEqual([e["period_no"] for e in body["entries"]], [1, 4, 5])
        self.assertTrue(all(e["is_active_on_date"] for e in body["entries"]))
        first = body["entries"][0]
        self.assertEqual(first["class_id"], 1)
        self.assertEqual(first["class_name"], "8-A")
        self.assertEqual(first["subject_id"], 3)
        self.assertEqual(first["subject_name"], "Maths")
        self.assertEqual(first["teacher_id"], 7)
        self.assertEqual(first["teacher_name"], "Deepa Iyer")
        self.assertEqual(first["period_start_time"], "09:00:00")
        self.assertEqual(first["period_end_time"], "09:45:00")
        # School-wide and own-class events only; another class's event is not
        # reported through a teacher whose entries are all in class 1.
        self.assertEqual(
            [event["title"] for event in body["academic_events"]],
            ["Math Olympiad", "Science Fair"],
        )

    def test_holiday_day_keeps_only_explicit_extra_classes(self):
        body = self._get(
            "/api/v1/timetable/teacher/me/day", self.teacher7,
            day=TUESDAY.isoformat(),
        ).json()
        self.assertTrue(body["is_holiday"])
        self.assertFalse(body["is_school_day"])
        self.assertEqual(body["holiday_name"], "Founders Day")
        self.assertEqual([e["entry_id"] for e in body["entries"]], [3])
        self.assertTrue(body["entries"][0]["is_holiday_override"])
        self.assertTrue(body["entries"][0]["is_active_on_date"])

    def test_holiday_events_do_not_depend_on_active_entries(self):
        wednesday = WEEK_START + timedelta(days=2)
        self.db.add_all([
            # A regular Wednesday slot exists, but no holiday override, so the
            # holiday suppresses every active lesson for class 1.
            TimetableEntry(
                entry_id=8, school_id=1, class_id=1, day_of_week="Wed",
                period_id=1, subject_id=3, staff_id=7,
            ),
            Holiday(school_id=1, occasion="Sports Day", holiday_date=wednesday),
            AcademicEvent(
                school_id=1, title="Class 1 Assembly", event_type="other",
                start_date=wednesday, end_date=wednesday,
                applicable_class_ids=[1],
            ),
            AcademicEvent(
                school_id=1, title="Class 2 Only", event_type="other",
                start_date=wednesday, end_date=wednesday,
                applicable_class_ids=[2],
            ),
        ])
        self.db.commit()

        body = self._get(
            "/api/v1/timetable/teacher/me/day", self.teacher7,
            day=wednesday.isoformat(),
        ).json()
        self.assertTrue(body["is_holiday"])
        self.assertEqual(body["holiday_name"], "Sports Day")
        self.assertEqual(body["entries"], [])
        self.assertEqual(
            [event["title"] for event in body["academic_events"]],
            ["Class 1 Assembly"],
        )

    def test_own_feeds_never_accept_a_client_teacher_id(self):
        week_path = "/api/v1/timetable/teacher/me/week"
        day_path = "/api/v1/timetable/teacher/me/day"
        for path in ("/timetable/teacher/me/week", "/timetable/teacher/me/day"):
            handler = next(
                route.endpoint for route in self.timetable_router.router.routes
                if getattr(route, "path", None) == path
            )
            self.assertNotIn("teacher_id", inspect.signature(handler).parameters)
            self.assertNotIn("staff_id", inspect.signature(handler).parameters)

        week = self._get(
            week_path, self.teacher7,
            week_start=WEEK_START.isoformat(), teacher_id=8,
        )
        self.assertEqual(week.status_code, 200, week.text)
        self.assertEqual(week.json()["staff_id"], 7)
        self.assertEqual(
            [e["class_id"] for e in week.json()["days"][0]["entries"]], [1, 1, 1]
        )
        day = self._get(
            day_path, self.teacher7, day=MONDAY.isoformat(), teacher_id=8
        )
        self.assertEqual(day.status_code, 200, day.text)
        self.assertEqual(day.json()["staff_id"], 7)

    def test_own_feed_is_scoped_to_the_token_school(self):
        body = self._get(
            "/api/v1/timetable/teacher/me/week", self.teacher9,
            week_start=WEEK_START.isoformat(),
        ).json()
        self.assertEqual(body["school_id"], 2)
        self.assertEqual(body["staff_id"], 9)
        monday_entries = body["days"][0]["entries"]
        self.assertEqual([e["entry_id"] for e in monday_entries], [6])
        self.assertEqual([e["class_id"] for e in monday_entries], [9])
        # School 2's holiday is on this Monday; school 1's Tuesday closure does
        # not leak into the other school's feed.
        self.assertTrue(body["days"][0]["is_holiday"])
        self.assertFalse(body["days"][1]["is_holiday"])

    def test_unlinked_teacher_cannot_read_own_feed(self):
        for path, params in (
            ("/api/v1/timetable/teacher/me/week", {"week_start": WEEK_START.isoformat()}),
            ("/api/v1/timetable/teacher/me/day", {"day": MONDAY.isoformat()}),
        ):
            response = self._get(path, self.unlinked, **params)
            self.assertEqual(response.status_code, 403, response.text)

    def test_non_teacher_cannot_use_own_feed(self):
        response = self._get(
            "/api/v1/timetable/teacher/me/day", self.admin,
            day=MONDAY.isoformat(),
        )
        self.assertEqual(response.status_code, 403, response.text)

    # ---- Class and entry read scoping --------------------------------------

    def test_class_teacher_and_subject_teacher_can_read_allowed_classes(self):
        for path in (
            "/api/v1/timetable/class/1",
            "/api/v1/timetable/class/1/week",
            "/api/v1/timetable/class/1/day",
        ):
            params = {"day": MONDAY.isoformat()} if path.endswith("/day") else {}
            self.assertEqual(self._get(path, self.teacher7, **params).status_code, 200)
        for path in (
            "/api/v1/timetable/class/2",
            "/api/v1/timetable/class/2/week",
            "/api/v1/timetable/class/2/day",
        ):
            params = {"day": MONDAY.isoformat()} if path.endswith("/day") else {}
            self.assertEqual(self._get(path, self.teacher8, **params).status_code, 200)

    def test_teacher_cannot_read_unassigned_class(self):
        for path in (
            "/api/v1/timetable/class/2",
            "/api/v1/timetable/class/2/week",
            "/api/v1/timetable/class/2/day",
        ):
            params = {"day": MONDAY.isoformat()} if path.endswith("/day") else {}
            response = self._get(path, self.teacher7, **params)
            self.assertEqual(response.status_code, 404, response.text)
        # A manage_timetable permission does not widen class visibility.
        self.assertEqual(
            self._get("/api/v1/timetable/class/1/week", self.teacher8).status_code,
            404,
        )

    def test_expired_and_inactive_assignments_are_denied(self):
        # teacher7's class-2 subject assignment expired; teacher10's was
        # deactivated. Neither may fall back to a stale class pointer.
        self.assertEqual(
            self._get("/api/v1/timetable/class/2/week", self.teacher7).status_code,
            404,
        )
        self.assertEqual(
            self._get("/api/v1/timetable/class/1/week", self.teacher10).status_code,
            404,
        )

    def test_cross_school_class_read_is_denied(self):
        for path in (
            "/api/v1/timetable/class/9",
            "/api/v1/timetable/class/9/week",
            "/api/v1/timetable/class/9/day",
        ):
            params = {"day": MONDAY.isoformat()} if path.endswith("/day") else {}
            response = self._get(path, self.teacher7, **params)
            self.assertEqual(response.status_code, 404, response.text)

    def test_parents_and_admins_keep_existing_class_access(self):
        for user in (self.parent, self.admin):
            response = self._get("/api/v1/timetable/class/2/week", user)
            self.assertEqual(response.status_code, 200, response.text)

    def test_entry_read_uses_the_same_class_scope(self):
        self.assertEqual(
            self._get("/api/v1/timetable/entry/1", self.teacher7).status_code, 200
        )
        # Class 2 is only covered by an expired assignment for teacher 7.
        denied = self._get("/api/v1/timetable/entry/2", self.teacher7)
        self.assertEqual(denied.status_code, 404, denied.text)
        self.assertEqual(denied.json()["detail"], "Timetable entry not found")
        # School scope still wins for another school's entry.
        self.assertEqual(
            self._get("/api/v1/timetable/entry/7", self.teacher9).status_code, 404
        )
        self.assertEqual(
            self._get("/api/v1/timetable/entry/2", self.admin).status_code, 200
        )

    def test_unlinked_teacher_cannot_read_class_or_entry(self):
        self.assertEqual(
            self._get("/api/v1/timetable/class/1/week", self.unlinked).status_code,
            403,
        )
        self.assertEqual(
            self._get("/api/v1/timetable/entry/1", self.unlinked).status_code, 403
        )

    # ---- Period write hardening --------------------------------------------

    def test_teacher_cannot_patch_a_period_but_admin_can(self):
        path = "/api/v1/periods/1"
        payload = {"period_time": "08:00 AM - 08:45 AM"}
        teacher = self._as(self.teacher7).patch(path, json=payload)
        self.assertEqual(teacher.status_code, 403, teacher.text)

        admin = self._as(self.admin).patch(path, json=payload)
        self.assertEqual(admin.status_code, 200, admin.text)
        self.assertEqual(admin.json()["period_time"], "08:00 AM - 08:45 AM")


if __name__ == "__main__":
    unittest.main()
