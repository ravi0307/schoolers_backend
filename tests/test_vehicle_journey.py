"""
Tests for Vehicle Running Status and Journey Progress (no GPS).

Covers the route journey lifecycle implemented in transport_service:

  * route journey columns (current stop, delay reason, last update)
  * route status history (append-only audit trail)
  * stop-wise progress (arrival / pickup / drop timestamps)
  * driver journey actions: start, arrived, pickup completed, drop completed,
    next stop, delayed, complete, cancel, restart
  * business rules: driver authorization, status transitions, confirmation
    requirements, duplicate stop completion, all-stops-completed gate,
    terminal-state restart, school-level isolation

Executes the repository helpers and router handlers directly against an
in-memory SQLite database (same convention as test_trip_history_lifecycle).
"""
import ast
import sys
import unittest
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.dependencies import CurrentUser
from common.enums import RouteStatus
from common.exceptions import AppError, ForbiddenError, NotFoundError
from common.models import (
    Base,
    Parent,
    ParentStudent,
    Pilot,
    Route,
    RouteStop,
    RouteStudent,
    RouteStatusHistory,
    RouteStopProgress,
    School,
    SchoolClass,
    Staff,
    Student,
    User,
)

_ENGINES = []

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
ROUTER_SOURCE = ROOT / "services" / "transport_service" / "router.py"

JOURNEY_TABLES = [
    t
    for t in Base.metadata.sorted_tables
    if t.name
    in {
        "route_status_history",
        "route_stop_progress",
        "trip_stop_progress",
        "trips",
        "trip_students",
        "routes",
        "route_stops",
        "route_students",
        "schools",
        "staff",
        "students",
        "users",
        "pilots",
        "parent_student",
        "parents",
        "classes",
    }
]


def seed(db):
    db.add_all(
        [
            User(user_id=1, school_id=1, role="admin", username="admin1", password_hash="x"),
            User(user_id=2, school_id=1, role="pilot", username="pilot1", password_hash="x"),
            User(user_id=3, school_id=1, role="pilot", username="pilot2", password_hash="x"),
            User(user_id=4, school_id=2, role="pilot", username="pilot3", password_hash="x"),
            User(user_id=5, school_id=1, role="parent", username="parent1", password_hash="x"),
            School(school_id=1, name="School One", address="1 Main Rd", pincode="560001",
                   city="Bengaluru", state="KA", country="India",
                   primary_contact="+9199", primary_email="one@example.com"),
            School(school_id=2, name="School Two", address="2 Main Rd", pincode="560002",
                   city="Bengaluru", state="KA", country="India",
                   primary_contact="+9198", primary_email="two@example.com"),
            SchoolClass(class_id=5, school_id=1, name="Grade 5"),
            Staff(staff_id=10, school_id=1, name="Ramesh", role="Driver", person_type="pilot"),
            Staff(staff_id=11, school_id=1, name="Suresh", role="Driver", person_type="pilot"),
            Staff(staff_id=12, school_id=2, name="Dinesh", role="Driver", person_type="pilot"),
            Student(student_id=101, school_id=1, class_id=5, admission_no="ADM101", name="Aarav Rao"),
            Student(student_id=102, school_id=1, class_id=5, admission_no="ADM102", name="Anika Rao"),
            Student(student_id=103, school_id=2, class_id=5, admission_no="ADM103", name="Neha Cross"),
            Parent(parent_id=20, school_id=1, name="Mrs. Rao", phone="1"),
            Parent(parent_id=21, school_id=2, name="Ms. Cross", phone="2"),
            Pilot(pilot_id=1, staff_id=10, route_id=1),
            Pilot(pilot_id=2, staff_id=11, route_id=2),
            Pilot(pilot_id=3, staff_id=12, route_id=3),
            Route(route_id=1, school_id=1, name="Blue Horizon North Loop",
                  vehicle="KA-01-AB-1234", status="Scheduled"),
            Route(route_id=2, school_id=1, name="Route B",
                  vehicle="KA-02-BB-9999", status="Scheduled"),
            Route(route_id=3, school_id=2, name="Route C",
                  vehicle="KA-03-CC-1111", status="Scheduled"),
            Route(route_id=4, school_id=1, name="Completed Route",
                  vehicle="KA-04-DD-0000", status="Completed"),
            # Route 1's stops, in boarding order.
            RouteStop(stop_id=1, route_id=1, name="Green Park", stop_time="07:15",
                      stop_type="pickup", stop_order=1),
            RouteStop(stop_id=2, route_id=1, name="Sector 15", stop_time="07:30",
                      stop_type="pickup", stop_order=2),
            RouteStop(stop_id=3, route_id=1, name="Mall Road", stop_time="07:50",
                      stop_type="pickup", stop_order=3),
            # Cross-school stop belongs to route 3.
            RouteStop(stop_id=4, route_id=3, name="Cross Stop", stop_time="06:30",
                      stop_type="pickup", stop_order=1),
            RouteStudent(route_id=1, student_id=101, status="pending"),
            RouteStudent(route_id=1, student_id=102, status="pending"),
            RouteStudent(route_id=3, student_id=103, status="pending"),
            ParentStudent(parent_id=20, student_id=101, relationship_="Mother"),
            ParentStudent(parent_id=20, student_id=102, relationship_="Mother"),
            ParentStudent(parent_id=21, student_id=103, relationship_="Mother"),
        ]
    )
    db.commit()


def tearDownModule():
    for engine in _ENGINES:
        engine.dispose()


class JourneyRepositoryTests(unittest.TestCase):
    """Repository-level journey behavior against an in-memory DB."""

    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        _ENGINES.append(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    def setUp(self):
        Base.metadata.drop_all(self.engine, tables=JOURNEY_TABLES)
        Base.metadata.create_all(self.engine, tables=JOURNEY_TABLES)
        self.session = self.Session()
        seed(self.session)
        self.admin = CurrentUser(user_id=1, role="admin", school_id=1, linked_person_id=None)
        self.pilot1 = CurrentUser(user_id=2, role="pilot", school_id=1, linked_person_id=10)
        self.pilot2 = CurrentUser(user_id=3, role="pilot", school_id=1, linked_person_id=11)
        self.parent1 = CurrentUser(user_id=5, role="parent", school_id=1, linked_person_id=20)

    def tearDown(self):
        self.session.close()

    # --- start -----------------------------------------------------------
    def test_start_scheduled_to_running(self):
        from services.transport_service import repository as repo

        route = repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id, mode="running",
        )
        self.assertEqual(route["status"], "Running")

    def test_start_mode_starting_soon(self):
        from services.transport_service import repository as repo

        route = repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            mode="starting_soon",
        )
        self.assertEqual(route["status"], "Starting Soon")

    def test_start_records_history(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        rows = self.session.query(RouteStatusHistory).filter(
            RouteStatusHistory.route_id == 1,
        ).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].from_status, "Scheduled")
        self.assertEqual(rows[0].to_status, "Running")
        self.assertEqual(rows[0].action, "Start journey")

    def test_start_cannot_be_repeated(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        with self.assertRaises(AppError):
            repo.start_route(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            )

    def test_start_non_driver_is_forbidden(self):
        from services.transport_service import repository as repo

        with self.assertRaises(ForbiddenError):
            repo.start_route(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot2.linked_person_id,
            )

    def test_start_admin_ignores_driver_assignment(self):
        from services.transport_service import repository as repo

        route = repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=None,
        )
        self.assertEqual(route["status"], "Running")

    def test_start_cross_school_not_found(self):
        from services.transport_service import repository as repo

        with self.assertRaises(NotFoundError):
            repo.start_route(
                self.session, school_id=2, route_id=1,
                actor=self.admin.user_id, staff_id=None,
            )

    def test_start_terminal_route_rejected(self):
        from services.transport_service import repository as repo

        with self.assertRaises(AppError):
            repo.start_route(
                self.session, school_id=1, route_id=4,
                actor=self.admin.user_id, staff_id=None,
            )

    # --- arrived / pickup / drop ----------------------------------------
    def test_arrived_sets_current_stop(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        route = repo.mark_arrived_at_stop(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        self.assertEqual(route["current_stop_id"], 1)
        self.assertEqual(route["status"], "At Stop")

        progress = self.session.query(RouteStopProgress).filter(
            RouteStopProgress.route_id == 1, RouteStopProgress.stop_id == 1,
        ).one()
        self.assertIsNotNone(progress.arrived_at)

    def test_arrived_duplicate_is_idempotent(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        repo.mark_arrived_at_stop(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        route = repo.mark_arrived_at_stop(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        self.assertEqual(route["current_stop_id"], 1)
        count = self.session.query(RouteStopProgress).filter(
            RouteStopProgress.route_id == 1, RouteStopProgress.stop_id == 1,
        ).count()
        self.assertEqual(count, 1)

    def test_arrived_foreign_stop_rejected(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        with self.assertRaises(NotFoundError):
            repo.mark_arrived_at_stop(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                stop_id=4,  # belongs to route 3
            )

    def test_pickup_completed_records_time(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        repo.mark_arrived_at_stop(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        route = repo.mark_pickup_completed(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        self.assertEqual(route["status"], "Running")
        progress = self.session.query(RouteStopProgress).filter(
            RouteStopProgress.route_id == 1, RouteStopProgress.stop_id == 1,
        ).one()
        self.assertIsNotNone(progress.pickup_completed_at)
        self.assertTrue(progress.is_completed)

    def test_drop_completed_records_time(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        route = repo.mark_drop_completed(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        self.assertEqual(route["status"], "Running")
        progress = self.session.query(RouteStopProgress).filter(
            RouteStopProgress.route_id == 1, RouteStopProgress.stop_id == 1,
        ).one()
        self.assertIsNotNone(progress.drop_completed_at)

    def test_duplicate_pickup_completed_is_idempotent(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        repo.mark_pickup_completed(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        route = repo.mark_pickup_completed(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        self.assertEqual(route["status"], "Running")

    # --- delayed ----------------------------------------------------------
    def test_delayed_records_reason(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        route = repo.mark_delayed(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            reason="Heavy traffic",
        )
        self.assertEqual(route["status"], "Delayed")
        self.assertEqual(route["delay_reason"], "Heavy traffic")
        histories = self.session.query(RouteStatusHistory).filter(
            RouteStatusHistory.route_id == 1,
        ).all()
        self.assertEqual(histories[-1].to_status, "Delayed")
        self.assertEqual(histories[-1].reason, "Heavy traffic")

    # --- complete ---------------------------------------------------------
    def test_complete_requires_confirmation(self):
        from services.transport_service import repository as repo

        with self.assertRaises(AppError):
            repo.complete_route(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                confirm=False,
            )

    def test_complete_requires_all_stops_done(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        # Only stop 1 completed; stops 2 and 3 pending.
        repo.mark_arrived_at_stop(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        repo.mark_pickup_completed(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        with self.assertRaises(AppError):
            repo.complete_route(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                confirm=True,
            )

    def test_complete_all_stops(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        for stop_id in (1, 2, 3):
            repo.mark_arrived_at_stop(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                stop_id=stop_id,
            )
            repo.mark_pickup_completed(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                stop_id=stop_id,
            )
        route = repo.complete_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            confirm=True,
        )
        self.assertEqual(route["status"], "Completed")

    def test_complete_rejects_pending_pickup_and_drop_activities(self):
        from services.transport_service import repository as repo

        student = self.session.query(RouteStudent).filter(
            RouteStudent.route_id == 1, RouteStudent.student_id == 101,
        ).one()
        student.pickup_stop_id = 1
        student.drop_stop_id = 2
        self.session.commit()
        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        for stop_id in (1, 2, 3):
            repo.mark_arrived_at_stop(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                stop_id=stop_id,
            )
            repo.mark_pickup_completed(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                stop_id=stop_id,
            )
        with self.assertRaisesRegex(AppError, "1 pickups and 1 drops"):
            repo.complete_route(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                confirm=True,
            )
        student.status = "picked"
        self.session.commit()
        with self.assertRaisesRegex(AppError, "0 pickups and 1 drops"):
            repo.complete_route(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                confirm=True,
            )

    def test_complete_already_terminal_rejected(self):
        from services.transport_service import repository as repo

        with self.assertRaises(AppError):
            repo.complete_route(
                self.session, school_id=1, route_id=4,
                actor=self.admin.user_id, staff_id=None, confirm=True,
            )

    # --- cancel -----------------------------------------------------------
    def test_cancel_requires_confirmation_and_reason(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        with self.assertRaises(AppError):
            repo.cancel_route(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                confirm=True, reason=None,
            )
        with self.assertRaises(AppError):
            repo.cancel_route(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                confirm=False, reason="Rain",
            )

    def test_cancel_records_reason(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        route = repo.cancel_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            confirm=True, reason="Vehicle breakdown",
        )
        self.assertEqual(route["status"], "Cancelled")
        self.assertEqual(route["delay_reason"], "Vehicle breakdown")

    # --- restart ----------------------------------------------------------
    def test_restart_admin_only(self):
        from services.transport_service import repository as repo

        repo.cancel_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            confirm=True, reason="Rain",
        )
        route = repo.restart_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, reason="Weather cleared",
        )
        self.assertEqual(route["status"], "Scheduled")
        self.assertIsNone(route["current_stop_id"])
        self.assertIsNone(route["delay_reason"])
        # Progress reset.
        progress_rows = self.session.query(RouteStopProgress).filter(
            RouteStopProgress.route_id == 1,
        ).all()
        self.assertEqual(len(progress_rows), 0)

    def test_restart_non_admin_rejected(self):
        from services.transport_service import repository as repo

        repo.cancel_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            confirm=True, reason="Rain",
        )
        with self.assertRaises(ForbiddenError):
            repo.restart_route(
                self.session, school_id=1, route_id=1,
                actor=self.pilot1.user_id, reason="Weather cleared",
            )

    def test_restart_active_route_rejected(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        with self.assertRaises(AppError):
            repo.restart_route(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, reason="No",
            )

    # --- journey detail ---------------------------------------------------
    def test_journey_detail_includes_progress_and_history(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        repo.mark_arrived_at_stop(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        repo.mark_pickup_completed(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        detail = repo.get_route_journey_detail(self.session, school_id=1, route_id=1)
        self.assertEqual(detail["route_id"], 1)
        self.assertEqual(detail["name"], "Blue Horizon North Loop")
        self.assertEqual(detail["status"], "Running")
        self.assertEqual(detail["driver_name"], "Ramesh")
        self.assertEqual(detail["stops_completed"], 1)
        self.assertEqual(detail["total_stops"], 3)
        self.assertAlmostEqual(detail["progress_percent"], 33.3, places=1)
        self.assertEqual(len(detail["stops"]), 3)
        self.assertTrue(detail["stops"][0]["is_completed"])
        self.assertFalse(detail["stops"][1]["is_completed"])
        self.assertEqual(len(detail["history"]), 3)
        self.assertEqual(detail["history"][0]["to_status"], "Running")  # latest first
        self.assertIsNotNone(detail["actual_started_at"])
        self.assertEqual(detail["history"][0]["changed_by_name"], "admin1")
        self.assertEqual(detail["history"][0]["action"], "Complete pickup")

    def test_journey_completion_timestamp_and_immutability(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        for stop_id in (1, 2, 3):
            repo.mark_arrived_at_stop(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                stop_id=stop_id,
            )
            repo.mark_pickup_completed(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                stop_id=stop_id,
            )
        repo.complete_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            confirm=True,
        )
        detail = repo.get_route_journey_detail(self.session, school_id=1, route_id=1)
        self.assertIsNotNone(detail["actual_started_at"])
        self.assertIsNotNone(detail["actual_completed_at"])
        with self.assertRaises(AppError):
            repo.mark_delayed(
                self.session, school_id=1, route_id=1,
                actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
                reason="Too late",
            )

    def test_journey_detail_cross_school_not_found(self):
        from services.transport_service import repository as repo

        self.assertIsNone(repo.get_route_journey_detail(self.session, school_id=2, route_id=1))

    # --- list routes with journey ----------------------------------------
    def test_list_routes_carries_progress(self):
        from services.transport_service import repository as repo

        repo.start_route(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
        )
        repo.mark_arrived_at_stop(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        repo.mark_pickup_completed(
            self.session, school_id=1, route_id=1,
            actor=self.admin.user_id, staff_id=self.pilot1.linked_person_id,
            stop_id=1,
        )
        rows = repo.list_routes_with_journey(self.session, school_id=1)
        by_id = {r["route_id"]: r for r in rows}
        self.assertEqual(by_id[1]["stops_completed"], 1)
        self.assertEqual(by_id[1]["total_stops"], 3)
        self.assertEqual(by_id[2]["stops_completed"], 0)
        # School isolation: only school 1 routes.
        self.assertEqual({r["route_id"] for r in rows}, {1, 2, 4})

    def test_list_routes_inactive_excluded(self):
        from services.transport_service import repository as repo

        self.session.query(Route).filter(Route.route_id == 2).update(
            {Route.is_active: False}, synchronize_session=False
        )
        self.session.commit()
        rows = repo.list_routes_with_journey(self.session, school_id=1)
        self.assertNotIn(2, {r["route_id"] for r in rows})

    def test_pilot_route_list_only_contains_assigned_routes(self):
        from services.transport_service import repository as repo

        rows = repo.list_routes_with_journey(self.session, school_id=1, staff_id=10)
        self.assertEqual({route["route_id"] for route in rows}, {1})


class JourneyRouterTests(unittest.TestCase):
    """Router write handlers executed directly (media-test convention)."""

    _saved = None

    @classmethod
    def setUpClass(cls):
        service_dir = str(ROOT / "services" / "transport_service")
        sys.path.insert(0, service_dir)
        cls._saved = {name: sys.modules.pop(name, None) for name in ("router", "schemas", "repository")}
        try:
            import router  # noqa: F401
            import schemas  # noqa: F401
            cls.router = router
            cls.schemas = schemas
        except Exception:
            for name, mod in cls._saved.items():
                if mod is not None:
                    sys.modules[name] = mod
            raise
        cls.engine = create_engine("sqlite://")
        _ENGINES.append(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    @classmethod
    def tearDownClass(cls):
        for name, mod in cls._saved.items():
            if mod is not None:
                sys.modules[name] = mod
        sys.path.pop(0)

    def setUp(self):
        Base.metadata.drop_all(self.engine, tables=JOURNEY_TABLES)
        Base.metadata.create_all(self.engine, tables=JOURNEY_TABLES)
        self.session = self.Session()
        seed(self.session)
        self.admin = CurrentUser(user_id=1, role="admin", school_id=1, linked_person_id=None)
        self.pilot1 = CurrentUser(user_id=2, role="pilot", school_id=1, linked_person_id=10)
        self.pilot2 = CurrentUser(user_id=3, role="pilot", school_id=1, linked_person_id=11)
        self.parent1 = CurrentUser(user_id=5, role="parent", school_id=1, linked_person_id=20)

    def tearDown(self):
        self.session.close()

    def test_start_route_handler(self):
        row = self.router.start_route(
            route_id=1, payload=self.schemas.StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.assertEqual(row["status"], "Running")

    def test_start_route_non_driver_forbidden(self):
        from services.transport_service.schemas import StartRoute
        with self.assertRaises(ForbiddenError):
            self.router.start_route(
                route_id=1, payload=StartRoute(mode="running"),
                db=self.session, school_id=1, current_user=self.pilot2,
            )

    def test_pilot_route_list_is_assignment_scoped(self):
        route = self.session.query(Route).filter(Route.route_id == 1).one()
        route.current_stop_id = 1
        self.session.commit()

        rows = self.router.list_routes(
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.assertEqual({row["route_id"] for row in rows}, {1})
        self.assertEqual(rows[0]["current_stop"], "Green Park")
        self.schemas.RouteRead.model_validate(rows[0])

    def test_pilot_student_updates_require_assigned_arrived_stop(self):
        from services.transport_service.schemas import (
            MarkArrivedAtStop,
            RouteStudentStatusUpdate,
            StartRoute,
        )

        student = self.session.query(RouteStudent).filter(
            RouteStudent.route_id == 1, RouteStudent.student_id == 101,
        ).one()
        student.pickup_stop_id = 1
        student.drop_stop_id = 2
        self.session.commit()
        self.router.start_route(
            route_id=1, payload=StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        with self.assertRaises(AppError):
            self.router.update_pickup_drop_status(
                route_id=1, student_id=101,
                payload=RouteStudentStatusUpdate(status="picked", stop_id=1),
                db=self.session, school_id=1, current_user=self.pilot1,
            )

        self.router.mark_arrived_at_stop(
            route_id=1, payload=MarkArrivedAtStop(stop_id=1),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        picked = self.router.update_pickup_drop_status(
            route_id=1, student_id=101,
            payload=RouteStudentStatusUpdate(status="picked", stop_id=1),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.assertEqual(picked["status"], "picked")
        history = self.session.query(RouteStatusHistory).filter(
            RouteStatusHistory.route_id == 1,
            RouteStatusHistory.action == "Update student pickup/drop status",
        ).one()
        self.assertEqual(history.changed_by, self.pilot1.user_id)

        with self.assertRaises(AppError):
            self.router.update_pickup_drop_status(
                route_id=1, student_id=101,
                payload=RouteStudentStatusUpdate(status="picked", stop_id=1),
                db=self.session, school_id=1, current_user=self.pilot1,
            )

    def test_pilot_can_record_activity_at_paired_stop_row(self):
        from services.transport_service.schemas import (
            MarkArrivedAtStop,
            RouteStudentStatusUpdate,
            StartRoute,
        )

        student = self.session.query(RouteStudent).filter(
            RouteStudent.route_id == 1, RouteStudent.student_id == 101,
        ).one()
        student.pickup_stop_id = 1
        student.drop_stop_id = 5
        self.session.add(RouteStop(
            stop_id=5, route_id=1, name="Green Park", stop_time="08:30",
            stop_type="drop", stop_order=1,
        ))
        self.session.commit()
        self.router.start_route(
            route_id=1, payload=StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.router.mark_arrived_at_stop(
            route_id=1, payload=MarkArrivedAtStop(stop_id=1),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.router.update_pickup_drop_status(
            route_id=1, student_id=101,
            payload=RouteStudentStatusUpdate(status="picked", stop_id=1),
            db=self.session, school_id=1, current_user=self.pilot1,
        )

        dropped = self.router.update_pickup_drop_status(
            route_id=1, student_id=101,
            payload=RouteStudentStatusUpdate(status="dropped", stop_id=5),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.assertEqual(dropped["status"], "dropped")

    def test_pilot_cannot_record_activity_at_a_different_stop(self):
        from services.transport_service.schemas import (
            MarkArrivedAtStop,
            RouteStudentStatusUpdate,
            StartRoute,
        )

        student = self.session.query(RouteStudent).filter(
            RouteStudent.route_id == 1, RouteStudent.student_id == 101,
        ).one()
        student.pickup_stop_id = 1
        student.drop_stop_id = 2
        student.status = "picked"
        self.session.commit()
        self.router.start_route(
            route_id=1, payload=StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.router.mark_arrived_at_stop(
            route_id=1, payload=MarkArrivedAtStop(stop_id=1),
            db=self.session, school_id=1, current_user=self.pilot1,
        )

        with self.assertRaises(AppError):
            self.router.update_pickup_drop_status(
                route_id=1, student_id=101,
                payload=RouteStudentStatusUpdate(status="dropped", stop_id=2),
                db=self.session, school_id=1, current_user=self.pilot1,
            )

    def test_arrived_handler(self):
        from services.transport_service.schemas import MarkArrivedAtStop
        self.router.start_route(
            route_id=1, payload=self.schemas.StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        row = self.router.mark_arrived_at_stop(
            route_id=1, payload=MarkArrivedAtStop(stop_id=1),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.assertEqual(row["current_stop_id"], 1)
        self.assertEqual(row["status"], "At Stop")

    def test_complete_route_handler_confirm(self):
        from services.transport_service.schemas import CompleteRoute, StartRoute, MarkArrivedAtStop, MarkPickupCompleted
        self.router.start_route(
            route_id=1, payload=StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        for stop_id in (1, 2, 3):
            self.router.mark_arrived_at_stop(
                route_id=1, payload=MarkArrivedAtStop(stop_id=stop_id),
                db=self.session, school_id=1, current_user=self.pilot1,
            )
            self.router.mark_pickup_completed(
                route_id=1, payload=MarkPickupCompleted(stop_id=stop_id),
                db=self.session, school_id=1, current_user=self.pilot1,
            )
        row = self.router.complete_route(
            route_id=1, payload=CompleteRoute(confirm=True),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.assertEqual(row["status"], "Completed")

    def test_complete_route_handler_without_confirm_rejected(self):
        from pydantic import ValidationError
        from services.transport_service.schemas import CompleteRoute, StartRoute
        self.router.start_route(
            route_id=1, payload=StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        with self.assertRaises(ValidationError):
            self.router.complete_route(
                route_id=1, payload=CompleteRoute(confirm=False),
                db=self.session, school_id=1, current_user=self.pilot1,
            )

    def test_delayed_handler(self):
        from services.transport_service.schemas import MarkDelayed, StartRoute
        self.router.start_route(
            route_id=1, payload=StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        row = self.router.mark_delayed(
            route_id=1, payload=MarkDelayed(reason="Heavy traffic"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.assertEqual(row["status"], "Delayed")
        self.assertEqual(row["delay_reason"], "Heavy traffic")

    def test_cancel_handler_confirm_and_reason(self):
        from services.transport_service.schemas import CancelRoute, StartRoute
        self.router.start_route(
            route_id=1, payload=StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        row = self.router.cancel_route(
            route_id=1, payload=CancelRoute(confirm=True, reason="Vehicle breakdown"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        self.assertEqual(row["status"], "Cancelled")

    def test_journey_detail_handler(self):
        self.router.start_route(
            route_id=1, payload=self.schemas.StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        detail = self.router.get_route_journey(
            route_id=1, db=self.session, school_id=1, current_user=self.admin,
        )
        self.assertEqual(detail["route_id"], 1)
        self.assertEqual(len(detail["stops"]), 3)

    def test_list_routes_journey_response_model(self):
        from services.transport_service.schemas import RouteRead
        self.router.start_route(
            route_id=1, payload=self.schemas.StartRoute(mode="running"),
            db=self.session, school_id=1, current_user=self.pilot1,
        )
        rows = self.router.list_routes(
            db=self.session, school_id=1, current_user=self.admin,
        )
        models = [RouteRead(**row) for row in rows]
        by_id = {m.route_id: m for m in models}
        self.assertEqual(by_id[1].stops_completed, 0)
        self.assertEqual(by_id[1].status, "Running")


class JourneyGuardTests(unittest.TestCase):
    """AST checks that journey endpoints keep their role guards."""

    def _route_by(self, method, path):
        tree = ast.parse(ROUTER_SOURCE.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and getattr(dec.func.value, "id", None) == "router"
                    ):
                        p = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else None
                        if dec.func.attr == method and p == path:
                            return node
        self.fail(f"route {method} {path} not found")

    def _roles_of(self, func):
        roles = set()
        for node in ast.walk(func):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Depends":
                arg = node.args[0] if node.args else None
                if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name) and arg.func.id == "require_role":
                    roles.add(tuple(a.value for a in arg.args if isinstance(a, ast.Constant)))
        return roles

    def test_journey_endpoints_require_admin_or_pilot(self):
        for path in (
            "/start", "/arrived", "/pickup-completed", "/drop-completed",
            "/next-stop", "/delayed", "/complete", "/cancel",
        ):
            func = self._route_by("post", f"/{{route_id}}{path}")
            self.assertEqual(
                self._roles_of(func), {("admin", "pilot")},
                f"POST {path} must be admin or pilot only",
            )

    def test_restart_endpoint_is_admin_only(self):
        func = self._route_by("post", "/{route_id}/restart")
        self.assertEqual(self._roles_of(func), {("admin",)})

    def test_journey_detail_is_readable_by_admin_and_pilot_only(self):
        func = self._route_by("get", "/{route_id}/journey")
        self.assertEqual(self._roles_of(func), {("admin", "pilot")})

    def test_list_routes_excludes_parent_school_wide_access(self):
        func = self._route_by("get", "")
        self.assertEqual(
            self._roles_of(func), {("admin", "pilot", "staff")},
        )
