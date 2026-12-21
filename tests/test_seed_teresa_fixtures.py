"""Tests for the Teresa Convent fixture seeders and their CLI.

These cover the pure planning logic (deterministic plans, invariants, window
coverage), the safety gates and manifest paths, the seed CLI dispatch, and the
helper functions shared by the other fixture modules. The database-backed
tests use SQLite so they run without Postgres.
"""
from __future__ import annotations

import datetime as dt
import os
import random
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.models import (
    Base,
    School,
    SchoolClass,
    Staff,
    Student,
    User,
)
from seed import (
    accounts,
    attendance_marks,
    broadcast,
    exams_teresa,
    holidays,
    leave_management,
    notification_variety,
    run as run_mod,
    school_notifications,
    support_tickets,
    timetable,
    timetable_teresa,
    transport_trips,
)

ACCOUNTS_TABLES = [
    "schools", "users", "classes", "staff", "students",
    "staff_salaries", "student_fees",
]
SUPPORT_TABLES = [
    "schools", "users", "staff", "support_tickets", "support_ticket_messages",
]


def _school(school_id: int, name: str) -> School:
    return School(
        school_id=school_id,
        name=name,
        address="1 Test Road",
        pincode="560001",
        city="Bengaluru",
        state="KA",
        primary_contact="9000000000",
        primary_email=f"school{school_id}@example.test",
    )


def _create_tables(tables: list[str]):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(
        engine, tables=[Base.metadata.tables[name] for name in tables]
    )
    return engine


class AccountsPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = _create_tables(ACCOUNTS_TABLES)
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    def setUp(self):
        db = self.Session()
        for name in ACCOUNTS_TABLES:
            db.execute(Base.metadata.tables[name].delete())
        db.add_all(
            [
                _school(4, "Teresa convent School"),
                _school(1, "Other School"),
                SchoolClass(class_id=10, school_id=4, name="Class 3A"),
                SchoolClass(class_id=11, school_id=4, name="Class 8B"),
                SchoolClass(class_id=12, school_id=4, name="Class 10A"),
                SchoolClass(class_id=13, school_id=1, name="Class 4A"),
                Staff(
                    staff_id=1, school_id=4, name="Math Teacher",
                    role="Teacher", role_title="Mathematics Teacher",
                ),
                Staff(
                    staff_id=2, school_id=4, name="Accountant",
                    role="Staff", role_title="Accountant",
                ),
                Staff(
                    staff_id=3, school_id=4, name="Former Teacher",
                    role="Teacher", role_title="Science Teacher", is_active=False,
                ),
                Staff(
                    staff_id=4, school_id=1, name="Other Teacher",
                    role="Teacher", role_title="English Teacher",
                ),
            ]
        )
        for index, student_id in enumerate(range(100, 112)):
            class_id = (10, 11, 12)[index % 3]
            db.add(
                Student(
                    student_id=student_id,
                    school_id=4,
                    class_id=class_id,
                    admission_no=f"T{student_id}",
                    name=f"Student {student_id}",
                )
            )
        db.add(
            Student(
                student_id=199, school_id=4, class_id=10,
                admission_no="T199", name="Inactive Student", is_active=False,
            )
        )
        db.add(
            Student(
                student_id=200, school_id=1, class_id=13,
                admission_no="O200", name="Other School Student",
            )
        )
        db.commit()
        db.close()

    def _plan(self):
        db = self.Session()
        try:
            return accounts.build_plan(db)
        finally:
            db.close()

    def test_build_plan_is_deterministic_and_scoped_to_active_teresa_roster(self):
        plan = self._plan()
        again = self._plan()

        self.assertEqual(plan, again)
        self.assertEqual([s["staff_id"] for s in plan["staff"]], [1, 2])
        self.assertEqual([s["student_id"] for s in plan["students"]], list(range(100, 112)))
        self.assertEqual(plan["months"], accounts.MONTHS)
        self.assertEqual(len(plan["months"]), 21)
        self.assertEqual(plan["months"][0], "2025-04")
        self.assertEqual(plan["months"][-1], "2026-12")
        self.assertEqual(plan["current_month"], "2026-12")
        self.assertEqual(len(plan["salaries"]), 2 * 21)

        active_students = set(range(100, 112))
        self.assertTrue(all(row["student_id"] in active_students for row in plan["fees"]))
        self.assertTrue(all(row["month"] in accounts.MONTHS for row in plan["fees"]))

    def test_salary_rows_cover_every_month_and_balance(self):
        plan = self._plan()
        rows = plan["salaries"]

        by_staff = Counter(row["staff_id"] for row in rows)
        self.assertEqual(by_staff, {1: 21, 2: 21})
        staff_by_id = {s["staff_id"]: s for s in plan["staff"]}
        for row in rows:
            gross = row["gross_salary"]
            self.assertAlmostEqual(row["basic_salary"] + row["allowances"], gross, places=2)
            self.assertAlmostEqual(row["amount"], gross - row["deductions"], places=2)
            self.assertAlmostEqual(
                gross,
                accounts.SALARY_GROSS[staff_by_id[row["staff_id"]]["title"]],
                places=2,
            )
            self.assertLessEqual(row["paid_on"], accounts.NOW_DATE)
            expected_day = 18 if row["month"] == accounts.CURRENT_MONTH else 28
            self.assertEqual(row["paid_on"], accounts._salary_paid_on(row["month"]))
            self.assertEqual(row["paid_on"].day, expected_day)

        self.assertEqual(accounts._salary_paid_on("2025-04"), dt.date(2025, 4, 28))
        self.assertEqual(accounts._salary_paid_on("2026-12"), dt.date(2026, 12, 18))

    def test_fee_rows_use_class_bands_and_partial_full_invariants(self):
        plan = self._plan()
        rows = plan["fees"]
        students = {s["student_id"]: s for s in plan["students"]}

        self.assertTrue(rows)
        for row in rows:
            base = students[row["student_id"]]["monthly_fee"]
            self.assertEqual(base, accounts.class_monthly_fee(students[row["student_id"]]["class_name"]))
            self.assertGreater(row["amount"], 0)
            self.assertLessEqual(row["amount"], base)
            self.assertEqual(row["partial"], row["amount"] < base)
            if not row["partial"]:
                self.assertEqual(row["amount"], base)
                self.assertEqual(row["note"], f"Tuition fee {row['month']}")
            else:
                self.assertGreaterEqual(row["amount"], 500.0)
                self.assertIn("Part payment", row["note"])
            self.assertEqual(row["current"], row["month"] == accounts.CURRENT_MONTH)
            self.assertLessEqual(row["paid_on"], accounts.NOW_DATE)
            self.assertEqual(row["school_id"], accounts.SCHOOL_ID)

        self.assertTrue(any(row["partial"] for row in rows), "fixture should include part payments")
        self.assertTrue(any(not row["partial"] for row in rows))
        self.assertTrue(all(row["current"] for row in rows if row["month"] == accounts.CURRENT_MONTH))
        self.assertFalse(any(row["current"] for row in rows if row["month"] != accounts.CURRENT_MONTH))

    def test_summary_matches_plan(self):
        plan = self._plan()
        summary = accounts._summarize_plan(plan)

        self.assertEqual(summary["months"], 21)
        self.assertEqual(summary["month_range"], "2025-04..2026-12")
        self.assertEqual(summary["current_month"], "2026-12")
        self.assertEqual(
            summary["staff"],
            {"active": 2, "teaching": 1, "non_teaching": 1, "months_per_staff": 21},
        )
        self.assertEqual(summary["students"]["active"], 12)
        self.assertEqual(summary["students"]["months"], 21)
        self.assertEqual(summary["salaries"]["rows"], len(plan["salaries"]))
        self.assertAlmostEqual(
            summary["salaries"]["total"],
            round(sum(row["amount"] for row in plan["salaries"]), 2),
            places=2,
        )
        self.assertEqual(set(summary["salaries"]["by_month"]), set(accounts.MONTHS))
        for month in accounts.MONTHS:
            bucket = summary["salaries"]["by_month"][month]
            self.assertEqual(bucket["count"], 2)
            self.assertEqual(bucket["teaching"], 1)
            self.assertEqual(bucket["non_teaching"], 1)

        self.assertEqual(summary["fees"]["rows"], len(plan["fees"]))
        self.assertEqual(
            summary["fees"]["history_rows"] + summary["fees"]["current_rows"],
            len(plan["fees"]),
        )
        self.assertEqual(
            summary["fees"]["partials"],
            sum(1 for row in plan["fees"] if row["partial"]),
        )
        self.assertEqual(set(summary["fees"]["by_month"]), set(accounts.MONTHS))
        for month in accounts.MONTHS:
            bucket = summary["fees"]["by_month"][month]
            month_rows = [row for row in plan["fees"] if row["month"] == month]
            self.assertEqual(bucket["count"], len(month_rows))
            self.assertAlmostEqual(bucket["amount"], round(sum(r["amount"] for r in month_rows), 2), places=2)
            self.assertEqual(bucket["gap"], 12 - len(month_rows))
        self.assertGreaterEqual(summary["students"]["min_entries"], 0)
        self.assertLessEqual(summary["students"]["max_entries"], 21)

    def test_teaching_and_fee_band_helpers(self):
        self.assertTrue(accounts.is_teaching("Mathematics Teacher"))
        self.assertTrue(accounts.is_teaching("Math Tutor"))
        self.assertFalse(accounts.is_teaching("Accountant"))
        self.assertFalse(accounts.is_teaching(None))

        self.assertEqual(accounts.class_monthly_fee("Class 1A"), 3200.0)
        self.assertEqual(accounts.class_monthly_fee("Class 3A"), 3200.0)
        self.assertEqual(accounts.class_monthly_fee("Class 5B"), 3800.0)
        self.assertEqual(accounts.class_monthly_fee("Class 8A"), 4600.0)
        self.assertEqual(accounts.class_monthly_fee("Class 10A"), 5800.0)
        self.assertEqual(accounts.class_monthly_fee("Class 12"), 5800.0)
        self.assertEqual(accounts.class_monthly_fee("Nursery"), 3200.0)
        self.assertEqual(accounts.class_monthly_fee(None), 3200.0)

    def test_wrong_school_and_unknown_role_raise(self):
        db = self.Session()
        try:
            with self.assertRaises(SystemExit):
                accounts.build_plan(db, school_name="Other School")
        finally:
            db.close()

        db = self.Session()
        try:
            db.add(
                Staff(
                    staff_id=50, school_id=4, name="Astronaut",
                    role="Staff", role_title="Astronaut",
                )
            )
            db.commit()
            with self.assertRaises(SystemExit) as ctx:
                accounts.build_plan(db)
            self.assertIn("Astronaut", str(ctx.exception))
        finally:
            db.close()


class SupportPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = _create_tables(SUPPORT_TABLES)
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    def setUp(self):
        db = self.Session()
        for name in SUPPORT_TABLES:
            db.execute(Base.metadata.tables[name].delete())
        db.add_all(
            [
                _school(4, "Teresa convent School"),
                _school(1, "Other School"),
                Staff(
                    staff_id=101, school_id=4, name="Sunny Gupta",
                    role="Admin", person_type="admin",
                ),
                Staff(
                    staff_id=102, school_id=4, name="Kavita Nair",
                    role="Sub-Admin", person_type="staff",
                ),
                User(
                    user_id=354, school_id=4, role="admin", username="sunny.gupta",
                    password_hash="x", linked_person_id=101,
                ),
                User(
                    user_id=380, school_id=4, role="subadmin", username="kavita.nair",
                    password_hash="x", linked_person_id=102,
                ),
                User(
                    user_id=272, school_id=None, role="master", username="ravi",
                    password_hash="x",
                ),
                User(
                    user_id=381, school_id=None, role="master", username="master",
                    password_hash="x",
                ),
            ]
        )
        db.commit()
        db.close()

    def _plan(self):
        db = self.Session()
        try:
            return support_tickets.build_plan(db)
        finally:
            db.close()

    def test_validate_actors_resolves_linked_staff_names(self):
        db = self.Session()
        try:
            actors = support_tickets._validate_actors(db, support_tickets.SCHOOL_NAME)
            self.assertEqual(actors["school_name"], "Teresa convent School")
            self.assertEqual(actors["admin"], {"user_id": 354, "role": "admin", "name": "Sunny Gupta"})
            self.assertEqual(actors["subadmin"], {"user_id": 380, "role": "subadmin", "name": "Kavita Nair"})
            self.assertEqual(
                actors["masters"],
                [
                    {"user_id": 272, "role": "master", "name": "ravi"},
                    {"user_id": 381, "role": "master", "name": "master"},
                ],
            )
            self.assertEqual(support_tickets._resolve_name(db, 354), "Sunny Gupta")
            self.assertEqual(support_tickets._resolve_name(db, 272), "ravi")
        finally:
            db.close()

    def test_build_plan_is_deterministic_and_matches_window(self):
        plan = self._plan()
        again = self._plan()

        self.assertEqual(plan, again)
        self.assertEqual(len(plan), support_tickets.TOTAL_COUNT)
        self.assertEqual(plan, sorted(plan, key=lambda item: (item["created_at"], item["subject"])))
        self.assertTrue(all(t["school_id"] == 4 for t in plan))
        self.assertTrue(all(t["created_by"] in (354, 380) for t in plan))
        self.assertTrue(all(t["created_at"] < support_tickets.NOW for t in plan))

        cutoff = dt.datetime(2026, 11, 21)
        historical = [t for t in plan if t["created_at"] < cutoff]
        current = [t for t in plan if t["created_at"] >= cutoff]
        self.assertEqual(len(historical), support_tickets.HISTORICAL_COUNT)
        self.assertEqual(len(current), support_tickets.CURRENT_COUNT)
        self.assertEqual(len(plan), support_tickets.HISTORICAL_COUNT + support_tickets.CURRENT_COUNT)

    def test_ticket_category_and_status_totals_match_constants(self):
        plan = self._plan()
        summary = support_tickets._summarize_plan(plan)

        expected_status = Counter(support_tickets.HIST_RESOLVED_STATUS)
        expected_status.update(support_tickets.HIST_MIXED_STATUS)
        expected_status.update(support_tickets.CURRENT_STATUS_PLAN)
        self.assertEqual(summary["status"], dict(sorted(expected_status.items())))
        self.assertEqual(summary["category"], dict(sorted(support_tickets.CATEGORY_PLAN.items())))
        self.assertEqual(summary["tickets"], 210)
        self.assertEqual(summary["messages"], sum(len(t["messages"]) for t in plan))
        self.assertEqual(
            summary["attachments"],
            sum(len(m["attachments"]) for t in plan for m in t["messages"]),
        )
        self.assertGreater(summary["messages"], summary["tickets"])
        self.assertGreater(summary["attachments"], 0)

    def test_ticket_messages_are_well_formed_and_chronological(self):
        plan = self._plan()
        natural_keys = set()

        for ticket in plan:
            key = (ticket["school_id"], ticket["subject"], ticket["created_at"])
            self.assertNotIn(key, natural_keys)
            natural_keys.add(key)

            messages = ticket["messages"]
            self.assertGreaterEqual(len(messages), 1)
            self.assertLessEqual(len(messages), 12)
            self.assertEqual(messages[0]["author_user_id"], ticket["created_by"])
            self.assertEqual(messages[0]["author_name"], ticket["created_by_name"])
            self.assertEqual(messages[0]["author_role"], "admin" if ticket["created_by"] == 354 else "subadmin")
            self.assertEqual(messages[-1]["author_user_id"], ticket["modified_by"])
            self.assertGreaterEqual(ticket["modified_at"], messages[-1]["created_at"])
            self.assertLessEqual(ticket["modified_at"], support_tickets.NOW)

            previous = None
            for message in messages:
                self.assertLessEqual(message["created_at"], support_tickets.NOW)
                if previous is not None:
                    self.assertGreater(message["created_at"], previous)
                previous = message["created_at"]

                self.assertIn(message["author_role"], {"admin", "subadmin", "master"})
                if message["author_role"] == "master":
                    self.assertIn(message["author_user_id"], support_tickets.MASTER_USER_IDS)
                    self.assertEqual(message["author_name"], "ravi" if message["author_user_id"] == 272 else "master")
                else:
                    self.assertEqual(message["author_user_id"], ticket["created_by"])
                    self.assertEqual(message["author_name"], ticket["created_by_name"])

                self.assertTrue(message["body"].strip())
                self.assertLessEqual(len(message["attachments"]), 2)
                if message["author_role"] == "master":
                    self.assertEqual(message["attachments"], [])
                for url in message["attachments"]:
                    self.assertIn(url, support_tickets.ATTACHMENT_URLS)

            if len(messages) == 1:
                self.assertEqual(messages[0]["author_role"], ticket["created_by"] == 354 and "admin" or "subadmin")
            else:
                self.assertEqual(messages[0]["author_role"] != "master", True)
            if ticket["status"] in ("Completed", "Cancelled"):
                self.assertEqual(messages[-1]["author_role"], "master")
            if ticket["status"] == "Open":
                self.assertTrue(all(m["author_role"] != "master" for m in messages))

    def test_role_plan_invariants(self):
        rng = random.Random(1)
        self.assertEqual(support_tickets._roles(rng, 1, "Open"), ["requester"])
        self.assertEqual(support_tickets._roles(rng, 2, "Open"), ["requester", "requester"])
        completed = support_tickets._roles(rng, 4, "Completed")
        self.assertEqual(completed[0], "requester")
        self.assertEqual(completed[-1], "master")
        cancelled = support_tickets._roles(rng, 6, "Cancelled")
        self.assertEqual(cancelled[0], "requester")
        self.assertEqual(cancelled[-1], "master")
        active = support_tickets._roles(rng, 5, "In progress")
        self.assertEqual(active[0], "requester")
        self.assertTrue(set(active) <= {"requester", "master"})

    def test_wrong_school_or_bad_actor_raises(self):
        db = self.Session()
        try:
            with self.assertRaises(SystemExit):
                support_tickets.build_plan(db, school_name="Other School")
            with self.assertRaises(SystemExit):
                support_tickets._resolve_name(db, 99999)
        finally:
            db.close()

        db = self.Session()
        try:
            db.query(User).filter(User.user_id == 354).update({"school_id": 1})
            db.commit()
            with self.assertRaises(SystemExit) as ctx:
                support_tickets.build_plan(db)
            self.assertIn("354", str(ctx.exception))
        finally:
            db.close()


class SeedGateAndManifestTests(unittest.TestCase):
    LOCAL_URL = "postgresql://u:p@localhost:5432/schoolers"

    def _assert_gate(self, module, flag):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit):
                module._require_seed_gate(self.LOCAL_URL)

        with patch.dict(os.environ, {flag: "true"}, clear=True):
            module._require_seed_gate(self.LOCAL_URL)
            module._require_seed_gate("postgresql://u:p@127.0.0.1:5432/schoolers")
            module._require_seed_gate("postgresql://u:p@[::1]:5432/schoolers")
            module._require_seed_gate("sqlite://")

        for key in ("NODE_ENV", "ENV"):
            with patch.dict(os.environ, {flag: "true", key: "production"}, clear=True):
                with self.assertRaises(SystemExit):
                    module._require_seed_gate(self.LOCAL_URL)

        for url in (
            "postgresql://u:p@db.example.com:5432/schoolers",
            "postgresql://u:p@10.0.0.5:5432/schoolers",
        ):
            with patch.dict(os.environ, {flag: "true"}, clear=True):
                with self.assertRaises(SystemExit):
                    module._require_seed_gate(url)

    def test_accounts_seed_gate(self):
        self._assert_gate(accounts, "ALLOW_ACCOUNTS_SEED")

    def test_support_seed_gate(self):
        self._assert_gate(support_tickets, "ALLOW_SUPPORT_SEED")

    def test_manifest_paths_accept_only_their_own_prefix(self):
        modules = [
            (accounts, "acc"),
            (support_tickets, "sup"),
            (transport_trips, "tr"),
            (holidays, "hd"),
            (leave_management, "lv"),
            (notification_variety, "nv"),
            (broadcast, "bc"),
            (attendance_marks, "am"),
        ]
        for module, prefix in modules:
            run_id = f"{prefix}-20261220-abc123"
            path = module.manifest_path(run_id)
            self.assertEqual(path, module.MANIFEST_DIR / f"{run_id}.json")
            for bad in (
                "",
                prefix,
                f"{prefix}-",
                "wrong-123",
                f"{prefix}-bad/thing",
                f"{prefix}-bad space",
            ):
                with self.subTest(module=module.__name__, run_id=bad):
                    with self.assertRaises(SystemExit):
                        module.manifest_path(bad)


class SeedRunCliTests(unittest.TestCase):
    def test_guard_local_accepts_local_and_rejects_production_or_remote(self):
        with patch.dict(os.environ, {}, clear=True):
            for url in (
                "postgresql://u:p@localhost:5432/schoolers",
                "postgresql://u:p@127.0.0.1:5432/schoolers",
                "postgresql://u:p@[::1]:5432/schoolers",
                "sqlite://",
            ):
                run_mod.guard_local(url)

            with patch.dict(os.environ, {"NODE_ENV": "production"}, clear=True):
                with self.assertRaises(SystemExit):
                    run_mod.guard_local("postgresql://u:p@localhost:5432/schoolers")

            with patch.dict(os.environ, {"ENV": "production"}, clear=True):
                with self.assertRaises(SystemExit):
                    run_mod.guard_local("postgresql://u:p@localhost:5432/schoolers")

            with self.assertRaises(SystemExit):
                run_mod.guard_local("postgresql://u:p@db.example.com:5432/schoolers")

    def test_parser_exposes_accounts_and_support_commands(self):
        parser = run_mod.build_parser()

        args = parser.parse_args(["accounts", "--verify"])
        self.assertIs(args.func, run_mod.cmd_accounts)
        self.assertEqual(args.school, "Teresa convent School")
        self.assertTrue(args.verify)
        self.assertFalse(args.dry_run)
        self.assertIsNone(args.cleanup)

        args = parser.parse_args(
            ["accounts", "--dry-run", "--school", "Other School"]
        )
        self.assertTrue(args.dry_run)
        self.assertEqual(args.school, "Other School")

        args = parser.parse_args(["accounts", "--cleanup", "acc-123"])
        self.assertEqual(args.cleanup, "acc-123")

        args = parser.parse_args(["support-tickets", "--verify"])
        self.assertIs(args.func, run_mod.cmd_support_tickets)
        self.assertEqual(args.school, "Teresa convent School")
        self.assertTrue(args.verify)

        args = parser.parse_args(["support-tickets", "--cleanup", "sup-123"])
        self.assertEqual(args.cleanup, "sup-123")

        for argv in (
            ["accounts", "--dry-run", "--verify"],
            ["accounts", "--verify", "--cleanup", "acc-123"],
            ["support-tickets", "--dry-run", "--verify"],
            ["support-tickets", "--verify", "--cleanup", "sup-123"],
        ):
            with self.subTest(argv=argv):
                with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                    parser.parse_args(argv)

    def _assert_dispatch_paths(self, module, command, cleanup_id):
        url = "postgresql://u:p@localhost:5432/schoolers"
        school = module.SCHOOL_NAME

        with patch.object(run_mod, "database_url", return_value=url), \
             patch.object(run_mod, "guard_local") as guard, \
             patch.object(module, "run") as seed_run, \
             patch.object(module, "verify", return_value=True) as verify, \
             patch.object(module, "cleanup") as cleanup:
            command(SimpleNamespace(cleanup=None, verify=False, dry_run=True, school=school))
            guard.assert_called_once_with(url)
            seed_run.assert_called_once_with(
                dry_run=True, school_name=school, database_url=url
            )
            verify.assert_not_called()
            cleanup.assert_not_called()

        with patch.object(run_mod, "database_url", return_value=url), \
             patch.object(run_mod, "guard_local") as guard, \
             patch.object(module, "run") as seed_run, \
             patch.object(module, "verify", return_value=True) as verify, \
             patch.object(module, "cleanup") as cleanup:
            command(SimpleNamespace(cleanup=None, verify=True, dry_run=False, school=school))
            guard.assert_called_once_with(url)
            verify.assert_called_once_with(database_url=url, school_name=school)
            seed_run.assert_not_called()
            cleanup.assert_not_called()

        with patch.object(run_mod, "database_url", return_value=url), \
             patch.object(run_mod, "guard_local"), \
             patch.object(module, "run") as seed_run, \
             patch.object(module, "verify", return_value=False), \
             patch.object(module, "cleanup"):
            with self.assertRaises(SystemExit) as ctx:
                command(SimpleNamespace(cleanup=None, verify=True, dry_run=False, school=school))
            self.assertEqual(ctx.exception.code, 1)
            seed_run.assert_not_called()

        with patch.object(run_mod, "database_url", return_value=url), \
             patch.object(run_mod, "guard_local") as guard, \
             patch.object(module, "run") as seed_run, \
             patch.object(module, "verify") as verify, \
             patch.object(module, "cleanup") as cleanup:
            command(SimpleNamespace(cleanup=cleanup_id, verify=False, dry_run=False, school=school))
            guard.assert_called_once_with(url)
            cleanup.assert_called_once_with(cleanup_id, database_url=url)
            seed_run.assert_not_called()
            verify.assert_not_called()

    def test_accounts_command_dispatch(self):
        self._assert_dispatch_paths(accounts, run_mod.cmd_accounts, "acc-20261220-abc")

    def test_support_command_dispatch(self):
        self._assert_dispatch_paths(
            support_tickets, run_mod.cmd_support_tickets, "sup-20261220-abc"
        )

    def test_main_dispatches_accounts_dry_run_through_parser(self):
        url = "postgresql://u:p@localhost:5432/schoolers"
        with patch.object(run_mod, "database_url", return_value=url), \
             patch.object(run_mod, "guard_local") as guard, \
             patch.object(accounts, "run") as seed_run:
            run_mod.main(["accounts", "--dry-run"])
            guard.assert_called_once_with(url)
            seed_run.assert_called_once_with(
                dry_run=True,
                school_name="Teresa convent School",
                database_url=url,
            )


class FixtureHelperTests(unittest.TestCase):
    def test_period_time_parser_supports_12_and_24_hour_formats(self):
        expected = (dt.time(8, 0), dt.time(8, 45))
        for module in (timetable, timetable_teresa):
            with self.subTest(module=module.__name__):
                self.assertEqual(module._parse_period_time("08:00 AM - 08:45 AM"), expected)
                self.assertEqual(module._parse_period_time("8:00 AM - 8:45 AM"), expected)
                self.assertEqual(
                    module._parse_period_time("14:30 - 15:15"),
                    (dt.time(14, 30), dt.time(15, 15)),
                )
                with self.assertRaises(ValueError):
                    module._parse_period_time("08:00 AM")
                with self.assertRaises(ValueError):
                    module._parse_period_time("not-a-time")

        self.assertEqual(timetable_teresa.SCHOOL_NAME, exams_teresa.SCHOOL_NAME)
        self.assertEqual(timetable_teresa.YEAR_NAME, exams_teresa.YEAR_NAME)
        self.assertEqual(timetable_teresa.SUBJECTS, exams_teresa.TERESA_SUBJECTS)

    def test_attendance_working_days_and_grade_helpers(self):
        days = attendance_marks._working_days(dt.date(2026, 10, 1), dt.date(2026, 10, 10))
        self.assertEqual(
            days,
            [dt.date(2026, 10, day) for day in (1, 5, 6, 7, 8, 9)],
        )
        self.assertTrue(all(day.weekday() < 5 for day in days))
        self.assertTrue(all(day not in attendance_marks.HOLIDAY_DATES for day in days))

        self.assertEqual(attendance_marks.grade_number("Class 10A"), 10)
        self.assertEqual(attendance_marks.grade_number("Class 1B"), 1)
        with self.assertRaises(ValueError):
            attendance_marks.grade_number("Grade 5")

        self.assertEqual(attendance_marks.class_teacher_staff_for("Class 1B"), 45)
        self.assertEqual(attendance_marks.class_teacher_staff_for("Class 3A"), 37)
        self.assertEqual(attendance_marks.class_teacher_staff_for("Class 10A"), 44)

    def test_attendance_synthetic_students_and_status_hash(self):
        self.assertEqual(attendance_marks.synthetic_admission_no(1), "TCSS26-001")
        self.assertEqual(attendance_marks.synthetic_admission_no(180), "TCSS26-180")
        specs = attendance_marks.synthetic_student_specs()
        self.assertEqual(len(specs), attendance_marks.SYNTHETIC_COUNT)
        self.assertEqual(len({spec["admission_no"] for spec in specs}), len(specs))
        self.assertEqual(specs[0]["admission_no"], "TCSS26-001")
        self.assertEqual(specs[0]["class_name"], "Class 1A")
        self.assertEqual(specs[-1]["admission_no"], "TCSS26-180")
        self.assertEqual(specs[-1]["class_name"], "Class 1B")
        class_counts = Counter(spec["class_name"] for spec in specs)
        for class_name in attendance_marks.CLASS_NAMES_A:
            self.assertEqual(class_counts[class_name], 15)
        self.assertEqual(class_counts["Class 1B"], 30)
        self.assertTrue(all(spec["gender"] in ("Male", "Female") for spec in specs))
        self.assertTrue(all(spec["date_of_birth"].year < 2026 for spec in specs))

        on_date = dt.date(2026, 10, 1)
        first = attendance_marks.student_status_hash(1, on_date)
        self.assertIsInstance(first, bool)
        self.assertEqual(first, attendance_marks.student_status_hash(1, on_date))
        absent = [
            attendance_marks.student_status_hash(student_id, on_date)
            for student_id in range(1, 1001)
        ]
        self.assertGreater(sum(absent), 50)
        self.assertLess(sum(absent), 180)

    def test_attendance_plan_is_deterministic_and_marks_current_draft_day(self):
        plan = attendance_marks.attendance_plan()
        self.assertEqual(plan, attendance_marks.attendance_plan())
        self.assertEqual(
            sum(1 for row in plan if row["year"] == "2024-25"),
            544,
        )
        self.assertEqual(
            sum(1 for row in plan if row["year"] == "2025-26"),
            594,
        )
        current = [row for row in plan if row["year"] == attendance_marks.YEAR_NAME_CURRENT]
        self.assertTrue(current)
        self.assertEqual(
            {row["class_name"] for row in current},
            set(attendance_marks.CLASS_NAMES_A + ["Class 1B"]),
        )
        drafts = [row for row in current if row["mode"] == "draft"]
        self.assertEqual(len(drafts), 11)
        self.assertEqual(
            {row["class_name"] for row in drafts},
            set(attendance_marks.CLASS_NAMES_A + ["Class 1B"]),
        )
        last_day = max(row["date"] for row in current)
        self.assertTrue(all(row["date"] == last_day for row in drafts))
        self.assertTrue(
            all(
                row["partial"]
                == (
                    attendance_marks.CURRENT_DRAFT_FRACTION_NUM,
                    attendance_marks.CURRENT_DRAFT_FRACTION_DEN,
                )
                for row in drafts
            )
        )
        self.assertTrue(
            all(row["partial"] is None for row in plan if row["mode"] == "submitted")
        )

    def test_transport_time_and_operating_day_helpers(self):
        day = dt.date(2026, 6, 18)
        self.assertEqual(
            transport_trips._parse_stop_time("07:30", day),
            dt.datetime(2026, 6, 18, 7, 30),
        )
        self.assertEqual(
            transport_trips._parse_stop_time("7:30 AM", day),
            dt.datetime(2026, 6, 18, 7, 30),
        )
        self.assertEqual(
            transport_trips._parse_stop_time("07:30:15", day),
            dt.datetime(2026, 6, 18, 7, 30, 15),
        )
        with self.assertRaises(ValueError):
            transport_trips._parse_stop_time("not-a-time", day)

        days = transport_trips._operating_days(set())
        self.assertEqual(len(days), 132)
        self.assertEqual(days[0], transport_trips.START_DATE)
        self.assertEqual(days[-1], transport_trips.END_DATE)
        self.assertTrue(all(day.weekday() < 5 for day in days))
        without_first = transport_trips._operating_days({days[0]})
        self.assertEqual(len(without_first), len(days) - 1)
        self.assertNotIn(days[0], without_first)

    def test_transport_hash_rng_and_student_activity_time(self):
        self.assertEqual(
            transport_trips._hash_int("trip", 1),
            transport_trips._hash_int("trip", 1),
        )
        self.assertNotEqual(
            transport_trips._hash_int("trip", 1),
            transport_trips._hash_int("trip", 2),
        )
        self.assertEqual(
            transport_trips._trip_rng("trip", 1).random(),
            transport_trips._trip_rng("trip", 1).random(),
        )
        self.assertNotEqual(
            transport_trips._trip_rng("trip", 1).random(),
            transport_trips._trip_rng("trip", 2).random(),
        )

        arrived = dt.datetime(2026, 6, 18, 7, 0)
        completed = dt.datetime(2026, 6, 18, 8, 0)
        times = [
            transport_trips._student_activity_time(arrived, completed, position, 4)
            for position in range(4)
        ]
        self.assertEqual(times, sorted(times))
        self.assertTrue(all(arrived < moment < completed for moment in times))
        self.assertEqual(
            times[0],
            arrived + dt.timedelta(seconds=(completed - arrived).total_seconds() // 5),
        )

    def test_holiday_specs_and_plan_grouping(self):
        days = holidays._expand_specs()
        self.assertEqual(len(days), 100)
        dates = [day["holiday_date"] for day in days]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(len(dates), len(set(dates)))
        self.assertTrue(all(holidays.DATE_START <= day <= holidays.DATE_END for day in dates))
        self.assertTrue(all(day["description"] == holidays.SEED_DESCRIPTION for day in days))
        self.assertTrue(all(day["category"] in holidays.HOLIDAY_CATEGORIES for day in days))

        plan = holidays._plan({})
        self.assertEqual(len(plan["planned_days"]), 100)
        self.assertEqual(len(plan["new_days"]), 100)
        self.assertEqual(len(plan["runs"]), 31)
        self.assertEqual(plan["already_seeded"], [])
        self.assertEqual(plan["skipped_existing"], [])
        winter = [run for run in plan["runs"] if run["occasion"] == "Winter Break"]
        self.assertEqual(len(winter), 2)
        first = winter[0]
        self.assertEqual(
            (first["start"], first["end"], len(first["days"])),
            (dt.date(2026, 12, 26), dt.date(2027, 1, 2), 8),
        )
        for run in plan["runs"]:
            self.assertEqual(run["days"][0]["holiday_date"], run["start"])
            self.assertEqual(run["days"][-1]["holiday_date"], run["end"])
            self.assertEqual(
                len(run["days"]), (run["end"] - run["start"]).days + 1
            )

    def test_holiday_plan_respects_existing_and_seeded_rows(self):
        planned = holidays._expand_specs()
        first, second, third = planned[0], planned[1], planned[2]
        seeded_row = SimpleNamespace(
            holiday_id=1,
            occasion=first["occasion"],
            category=first["category"],
            description=holidays.SEED_DESCRIPTION,
        )
        conflict_row = SimpleNamespace(
            holiday_id=2,
            occasion="Existing Holiday",
            category="festival",
            description="Existing description",
        )
        differing_seed_row = SimpleNamespace(
            holiday_id=3,
            occasion="Different Occasion",
            category=third["category"],
            description=holidays.SEED_DESCRIPTION,
        )
        plan = holidays._plan(
            {
                first["holiday_date"]: seeded_row,
                second["holiday_date"]: conflict_row,
                third["holiday_date"]: differing_seed_row,
            }
        )
        self.assertEqual(len(plan["already_seeded"]), 1)
        self.assertEqual(plan["already_seeded"][0]["holiday_id"], 1)
        self.assertEqual(len(plan["skipped_existing"]), 2)
        reasons = {row["existing_holiday_id"]: row["reason"] for row in plan["skipped_existing"]}
        self.assertEqual(reasons[2], "date already has a non-seed holiday")
        self.assertEqual(reasons[3], "existing seeded row differs")
        self.assertEqual(len(plan["new_days"]), 97)
        new_dates = {row["holiday_date"] for row in plan["new_days"]}
        for row in (first, second, third):
            self.assertNotIn(row["holiday_date"], new_dates)

    def test_leave_month_bounds_fridays_and_deterministic_helpers(self):
        self.assertEqual(
            leave_management._month_bounds("2026-06"),
            (dt.date(2026, 6, 19), dt.date(2026, 6, 30)),
        )
        self.assertEqual(
            leave_management._month_bounds("2026-08"),
            (dt.date(2026, 8, 1), dt.date(2026, 8, 31)),
        )
        self.assertEqual(
            leave_management._month_bounds("2026-12"),
            (dt.date(2026, 12, 1), dt.date(2026, 12, 19)),
        )
        self.assertEqual(
            leave_management._friday_dates(dt.date(2026, 6, 19), dt.date(2026, 7, 5)),
            [dt.date(2026, 6, 19), dt.date(2026, 6, 26), dt.date(2026, 7, 3)],
        )

        values = [1, 2, 3, 4, 5, 6]
        shuffled = leave_management._shuffle_det(values, "salt")
        self.assertEqual(shuffled, leave_management._shuffle_det(values, "salt"))
        self.assertEqual(sorted(shuffled), sorted(values))
        self.assertEqual(values, [1, 2, 3, 4, 5, 6])

        options = [("a", 1), ("b", 3)]
        self.assertEqual(leave_management._weighted_choice(options, 0), "a")
        self.assertEqual(leave_management._weighted_choice(options, 1), "b")
        self.assertEqual(leave_management._weighted_choice(options, 4), "a")
        picks = [leave_management._weighted_choice(options, h) for h in range(100)]
        self.assertIn("a", picks)
        self.assertIn("b", picks)

    def test_leave_natural_key_covers_students_and_staff(self):
        self.assertEqual(
            leave_management._natural_key(
                requester_type="student",
                staff_id=None,
                student_id=7,
                from_date=dt.date(2026, 6, 19),
                to_date="2026-06-20",
                leave_type=None,
                reason="Fever",
            ),
            "student|student:7|2026-06-19|2026-06-20||Fever",
        )
        self.assertEqual(
            leave_management._natural_key(
                requester_type="staff",
                staff_id=42,
                student_id=None,
                from_date=dt.date(2026, 6, 19),
                to_date=dt.date(2026, 6, 19),
                leave_type="Casual Leave",
                reason=None,
            ),
            "staff|staff:42|2026-06-19|2026-06-19|Casual Leave|",
        )

    def test_notification_variety_bucket_and_timestamp_helpers(self):
        for notification_id in (1, 2, 3, 100):
            value = notification_variety._pick_bucket(notification_id, "read", 1, 4)
            self.assertIs(value, notification_variety._pick_bucket(notification_id, "read", 1, 4))
        self.assertFalse(notification_variety._pick_bucket(1, "x", 0, 10))
        self.assertTrue(notification_variety._pick_bucket(1, "x", 10, 10))
        picks = [
            notification_variety._pick_bucket(notification_id, "read", 1, 4)
            for notification_id in range(1, 201)
        ]
        self.assertGreater(sum(picks), 20)
        self.assertLess(sum(picks), 90)

        self.assertIsNone(notification_variety._parse_ts(None))
        naive = dt.datetime(2026, 12, 19, 10, 30)
        self.assertEqual(notification_variety._parse_ts(naive), naive)
        aware = dt.datetime(
            2026, 12, 19, 10, 30, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))
        )
        self.assertEqual(notification_variety._parse_ts(aware), naive)
        self.assertEqual(
            notification_variety._parse_ts("2026-12-19T10:30:00"),
            naive,
        )
        self.assertIsNone(notification_variety._fmt_ts(None))
        self.assertEqual(
            notification_variety._fmt_ts(naive),
            "2026-12-19 10:30:00",
        )
        self.assertEqual(notification_variety.ANCHOR_DATE, dt.date(2026, 12, 19))
        self.assertEqual(
            notification_variety._anchor_start(),
            dt.datetime(2026, 12, 19, 0, 0, 0),
        )
        self.assertEqual(
            notification_variety._anchor_end(),
            dt.datetime(2026, 12, 19, 23, 59, 59, 999999),
        )

    def test_broadcast_month_scopes_messages_and_timestamps(self):
        self.assertEqual(
            broadcast._month_bounds(2026, 12),
            (dt.date(2026, 12, 1), dt.date(2026, 12, 31)),
        )
        self.assertEqual(
            broadcast._month_bounds(2028, 2),
            (dt.date(2028, 2, 1), dt.date(2028, 2, 29)),
        )
        for role in ("admin", "subadmin", "staff"):
            self.assertEqual(
                broadcast._allowed_scopes(role),
                ("school", "class", "route", "pilot"),
            )
        self.assertEqual(broadcast._allowed_scopes("teacher"), ("school", "class"))
        for role in ("master", "pilot", "parent", "unknown"):
            self.assertEqual(broadcast._allowed_scopes(role), ("school", "route"))

        message = broadcast._message_for("general", "salt", 3)
        self.assertEqual(message, broadcast._message_for("general", "salt", 3))
        self.assertIn(message, broadcast.MESSAGES_BY_CATEGORY["general"])
        self.assertIn(
            broadcast._message_for("unknown", "salt", 3),
            broadcast.MESSAGES_BY_CATEGORY["general"],
        )
        for category, pool in broadcast.MESSAGES_BY_CATEGORY.items():
            self.assertIn(broadcast._message_for(category, "x", 0), pool)

        weighted = [("a", 1), ("b", 3)]
        self.assertEqual(
            broadcast._weighted_choice(weighted, 1, "salt"),
            broadcast._weighted_choice(weighted, 1, "salt"),
        )
        self.assertIn(broadcast._weighted_choice(weighted, 1, "salt"), {"a", "b"})
        self.assertIn(broadcast._weighted_choice(("a", "b"), 1, "salt"), {"a", "b"})

        for h in range(10):
            ts = broadcast._historical_ts(h, 10)
            self.assertEqual(ts, broadcast._historical_ts(h, 10))
            self.assertGreaterEqual(ts, broadcast.HIST_START_TS)
            self.assertLess(ts, broadcast.HIST_START_TS + dt.timedelta(days=10, hours=10))
            advance = broadcast._advance_ts(h)
            self.assertEqual(advance, broadcast._advance_ts(h))
            self.assertGreaterEqual(advance.date(), broadcast.ADVANCE_START)
            self.assertLessEqual(advance.date(), broadcast.ADVANCE_END)
            self.assertGreaterEqual(advance.hour, 9)
            self.assertLessEqual(advance.hour, 16)

    def test_school_notifications_dry_run_does_not_write(self):
        self.assertEqual(len(school_notifications.NOTIFICATIONS), 13)
        for ntype, message, days_ago in school_notifications.NOTIFICATIONS:
            self.assertTrue(ntype)
            self.assertTrue(message)
            self.assertLess(days_ago, 0)

        engine = MagicMock()
        with patch.object(
            school_notifications, "make_engine", return_value=engine
        ) as make_engine, redirect_stdout(StringIO()) as output:
            school_notifications.run(
                dry_run=True,
                database_url="postgresql://u:p@localhost:5432/schoolers",
            )
        make_engine.assert_called_once_with("postgresql://u:p@localhost:5432/schoolers")
        engine.begin.assert_not_called()
        self.assertIn("13 school notifications", output.getvalue())

    def test_school_notification_cleanup_requires_run_manifest(self):
        with self.assertRaisesRegex(SystemExit, "run_id is required"):
            school_notifications.cleanup(database_url="postgresql://u:p@localhost/db")

    def test_manifest_writers_do_not_replace_existing_ownership(self):
        for writer in (accounts._write_manifest, support_tickets._write_manifest):
            with self.subTest(writer=writer.__module__), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "owned.json"
                writer(path, {"created": [1]})
                with self.assertRaises(FileExistsError):
                    writer(path, {"created": []})

    def test_cleanup_manifest_updates_replace_existing_manifest(self):
        for writer in (accounts._update_manifest, support_tickets._update_manifest):
            with self.subTest(writer=writer.__module__), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "owned.json"
                path.write_text('{"cleaned": false}')
                writer(path, {"cleaned": True})
                self.assertEqual(path.read_text(), '{\n  "cleaned": true\n}')

    def test_account_verification_normalizes_manifest_school_keys(self):
        baseline = accounts._normalize_baseline(
            {"salaries": {"1": 3}, "fees": {"2": 7}}
        )
        self.assertEqual(baseline["salaries"][1], 3)
        self.assertEqual(baseline["fees"][2], 7)

    def test_attendance_manifest_tracks_only_ids_created_in_current_run(self):
        current = {"attendance": [1, 2, 3], "class_subjects": [[4, 8], [4, 9]]}
        baseline = {"attendance": [1, 2], "class_subjects": [[4, 8]]}
        self.assertEqual(
            attendance_marks._new_owned_ids(current, baseline),
            {"attendance": [3], "class_subjects": [[4, 9]]},
        )

    def test_transport_live_scenario_check_requires_applied_scenario(self):
        self.assertFalse(transport_trips._live_scenario_applied({"applied": False}))
        self.assertTrue(transport_trips._live_scenario_applied({"applied": True}))

    def test_exam_afternoon_sessions_use_24_hour_time(self):
        self.assertEqual(exams_teresa.SESSION_START_AFTERNOON.hour, 13)
        self.assertEqual(exams_teresa.SESSION_END_AFTERNOON.hour, 16)

    def test_exam_dry_run_rolls_back_prerequisite_offerings(self):
        db = MagicMock()
        db.__enter__.return_value = db
        school = SimpleNamespace(school_id=4, name=exams_teresa.SCHOOL_NAME)
        session_factory = MagicMock(return_value=db)
        with (
            patch("seed.db.make_engine"),
            patch.object(exams_teresa, "sessionmaker", return_value=session_factory),
            patch.object(
                exams_teresa,
                "_get_or_create_school_world",
                return_value=(school, {}, {}, {}, 1),
            ),
            redirect_stdout(StringIO()),
        ):
            result = exams_teresa.run(dry_run=True, database_url="postgresql://test/db")
        self.assertTrue(result["dry_run"])
        db.rollback.assert_called_once_with()
        db.commit.assert_not_called()

    def test_baseline_timetable_uses_numeric_grade_names(self):
        self.assertEqual(
            timetable.CLASS_SUBJECT_ORDER.keys(),
            {"Grade 1", "Grade 2", "Grade 3", "Grade 4", "Grade 5", "Grade 6"},
        )

    def test_exams_teresa_constants_are_consistent(self):
        self.assertEqual(exams_teresa.SCHOOL_NAME, "Teresa convent School")
        self.assertEqual(exams_teresa.YEAR_NAME, "2026-27")
        self.assertEqual(
            exams_teresa.TERESA_CLASSES,
            [f"Class {number}A" for number in range(1, 11)],
        )
        self.assertTrue(set(exams_teresa.CORE_SUBJECTS) <= set(exams_teresa.TERESA_SUBJECTS))
        self.assertEqual(exams_teresa.SESSION_MAX, 100)

        term1 = exams_teresa.PERIOD_TERM1
        term2 = exams_teresa.PERIOD_TERM2
        self.assertEqual(term1[0], "Term 1")
        self.assertEqual(term2[0], "Term 2")
        self.assertFalse(term1[3])
        self.assertTrue(term2[3])
        self.assertLessEqual(term1[1], term1[2])
        self.assertLess(term1[2], term2[1])
        self.assertLessEqual(term2[1], term2[2])
        self.assertGreaterEqual(term1[1], exams_teresa.YEAR_START)
        self.assertLessEqual(term2[2], exams_teresa.YEAR_END)

        self.assertEqual(exams_teresa.SCALE_NAME, "Alpha")
        levels = exams_teresa.SCALE_LEVELS
        self.assertGreaterEqual(len(levels), 2)
        self.assertEqual([level[1] for level in levels], sorted(level[1] for level in levels))
        for _, _, low, high in levels:
            self.assertLessEqual(low, high)
        for previous, current in zip(levels, levels[1:]):
            self.assertLess(current[3], previous[2])


if __name__ == "__main__":
    unittest.main()
