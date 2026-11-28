"""Two-session PostgreSQL tests for barter inquiry locking.

SQLite ignores ``SELECT ... FOR UPDATE``, so the sequential tests in
``test_barter.py`` cannot catch the deadlock described in PR #97 review: two
parents replying to two shared threads used to lock their target thread before
locking every recent thread for the rate check. These tests run the real
repository functions on two independent PostgreSQL sessions.
"""
import os
import shutil
import threading
import time
import unittest
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import patch

from common.exceptions import AppError

from sqlalchemy import create_engine, make_url, text
from sqlalchemy.orm import sessionmaker

from common.dependencies import CurrentUser
from common.models import (
    Base, BarterInquiry, BarterListing, Parent, School, User,
)
import services.barter_service.repository as repo

TABLES = [
    "schools", "users", "parents", "barter_listings", "barter_inquiries",
]
SCHOOL_A = 1
NOW = datetime(2026, 11, 28, 10, 0, 0)
EXPLICIT_DATABASE = "SCHOOLERS_TEST_DATABASE_URL" in os.environ
DSN = os.environ.get(
    "SCHOOLERS_TEST_DATABASE_URL",
    "postgresql://ravi:ravi@localhost:5432/schoolersdb",
)


class BarterInquiryPostgresLockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("psql"):
            if EXPLICIT_DATABASE:
                raise AssertionError(
                    "SCHOOLERS_TEST_DATABASE_URL is set but psql is not installed"
                )
            raise unittest.SkipTest("psql is not installed")
        cls.schema = "barter_locks_" + uuid.uuid4().hex[:8]
        import psycopg2

        try:
            conn = psycopg2.connect(DSN, connect_timeout=3)
        except psycopg2.OperationalError:
            if EXPLICIT_DATABASE:
                raise AssertionError(
                    "SCHOOLERS_TEST_DATABASE_URL is set but the database is not reachable"
                ) from None
            raise unittest.SkipTest("local Postgres is not reachable")
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(f"CREATE SCHEMA {cls.schema}")
        finally:
            conn.close()
        # Register cleanup as soon as the schema exists so a later DDL failure
        # cannot leave the throwaway schema behind.
        cls.addClassCleanup(cls._drop_schema)

        url = make_url(DSN).set(query={"options": f"-csearch_path={cls.schema}"})
        cls.engine = create_engine(url)
        Base.metadata.create_all(
            cls.engine, tables=[Base.metadata.tables[name] for name in TABLES]
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    @classmethod
    def _drop_schema(cls):
        import psycopg2

        conn = psycopg2.connect(DSN, connect_timeout=3)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(f"DROP SCHEMA IF EXISTS {cls.schema} CASCADE")
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        self.db = self.Session()
        for name in TABLES:
            self.db.execute(Base.metadata.tables[name].delete())
        # Commit in stages: the school/user FKs form a cycle in the ORM, so a
        # single flush can insert the listing before its school row.
        self.db.add(School(
            school_id=SCHOOL_A, name="School A", address="A", pincode="1",
            city="City", state="State", primary_contact="111",
            primary_email="a@example.com", status="Active",
        ))
        self.db.commit()
        self.db.add_all([
            Parent(parent_id=100, school_id=SCHOOL_A, name="Parent A", phone="900", email="a@example.com"),
            Parent(parent_id=101, school_id=SCHOOL_A, name="Parent B", phone="901", email="b@example.com"),
            User(
                user_id=10, school_id=SCHOOL_A, role="parent", username="parenta",
                password_hash="x", linked_person_id=100, is_active=True,
            ),
            User(
                user_id=11, school_id=SCHOOL_A, role="parent", username="parentb",
                password_hash="x", linked_person_id=101, is_active=True,
            ),
        ])
        self.db.commit()
        self.db.add(BarterListing(
            listing_id=1, school_id=SCHOOL_A, seller_user_id=10,
            listed_by="Parent A", title="Maths textbook", price="₹200",
            price_amount=200, listing_type="sale", condition="good",
            status="active", is_active=True, created_at=NOW,
        ))
        self.db.commit()
        self.parent_a = CurrentUser(
            user_id=10, role="parent", school_id=SCHOOL_A, linked_person_id=100
        )
        self.parent_b = CurrentUser(
            user_id=11, role="parent", school_id=SCHOOL_A, linked_person_id=101
        )

    def tearDown(self):
        self.db.close()

    def _thread(self, inquiry_id, sender_id, recipient_id):
        # Use the same application clock as the rate check; a fixed timestamp
        # can fall outside the window by the time CI runs the test.
        timestamp = datetime.now(timezone.utc).replace(tzinfo=None)
        row = BarterInquiry(
            school_id=SCHOOL_A,
            listing_id=1,
            sender_user_id=sender_id,
            recipient_user_id=recipient_id,
            status="open",
            messages=[],
            created_at=timestamp,
            updated_at=timestamp,
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row.inquiry_id

    def _assert_blocked_by(self, first_pid, second_pid):
        """Confirm from a third session that Postgres blocked the second worker.

        A Python-level event only proves a worker reached the lock helper; it
        could still be paused before the database call. ``pg_blocking_pids``
        proves the second session is actually waiting on the first session's
        row lock before we release it.
        """
        import psycopg2

        conn = psycopg2.connect(DSN, connect_timeout=3)
        conn.autocommit = True
        deadline = time.monotonic() + 10
        try:
            with conn.cursor() as cur:
                while True:
                    cur.execute("SELECT pg_blocking_pids(%s)", (second_pid,))
                    blockers = cur.fetchone()[0] or []
                    if first_pid in blockers:
                        return
                    if time.monotonic() >= deadline:
                        self.fail(
                            f"session {second_pid} was not blocked by "
                            f"session {first_pid} (blockers: {blockers})"
                        )
                    time.sleep(0.02)
        finally:
            conn.close()

    def _run_concurrently(
        self, work, *, barrier=None, real_rate_limit=False,
        allowed_errors=(), lock_gate=None,
    ):
        """Run two one-shot repository calls on independent sessions.

        With ``lock_gate`` naming a repository lock helper, the first caller is
        paused after acquiring that lock until a third session confirms via
        ``pg_blocking_pids`` that the second caller is blocked on it. That makes
        serialization assertions deterministic instead of depending on thread
        scheduling.
        """
        errors = []
        results = []

        def target(call):
            session = self.Session()
            try:
                results.append(call(session))
            except Exception as exc:  # surfaced below with the full traceback
                errors.append(exc)
            finally:
                session.close()

        gates = []
        first_acquired = second_started = release_first = None
        if lock_gate:
            original_lock = getattr(repo, lock_gate)
            first_acquired = threading.Event()
            second_started = threading.Event()
            release_first = threading.Event()
            counter = {"value": 0}
            counter_lock = threading.Lock()
            role_pids = {}
            pid_ready = {1: threading.Event(), 2: threading.Event()}

            def gated(*args, **kwargs):
                with counter_lock:
                    counter["value"] += 1
                    role = counter["value"]
                # Identify the actual lock holders, not worker start order:
                # either worker can reach the helper first.
                db = args[0] if args else kwargs["db"]
                role_pids[role] = db.execute(
                    text("SELECT pg_backend_pid()")
                ).scalar()
                pid_ready[role].set()
                if role == 2:
                    second_started.set()
                value = original_lock(*args, **kwargs)
                if role == 1:
                    first_acquired.set()
                    if not release_first.wait(10):
                        raise AssertionError("first lock holder was never released")
                return value

            gates.append(patch.object(repo, lock_gate, gated))

        if barrier is not None:
            original = repo._check_inquiry_rate

            def checked(db, school_id, user_id):
                # Both sessions have locked their own sender and target thread
                # by this point. The old implementation then tried to lock
                # both threads here and deadlocked on PostgreSQL.
                barrier.wait(timeout=10)
                return original(db, school_id, user_id)

            gates.append(patch.object(repo, "_check_inquiry_rate", checked))
        elif not real_rate_limit:
            gates.append(patch.object(repo, "_check_inquiry_rate"))

        with ExitStack() as stack:
            for gate in gates:
                stack.enter_context(gate)
            threads = [
                threading.Thread(target=target, args=(call,)) for call in work
            ]
            for thread in threads:
                thread.start()
            if lock_gate:
                try:
                    self.assertTrue(first_acquired.wait(10), "first worker did not lock")
                    self.assertTrue(
                        all(pid_ready[role].wait(10) for role in (1, 2)),
                        "worker sessions did not start",
                    )
                    self.assertTrue(second_started.wait(10), "second worker did not start")
                    self._assert_blocked_by(role_pids[1], role_pids[2])
                finally:
                    # Always unblock the first worker, even if an assertion
                    # above fails, so the workers cannot hang at join().
                    release_first.set()
            for thread in threads:
                thread.join(timeout=30)
        self.assertFalse([t for t in threads if t.is_alive()], "worker session hung")
        unexpected = [
            exc for exc in errors if not isinstance(exc, tuple(allowed_errors))
        ]
        if unexpected:
            raise unexpected[0]
        return results, errors

    def _messages(self, inquiry_id):
        session = self.Session()
        try:
            row = session.query(BarterInquiry).filter_by(inquiry_id=inquiry_id).one()
            return list(row.messages or [])
        finally:
            session.close()

    def test_concurrent_replies_to_shared_threads_do_not_deadlock(self):
        first = self._thread(1, 10, 11)
        second = self._thread(2, 11, 10)
        barrier = threading.Barrier(2)

        self._run_concurrently(
            [
                lambda db: repo.reply_inquiry(
                    db, SCHOOL_A, self.parent_a, first, "From A"
                ),
                lambda db: repo.reply_inquiry(
                    db, SCHOOL_A, self.parent_b, second, "From B"
                ),
            ],
            barrier=barrier,
        )

        self.assertEqual(
            [m["body"] for m in self._messages(first)], ["From A"]
        )
        self.assertEqual(
            [m["body"] for m in self._messages(second)], ["From B"]
        )

    def test_concurrent_replies_to_one_thread_are_not_lost(self):
        inquiry_id = self._thread(1, 10, 11)
        self._run_concurrently(
            [
                lambda db: repo.reply_inquiry(
                    db, SCHOOL_A, self.parent_a, inquiry_id, "From A"
                ),
                lambda db: repo.reply_inquiry(
                    db, SCHOOL_A, self.parent_b, inquiry_id, "From B"
                ),
            ],
            lock_gate="_inquiry_row",
        )
        bodies = sorted(m["body"] for m in self._messages(inquiry_id))
        self.assertEqual(bodies, ["From A", "From B"])

    def test_same_sender_replies_are_serialized_by_the_sender_lock(self):
        first = self._thread(1, 10, 11)
        second = self._thread(2, 10, 11)
        timestamp = datetime.now(timezone.utc).replace(tzinfo=None)
        thread = self.db.query(BarterInquiry).filter_by(inquiry_id=first).one()
        thread.messages = [
            {
                "author_user_id": 10,
                "author_name": "You",
                "body": f"Seed {index}",
                "created_at": timestamp.isoformat(),
            }
            for index in range(repo.INQUIRY_RATE_LIMIT - 1)
        ]
        thread.updated_at = timestamp
        self.db.commit()

        results, errors = self._run_concurrently(
            [
                lambda db: repo.reply_inquiry(
                    db, SCHOOL_A, self.parent_a, first, "First"
                ),
                lambda db: repo.reply_inquiry(
                    db, SCHOOL_A, self.parent_a, second, "Second"
                ),
            ],
            real_rate_limit=True,
            allowed_errors=(AppError,),
            lock_gate="_lock_inquiry_sender",
        )

        # Only one reply can pass the real rate check. Without the sender lock
        # both would read four messages and append a fifth.
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIn("Too many messages", str(errors[0]))
        bodies = [m["body"] for m in self._messages(first)]
        bodies += [m["body"] for m in self._messages(second)]
        self.assertEqual(len(bodies), repo.INQUIRY_RATE_LIMIT)
        self.assertEqual(sum(body in ("First", "Second") for body in bodies), 1)


if __name__ == "__main__":
    unittest.main()
