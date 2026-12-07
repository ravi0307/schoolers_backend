"""Scoped leave history for parents, teachers, staff and pilots.

Runs against in-memory SQLite following the leave-review test convention.
"""
import ast
import importlib
import os
import re
import sys
import unittest
import uuid
from datetime import date
from pathlib import Path
from unittest.mock import patch

from fastapi import BackgroundTasks
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.dependencies import CurrentUser
from common.models import (
    Base,
    LeaveRequest,
    Parent,
    ParentStudent,
    School,
    SchoolClass,
    Staff,
    Student,
)

ROOT = Path(__file__).resolve().parent.parent
ROUTER_SOURCE = ROOT / "services" / "leave_service" / "router.py"
_ENGINES = []

LEAVE_TABLES = [
    t
    for t in Base.metadata.sorted_tables
    if t.name in (
        "schools",
        "classes",
        "parents",
        "students",
        "parent_student",
        "staff",
        "leave_requests",
    )
]


def seed(db):
    db.add_all(
        [
            School(
                school_id=1,
                name="School One",
                address="1 Main Rd",
                pincode="560001",
                city="Bengaluru",
                state="KA",
                country="India",
                primary_contact="+9199",
                primary_email="one@example.com",
            ),
            School(
                school_id=2,
                name="School Two",
                address="2 Main Rd",
                pincode="560001",
                city="Bengaluru",
                state="KA",
                country="India",
                primary_contact="+9198",
                primary_email="two@example.com",
            ),
            SchoolClass(class_id=5, school_id=1, name="Grade 5"),
            SchoolClass(class_id=7, school_id=2, name="Grade 7"),
            Parent(parent_id=10, school_id=1, name="Mrs. Rao", phone="1"),
            Parent(parent_id=11, school_id=1, name="Mr. Nair", phone="2"),
            Student(student_id=101, school_id=1, class_id=5, admission_no="ADM101", name="Aarav Rao"),
            Student(student_id=102, school_id=1, class_id=5, admission_no="ADM102", name="Anika Rao"),
            Student(student_id=103, school_id=1, class_id=5, admission_no="ADM103", name="Dormant", is_active=False),
            # Same display name as the pilot below: names are not identities.
            Student(student_id=104, school_id=1, class_id=5, admission_no="ADM104", name="Rohan Kulkarni"),
            ParentStudent(parent_id=10, student_id=101, relationship_="Mother"),
            ParentStudent(parent_id=10, student_id=102, relationship_="Mother"),
            ParentStudent(parent_id=10, student_id=103, relationship_="Mother"),
            ParentStudent(parent_id=10, student_id=104, relationship_="Mother"),
            Staff(staff_id=25, school_id=1, name="Rohan Kulkarni", role="Pilot", person_type="pilot"),
            LeaveRequest(
                leave_id=1,
                school_id=1,
                requester_type="Student",
                requester_name="Aarav Rao",
                from_date=date(2026, 3, 2),
                to_date=date(2026, 3, 3),
                reason="Family function",
                status="Pending",
            ),
            LeaveRequest(
                leave_id=2,
                school_id=1,
                requester_type="Student",
                requester_name="Anika Rao",
                from_date=date(2026, 4, 1),
                to_date=date(2026, 4, 2),
                reason="Medical",
                status="Approved",
            ),
            LeaveRequest(
                leave_id=3,
                school_id=1,
                requester_type="Teacher",
                requester_name="Mr. Nair",
                from_date=date(2026, 5, 1),
                to_date=date(2026, 5, 1),
                reason="Conference",
                status="Rejected",
            ),
            LeaveRequest(
                leave_id=4,
                school_id=2,
                requester_type="Student",
                requester_name="Neha Cross",
                from_date=date(2026, 5, 2),
                to_date=date(2026, 5, 3),
                reason="Trip",
                status="Pending",
            ),
            LeaveRequest(
                leave_id=5,
                school_id=1,
                requester_type="Student",
                requester_name="Aarav Rao",
                from_date=date(2026, 2, 1),
                to_date=date(2026, 2, 2),
                reason="Old request",
                status="Pending",
                is_active=False,
            ),
            LeaveRequest(
                leave_id=6,
                school_id=1,
                requester_type="Pilot",
                requester_name="Rohan Kulkarni",
                staff_id=25,
                from_date=date(2026, 6, 1),
                to_date=date(2026, 6, 2),
                reason="Family",
                status="Pending",
            ),
        ]
    )
    db.commit()


def tearDownModule():
    for engine in _ENGINES:
        engine.dispose()


class LeaveMineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        _ENGINES.append(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)
        service_dir = str(ROOT / "services" / "leave_service")
        if service_dir not in sys.path:
            sys.path.insert(0, service_dir)
        cls.router = importlib.import_module("router")

    def setUp(self):
        Base.metadata.drop_all(self.engine, tables=LEAVE_TABLES)
        Base.metadata.create_all(self.engine, tables=LEAVE_TABLES)
        self.session = self.Session()
        seed(self.session)

    def tearDown(self):
        self.session.close()

    def _repo(self):
        from services.leave_service import repository as repo

        return repo

    def _mine(self, role, linked_person_id):
        return self.router.list_my_leave_requests(
            db=self.session,
            school_id=1,
            current_user=CurrentUser(
                user_id=30, role=role, school_id=1, linked_person_id=linked_person_id
            ),
        )

    def test_parent_sees_every_active_request_for_their_children(self):
        rows = self._mine("parent", 10)
        self.assertEqual(sorted(row.leave_id for row in rows), [1, 2])

    def test_parent_never_sees_another_requesters_rows(self):
        ids = {row.leave_id for row in self._mine("parent", 10)}
        self.assertNotIn(3, ids, "another requester's row must not leak")
        self.assertNotIn(4, ids, "another school's row must not leak")
        self.assertNotIn(5, ids, "deleted rows must not appear")

    def test_duplicate_display_name_does_not_cross_requester_types(self):
        # A student and the pilot share "Rohan Kulkarni"; the parent must not
        # inherit the pilot's leave row just because the name matches.
        ids = {row.leave_id for row in self._mine("parent", 10)}
        self.assertNotIn(6, ids)
        pilot_ids = {row.leave_id for row in self._mine("pilot", 25)}
        self.assertEqual(pilot_ids, {6})

    def test_teacher_and_staff_see_only_their_own_type(self):
        self.assertEqual([row.leave_id for row in self._mine("teacher", 2)], [])
        self.assertEqual([row.leave_id for row in self._mine("staff", 12)], [])

    def test_parent_without_children_returns_empty(self):
        self.assertEqual(self._mine("parent", 11), [])

    def test_unlinked_user_returns_empty(self):
        self.assertEqual(self._mine("pilot", None), [])

    def test_create_resolves_staff_name_instead_of_trusting_client(self):
        out = self.router.create_leave_request(
            payload=self._payload(requester_type="Pilot", requester_name="Me"),
            db=self.session,
            school_id=1,
            current_user=CurrentUser(user_id=30, role="pilot", school_id=1, linked_person_id=25),
        )
        self.assertEqual(out.requester_name, "Rohan Kulkarni")
        self.assertIn(out.leave_id, [row.leave_id for row in self._mine("pilot", 25)])

    def _add_namesake_child(self):
        """A second 'Aarav Rao' linked to a different parent. Names are not ids."""
        self.session.add_all([
            Student(
                student_id=105, school_id=1, class_id=5,
                admission_no="ADM105", name="Aarav Rao",
            ),
            ParentStudent(parent_id=11, student_id=105, relationship_="Mother"),
        ])
        self.session.commit()

    def _parent_user(self, parent_id):
        return CurrentUser(user_id=30, role="parent", school_id=1, linked_person_id=parent_id)

    def test_create_student_leave_persists_verified_child(self):
        with patch.object(self.router, "notify_parents_for_student", return_value=[]):
            out = self.router.create_leave_request(
                payload=self._payload(
                    requester_type="Student", requester_name="Aarav Rao", student_id=101
                ),
                db=self.session,
                school_id=1,
                current_user=self._parent_user(10),
            )
        self.assertEqual(out.student_id, 101)

    def test_create_student_leave_rejects_another_parents_child(self):
        self._add_namesake_child()
        from common.exceptions import NotFoundError

        with self.assertRaises(NotFoundError):
            self.router.create_leave_request(
                payload=self._payload(
                    requester_type="Student", requester_name="Aarav Rao", student_id=105
                ),
                db=self.session,
                school_id=1,
                current_user=self._parent_user(10),
            )

    def test_create_student_leave_resolves_name_without_student_id(self):
        with patch.object(self.router, "notify_parents_for_student", return_value=[]):
            out = self.router.create_leave_request(
                payload=self._payload(
                    requester_type="Student", requester_name="Aarav Rao"
                ),
                db=self.session,
                school_id=1,
                current_user=self._parent_user(10),
            )
        self.assertEqual(out.student_id, 101)

    def test_create_non_parent_student_leave_resolves_unique_name_without_id(self):
        with patch.object(self.router, "notify_parents_for_student", return_value=[]):
            out = self.router.create_leave_request(
                payload=self._payload(
                    requester_type="Student", requester_name="Anika Rao"
                ),
                db=self.session,
                school_id=1,
                current_user=CurrentUser(
                    user_id=31, role="teacher", school_id=1, linked_person_id=None
                ),
            )
        self.assertEqual(out.student_id, 102)

    def test_non_parent_student_leave_rejects_ambiguous_name(self):
        self._add_namesake_child()
        from common.exceptions import NotFoundError

        with self.assertRaises(NotFoundError):
            self.router.create_leave_request(
                payload=self._payload(
                    requester_type="Student", requester_name="Aarav Rao"
                ),
                db=self.session,
                school_id=1,
                current_user=CurrentUser(
                    user_id=31, role="teacher", school_id=1, linked_person_id=None
                ),
            )

    def test_create_rejects_unlinked_parent_for_student_leave(self):
        from common.exceptions import ForbiddenError

        with self.assertRaises(ForbiddenError):
            self.router.create_leave_request(
                payload=self._payload(
                    requester_type="Student", requester_name="Aarav Rao", student_id=101
                ),
                db=self.session,
                school_id=1,
                current_user=CurrentUser(
                    user_id=30, role="parent", school_id=1, linked_person_id=None
                ),
            )

    def test_create_rolls_back_leave_when_notification_fails(self):
        with patch.object(
            self.router,
            "notify_parents_for_student",
            side_effect=RuntimeError("email down"),
        ):
            with self.assertRaises(RuntimeError):
                self.router.create_leave_request(
                    payload=self._payload(
                        requester_type="Student",
                        requester_name="Aarav Rao",
                        student_id=101,
                        reason="atomic-create",
                    ),
                    db=self.session,
                    school_id=1,
                    current_user=self._parent_user(10),
                )
        self.session.rollback()
        self.assertEqual(
            self.session.query(LeaveRequest)
            .filter(LeaveRequest.reason == "atomic-create")
            .count(),
            0,
        )

    def test_approve_rolls_back_status_when_notification_fails(self):
        leave = self.session.get(LeaveRequest, 1)
        leave.student_id = 101
        self.session.commit()
        with patch.object(
            self.router,
            "notify_parents_for_student",
            side_effect=RuntimeError("email down"),
        ):
            with self.assertRaises(RuntimeError):
                self.router.approve(
                    1,
                    db=self.session,
                    school_id=1,
                    current_user=CurrentUser(
                        user_id=99, role="admin", school_id=1, linked_person_id=None
                    ),
                )
        self.session.rollback()
        self.assertEqual(self.session.get(LeaveRequest, 1).status, "Pending")

    def test_leave_history_uses_identity_not_name_for_new_rows(self):
        self._add_namesake_child()
        # Identity-based leave for the namesake child of parent 11.
        self.session.add(LeaveRequest(
            leave_id=7, school_id=1, requester_type="Student",
            requester_name="Aarav Rao", student_id=105,
            from_date=date(2026, 7, 1), to_date=date(2026, 7, 2), status="Pending",
        ))
        self.session.commit()
        self.assertNotIn(
            7, {row.leave_id for row in self._mine("parent", 10)},
            "identity-based leave for another parent's child must not leak",
        )
        self.assertIn(7, {row.leave_id for row in self._mine("parent", 11)})

    def test_leave_notification_targets_only_verified_child(self):
        self._add_namesake_child()
        leave = self.session.get(LeaveRequest, 1)  # legacy name-only row
        # Legacy name-only rows stay visible but must not notify namesakes.
        with patch.object(self.router, "notify_parents_for_student") as notify:
            self.router._notify_leave(
                self.session, None, 1, leave,
                title="Leave request submitted", source_type="submitted",
            )
        notify.assert_not_called()

        # A verified identity row notifies exactly that child, never the namesake.
        leave.student_id = 101
        self.session.commit()
        with patch.object(self.router, "notify_parents_for_student") as notify:
            self.router._notify_leave(
                self.session, None, 1, leave,
                title="Leave request submitted", source_type="submitted",
            )
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[1], 101)

    def test_notify_leave_no_op_exits_return_empty_lists(self):
        leave = self.session.get(LeaveRequest, 1)  # legacy name-only student row
        with patch.object(self.router, "notify_parents_for_student") as notify:
            result = self.router._notify_leave(
                self.session, None, 1, leave,
                title="Leave request approved", source_type="approved",
            )
        self.assertEqual(result, [])
        notify.assert_not_called()

        leave.requester_type = "Pilot"  # non-student requester
        with patch.object(self.router, "notify_parents_for_student") as notify:
            result = self.router._notify_leave(
                self.session, None, 1, leave,
                title="Leave request submitted", source_type="submitted",
            )
        self.assertEqual(result, [])
        notify.assert_not_called()

        leave.requester_type = "Student"
        leave.student_id = 101
        notifications = [object()]
        with patch.object(
            self.router, "notify_parents_for_student", return_value=notifications
        ) as notify:
            result = self.router._notify_leave(
                self.session, None, 1, leave,
                title="Leave request rejected", source_type="rejected",
            )
        self.assertIs(result, notifications)
        notify.assert_called_once()

    def test_create_non_student_leave_with_background_tasks_is_notification_no_op(self):
        tasks = BackgroundTasks()
        with patch.object(self.router, "notify_parents_for_student") as notify:
            out = self.router.create_leave_request(
                payload=self._payload(requester_type="Pilot", reason="no-op-create"),
                db=self.session,
                school_id=1,
                current_user=CurrentUser(
                    user_id=30, role="pilot", school_id=1, linked_person_id=25
                ),
                background_tasks=tasks,
            )
        self.assertEqual(out.reason, "no-op-create")
        self.assertEqual(tasks.tasks, [])
        notify.assert_not_called()

    def test_approve_legacy_leave_with_background_tasks_is_notification_no_op(self):
        tasks = BackgroundTasks()
        with patch.object(self.router, "notify_parents_for_student") as notify:
            out = self.router.approve(
                1,
                db=self.session,
                school_id=1,
                current_user=CurrentUser(
                    user_id=99, role="admin", school_id=1, linked_person_id=None
                ),
                background_tasks=tasks,
            )
        self.assertEqual(out.status, "Approved")
        self.assertEqual(tasks.tasks, [])
        notify.assert_not_called()

    def test_reject_legacy_leave_with_background_tasks_is_notification_no_op(self):
        tasks = BackgroundTasks()
        with patch.object(self.router, "notify_parents_for_student") as notify:
            out = self.router.reject(
                1,
                db=self.session,
                school_id=1,
                current_user=CurrentUser(
                    user_id=99, role="admin", school_id=1, linked_person_id=None
                ),
                background_tasks=tasks,
            )
        self.assertEqual(out.status, "Rejected")
        self.assertEqual(tasks.tasks, [])
        notify.assert_not_called()

    # --- Legacy / backfill / rename tests (CodeRabbit follow-up) -----------------

    def test_legacy_staff_leave_without_staff_id_is_inaccessible_via_mine(self):
        """Legacy rows without verified staff_id are NOT accessible via /mine.

        The name-based fallback was removed for security: a teacher could
        rename to another teacher's name and steal their unlinked history.
        Legacy rows stay invisible until reconciled with verified ownership
        evidence (the backfill migration).
        """
        # Seed a legacy teacher leave with staff_id=NULL whose name matches
        # the pilot's name exactly.
        self.session.add(LeaveRequest(
            leave_id=20, school_id=1, requester_type="Teacher",
            requester_name="Rohan Kulkarni",  # same as pilot staff_id=25
            from_date=date(2026, 8, 1), to_date=date(2026, 8, 2), status="Pending",
        ))
        self.session.commit()

        # The staff member with that exact name must NOT see the legacy row.
        pilot_ids = {row.leave_id for row in self._mine("pilot", 25)}
        self.assertNotIn(20, pilot_ids, "unlinked legacy row must not be name-matched")

        # Nor may any other role variant of the same staff id.
        teacher_ids = {row.leave_id for row in self._mine("teacher", 25)}
        self.assertNotIn(20, teacher_ids)

    def test_namesake_staff_do_not_see_each_others_leaves(self):
        """Two staff with same name in same school - each sees only their own leaves."""
        # Add a second teacher with the same name "Rohan Kulkarni"
        self.session.add(Staff(
            staff_id=26, school_id=1, name="Rohan Kulkarni", role="Teacher", person_type="teacher",
        ))
        self.session.commit()

        # Create leave for staff_id=26 (new teacher)
        self.session.add(LeaveRequest(
            leave_id=21, school_id=1, requester_type="Teacher",
            requester_name="Rohan Kulkarni", staff_id=26,
            from_date=date(2026, 9, 1), to_date=date(2026, 9, 2), status="Pending",
        ))
        self.session.commit()

        # Pilot (staff_id=25) sees only their own leave (leave_id=6)
        pilot_ids = {row.leave_id for row in self._mine("pilot", 25)}
        self.assertEqual(pilot_ids, {6}, "pilot must not see namesake teacher's leave")

        # Teacher (staff_id=26) sees only their own leave (leave_id=21)
        teacher_ids = {row.leave_id for row in self._mine("teacher", 26)}
        self.assertEqual(teacher_ids, {21}, "teacher must not see pilot's leave")

    def test_same_type_namesakes_are_separated_by_staff_id(self):
        """Two pilots with the same name: staff_id, not the type, isolates them.

        Both rows share requester_type "Pilot" and requester_name, so a filter
        that checked only the type (or merely that staff_id is present) would
        leak one pilot's leave to the other. Each pilot must see only their own.
        """
        self.session.add(Staff(
            staff_id=29, school_id=1, name="Rohan Kulkarni", role="Pilot", person_type="pilot",
        ))
        self.session.add(LeaveRequest(
            leave_id=31, school_id=1, requester_type="Pilot",
            requester_name="Rohan Kulkarni", staff_id=29,
            from_date=date(2026, 12, 1), to_date=date(2026, 12, 2), status="Pending",
        ))
        self.session.commit()

        first_ids = {row.leave_id for row in self._mine("pilot", 25)}
        second_ids = {row.leave_id for row in self._mine("pilot", 29)}
        self.assertEqual(first_ids, {6}, "pilot 25 must see only their own pilot leave")
        self.assertEqual(second_ids, {31}, "pilot 29 must see only their own pilot leave")

    def test_inactive_staff_do_not_see_history(self):
        """A removed pilot cannot read history while an old token is still valid."""
        self.session.query(Staff).filter(Staff.staff_id == 25).update(
            {"is_active": False}
        )
        self.session.commit()

        self.assertEqual(
            self._mine("pilot", 25),
            [],
            "an inactive staff row must not expose leave history",
        )

    def test_same_role_namesakes_do_not_see_unlinked_legacy_rows(self):
        """Same-role namesakes with a NULL-staff_id row: neither sees it.

        SECURITY: The backfill migration is now READ-ONLY and does not auto-assign staff_id.
        Legacy rows without verified ownership evidence remain NULL. The /mine endpoint
        filters by staff_id only, so unlinked rows are inaccessible to everyone.
        """
        # Second teacher named "Rohan Kulkarni" (same role as the pilot's
        # teacher counterpart) plus a legacy unlinked Teacher leave.
        self.session.add(Staff(
            staff_id=27, school_id=1, name="Priya Sharma", role="Teacher", person_type="teacher",
        ))
        self.session.add(LeaveRequest(
            leave_id=22, school_id=1, requester_type="Teacher",
            requester_name="Priya Sharma", staff_id=None,
            from_date=date(2026, 10, 1), to_date=date(2026, 10, 2), status="Pending",
        ))
        self.session.commit()

        teacher_ids = {row.leave_id for row in self._mine("teacher", 27)}
        self.assertEqual(
            teacher_ids,
            set(),
            "name-holder must not inherit an unlinked legacy row, even with a unique name match",
        )

    def test_staff_who_renamed_after_leave_filed_does_not_get_exposed(self):
        """If staff rename after leave filed, the new name-holder must NOT see the legacy row.

        SECURITY: The backfill migration is READ-ONLY and logs matches for manual
        reconciliation only. Legacy rows with staff_id=NULL are inaccessible via /mine.
        This test verifies that a staff member who exists (even with a matching name)
        cannot see an unlinked legacy row through the /mine endpoint.
        """
        # Create a new teacher who will "become" the namesake AFTER the leave exists.
        # Staff created after the pilot's leave (leave_id=6 created at pilot's join).
        self.session.add(Staff(
            staff_id=28, school_id=1, name="Rohan Kulkarni", role="Teacher", person_type="teacher",
        ))
        # A legacy unlinked leave for "Rohan Kulkarni" (could belong to pilot who left)
        self.session.add(LeaveRequest(
            leave_id=23, school_id=1, requester_type="Teacher",
            requester_name="Rohan Kulkarni", staff_id=None,
            from_date=date(2026, 8, 15), to_date=date(2026, 8, 16), status="Pending",
        ))
        self.session.commit()

        # The new teacher (staff_id=28) must NOT see the unlinked legacy row
        teacher_ids = {row.leave_id for row in self._mine("teacher", 28)}
        self.assertEqual(teacher_ids, set(), "name-changed staff must not see unlinked legacy leaves")

        # The pilot (staff_id=25) still sees only their own linked leave
        pilot_ids = {row.leave_id for row in self._mine("pilot", 25)}
        self.assertEqual(pilot_ids, {6}, "pilot sees only their linked leave")

    def test_rename_does_not_break_leave_ownership(self):
        """Changing staff.name does not affect /mine - ownership bound to staff_id."""
        # Rename the pilot from "Rohan Kulkarni" to "Rohan Kulkarni-Updated"
        pilot = self.session.get(Staff, 25)
        self.assertEqual(pilot.name, "Rohan Kulkarni")
        pilot.name = "Rohan Kulkarni-Updated"
        self.session.commit()

        # /mine for the pilot still returns their leave (leave_id=6)
        pilot_ids = {row.leave_id for row in self._mine("pilot", 25)}
        self.assertEqual(pilot_ids, {6}, "rename must not hide own leave history")

        # The leave row still has the old requester_name, but staff_id still matches
        leave = self.session.get(LeaveRequest, 6)
        self.assertEqual(leave.requester_name, "Rohan Kulkarni", "requester_name unchanged")
        self.assertEqual(leave.staff_id, 25, "staff_id unchanged")

    def _payload(self, **overrides):
        data = {
            "requester_type": "Pilot",
            "requester_name": "Me",
            "from_date": date(2026, 11, 10),
            "to_date": date(2026, 11, 11),
            "reason": "wiring",
        }
        data.update(overrides)
        from schemas import LeaveRequestCreate

        return LeaveRequestCreate(**data)


class LeaveStaffOwnershipMigrationTests(unittest.TestCase):
    """PostgreSQL audit check for legacy leave-request ownership.

    The audit is intentionally read-only. This test recreates the risky
    scenario in an isolated schema: a staff member who existed before the leave
    is filed later adopts the original owner's name, becoming the only active
    match. A name-based backfill would assign the leave to them; the audit must
    leave ``staff_id`` NULL for manual reconciliation.

    Set ``TEST_POSTGRES_DSN`` to an isolated PostgreSQL database to run it.
    """

    @unittest.skipUnless(
        os.environ.get("TEST_POSTGRES_DSN"),
        "set TEST_POSTGRES_DSN to an isolated PostgreSQL database",
    )
    def test_backfill_audit_never_assigns_staff_id_after_a_rename(self):
        import psycopg2

        dsn = os.environ["TEST_POSTGRES_DSN"]
        # A throwaway schema keeps the audit away from the real schoolers data
        # and makes the test safe to run against a shared database.
        schema = f"leave_audit_test_{uuid.uuid4().hex[:12]}"

        backfill_sql = (ROOT / "db-migration-leave-staff-backfill.sql").read_text(
            encoding="utf-8"
        )
        match = re.search(
            r"DO\s*\$\$.*?END\s*\$\$\s*;",
            backfill_sql,
            re.DOTALL | re.IGNORECASE,
        )
        self.assertIsNotNone(match, "could not find the audit DO block")
        audit_sql = match.group(0).replace("schoolers.", f'"{schema}".')

        conn = psycopg2.connect(dsn)
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(f'CREATE SCHEMA "{schema}"')
                    cur.execute(
                        f'''
                        CREATE TABLE "{schema}".staff (
                            staff_id INTEGER PRIMARY KEY,
                            school_id INTEGER,
                            name TEXT,
                            role TEXT,
                            person_type TEXT,
                            is_active BOOLEAN DEFAULT TRUE,
                            created_at TIMESTAMP DEFAULT NOW()
                        )
                        '''
                    )
                    cur.execute(
                        f'''
                        CREATE TABLE "{schema}".leave_requests (
                            leave_id INTEGER PRIMARY KEY,
                            school_id INTEGER,
                            requester_type TEXT,
                            requester_name TEXT,
                            from_date DATE,
                            to_date DATE,
                            status TEXT,
                            is_active BOOLEAN DEFAULT TRUE,
                            staff_id INTEGER REFERENCES "{schema}".staff(staff_id)
                                ON DELETE SET NULL,
                            created_at TIMESTAMP DEFAULT NOW()
                        )
                        '''
                    )
                    # Staff 300 owned the name when the leave was filed, then
                    # renamed away afterwards.
                    cur.execute(
                        f'''
                        INSERT INTO "{schema}".staff
                            (staff_id, school_id, name, role, person_type, is_active, created_at)
                        VALUES
                            (300, 1, 'Original Owner', 'Teacher', 'teacher', TRUE, '2026-01-01'),
                            (301, 1, 'Another Person', 'Teacher', 'teacher', TRUE, '2026-01-02')
                        '''
                    )
                    cur.execute(
                        f'''
                        INSERT INTO "{schema}".leave_requests
                            (leave_id, school_id, requester_type, requester_name,
                             from_date, to_date, status, is_active, staff_id, created_at)
                        VALUES
                            (999, 1, 'Teacher', 'Original Owner',
                             '2026-03-01', '2026-03-05', 'Pending', TRUE, NULL, '2026-03-01')
                        '''
                    )
                    # Staff 301 existed before the leave but adopts the owner's
                    # name only afterwards, so a name match alone cannot prove
                    # ownership.
                    cur.execute(
                        f"""UPDATE "{schema}".staff SET name = 'Renamed Owner' WHERE staff_id = 300"""
                    )
                    cur.execute(
                        f"""UPDATE "{schema}".staff SET name = 'Original Owner' WHERE staff_id = 301"""
                    )
                    cur.execute(audit_sql)
                    cur.execute(
                        f'''SELECT staff_id FROM "{schema}".leave_requests WHERE leave_id = 999'''
                    )
                    staff_id_after_audit = cur.fetchone()[0]

            self.assertEqual(conn.status, psycopg2.extensions.STATUS_READY)
            self.assertIsNone(
                staff_id_after_audit,
                "audit SQL must not assign staff_id from a name match, "
                "even when that match is unique",
            )
        finally:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            conn.close()

class LeaveMineGuardTests(unittest.TestCase):
    def _route(self):
        tree = ast.parse(ROUTER_SOURCE.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and getattr(dec.func.value, "id", None) == "router"
                        and dec.func.attr == "get"
                        and dec.args
                        and isinstance(dec.args[0], ast.Constant)
                        and dec.args[0].value == "/mine"
                    ):
                        return node
        self.fail("GET /mine route not found")

    def test_mine_excludes_admin_and_is_school_scoped(self):
        func = self._route()
        roles, scope = set(), False
        for node in ast.walk(func):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Depends":
                arg = node.args[0] if node.args else None
                if isinstance(arg, ast.Name) and arg.id == "require_school_scope":
                    scope = True
                elif isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name) and arg.func.id == "require_role":
                    roles = {a.value for a in arg.args if isinstance(a, ast.Constant)}
        self.assertEqual(roles, {"parent", "teacher", "staff", "pilot"})
        self.assertTrue(scope)


if __name__ == "__main__":
    unittest.main()
