"""PostgreSQL regression tests for the trip snapshot backfill.

SQLite has no CTE-backed UPDATE ... FROM semantics to match here, so these
tests execute the exact statement from ``db-migrations.sql`` against a
throwaway schema. They cover the two cases Devin flagged: a student who moved
to another route after the trip, and a non-rider snapshot that already exists.

Skipped when psql or a local Postgres instance is unavailable.
"""
import os
import shutil
import subprocess
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPLICIT_DATABASE = "SCHOOLERS_TEST_DATABASE_URL" in os.environ
DSN = os.environ.get(
    "SCHOOLERS_TEST_DATABASE_URL",
    "postgresql://ravi:ravi@localhost:5432/schoolersdb",
)


def _statement(sql: str, marker: str) -> str:
    """Return one complete statement starting at ``marker``."""
    start = sql.index(marker)
    end = sql.index(";", start) + 1
    return sql[start:end]


def _snapshot_backfill(sql: str) -> str:
    return _statement(sql, "WITH trip_snapshot_backfill AS (")


class TripSnapshotPostgresMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("psql"):
            if EXPLICIT_DATABASE:
                raise AssertionError(
                    "SCHOOLERS_TEST_DATABASE_URL is set but psql is not installed"
                )
            raise unittest.SkipTest("psql is not installed")
        try:
            probe = subprocess.run(
                ["psql", DSN, "-At", "-c", "SELECT 1"],
                capture_output=True, text=True, timeout=10,
            )
        except subprocess.TimeoutExpired:
            if EXPLICIT_DATABASE:
                raise AssertionError(
                    "SCHOOLERS_TEST_DATABASE_URL is set but the database did not respond"
                ) from None
            raise unittest.SkipTest("local Postgres is not reachable")
        if probe.returncode != 0:
            if EXPLICIT_DATABASE:
                # Do not surface psql's stderr: it may describe the selected
                # database, while the URL itself must never be printed.
                raise AssertionError(
                    "SCHOOLERS_TEST_DATABASE_URL is set but the database is not reachable"
                ) from None
            raise unittest.SkipTest("local Postgres is not reachable")

        cls.schema = "trip_mig_" + uuid.uuid4().hex[:8]
        cls._run(f"CREATE SCHEMA {cls.schema}")
        cls.addClassCleanup(cls._drop_schema)
        cls._run(f"""
            CREATE TABLE {cls.schema}.trips (
                trip_id SERIAL PRIMARY KEY,
                route_id INTEGER NOT NULL,
                direction VARCHAR(10) NOT NULL
            );
            CREATE TABLE {cls.schema}.route_students (
                id SERIAL PRIMARY KEY,
                route_id INTEGER NOT NULL,
                student_id INTEGER NOT NULL,
                pickup_stop_id INTEGER,
                drop_stop_id INTEGER
            );
            CREATE TABLE {cls.schema}.route_stops (
                stop_id SERIAL PRIMARY KEY,
                route_id INTEGER NOT NULL,
                stop_type VARCHAR(10) NOT NULL,
                stop_time VARCHAR(15) NOT NULL
            );
            CREATE TABLE {cls.schema}.trip_students (
                trip_student_id SERIAL PRIMARY KEY,
                trip_id INTEGER NOT NULL,
                student_id INTEGER NOT NULL,
                is_rider BOOLEAN NOT NULL DEFAULT true,
                scheduled_stop_id INTEGER,
                scheduled_time VARCHAR(15)
            );
        """)

    @classmethod
    def _drop_schema(cls):
        cls._run(f"DROP SCHEMA IF EXISTS {cls.schema} CASCADE")

    @classmethod
    def _run(cls, sql: str) -> subprocess.CompletedProcess:
        result = subprocess.run(
            ["psql", DSN, "-v", "ON_ERROR_STOP=1", "-At", "-F", "|", "-c", sql],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise AssertionError(f"psql failed: {result.stderr.strip()}")
        return result

    def setUp(self):
        self.statement = self._local(_snapshot_backfill(
            (ROOT / "db-migrations.sql").read_text(encoding="utf-8")
        ))
        self._run(f"""
            TRUNCATE {self.schema}.trip_students, {self.schema}.route_students,
                     {self.schema}.route_stops, {self.schema}.trips
            RESTART IDENTITY;
        """)

    def _local(self, statement: str) -> str:
        return statement.replace("schoolers.", f"{self.schema}.")

    def _state(self, trip_student_id: int) -> tuple:
        output = self._run(f"""
            SELECT CASE WHEN is_rider THEN 'true' ELSE 'false' END,
                   COALESCE(scheduled_stop_id::text, 'NULL'),
                   COALESCE(scheduled_time, 'NULL')
              FROM {self.schema}.trip_students
             WHERE trip_student_id = {trip_student_id};
        """).stdout.strip()
        return tuple(output.split("|"))

    def test_route_switch_does_not_copy_the_new_routes_stop(self):
        self._run(f"""
            INSERT INTO {self.schema}.trips (trip_id, route_id, direction)
            VALUES (1, 1, 'pickup');
            INSERT INTO {self.schema}.route_stops
                (stop_id, route_id, stop_type, stop_time)
            VALUES (10, 1, 'pickup', '07:45'), (20, 2, 'pickup', '09:00');
            -- The student now rides route 2; trip 1 belongs to route 1.
            INSERT INTO {self.schema}.route_students
                (route_id, student_id, pickup_stop_id, drop_stop_id)
            VALUES (2, 100, 20, NULL);
            INSERT INTO {self.schema}.trip_students
                (trip_student_id, trip_id, student_id)
            VALUES (1, 1, 100);
        """)
        self._run(self.statement)
        self.assertEqual(self._state(1), ("false", "NULL", "NULL"))

    def test_opposite_leg_stop_is_not_used(self):
        self._run(f"""
            INSERT INTO {self.schema}.trips (trip_id, route_id, direction)
            VALUES (1, 1, 'pickup');
            INSERT INTO {self.schema}.route_stops
                (stop_id, route_id, stop_type, stop_time)
            VALUES (10, 1, 'pickup', '07:45'), (11, 1, 'drop', '16:00');
            -- Only the afternoon leg is assigned on this route.
            INSERT INTO {self.schema}.route_students
                (route_id, student_id, pickup_stop_id, drop_stop_id)
            VALUES (1, 100, NULL, 11);
            INSERT INTO {self.schema}.trip_students
                (trip_student_id, trip_id, student_id)
            VALUES (1, 1, 100);
        """)
        self._run(self.statement)
        self.assertEqual(self._state(1), ("false", "NULL", "NULL"))

    def test_existing_non_rider_snapshot_is_preserved(self):
        self._run(f"""
            INSERT INTO {self.schema}.trips (trip_id, route_id, direction)
            VALUES (1, 1, 'pickup');
            INSERT INTO {self.schema}.route_stops
                (stop_id, route_id, stop_type, stop_time)
            VALUES (10, 1, 'pickup', '07:45');
            -- A stop was added for future trips after this trip was created.
            INSERT INTO {self.schema}.route_students
                (route_id, student_id, pickup_stop_id, drop_stop_id)
            VALUES (1, 100, 10, NULL);
            INSERT INTO {self.schema}.trip_students
                (trip_student_id, trip_id, student_id, is_rider, scheduled_time)
            VALUES (1, 1, 100, false, NULL);
        """)
        self._run(self.statement)
        self.assertEqual(self._state(1), ("false", "NULL", "NULL"))

    def test_valid_legacy_rider_is_backfilled(self):
        self._run(f"""
            INSERT INTO {self.schema}.trips (trip_id, route_id, direction)
            VALUES (1, 1, 'drop');
            INSERT INTO {self.schema}.route_stops
                (stop_id, route_id, stop_type, stop_time)
            VALUES (11, 1, 'drop', '16:00');
            INSERT INTO {self.schema}.route_students
                (route_id, student_id, pickup_stop_id, drop_stop_id)
            VALUES (1, 100, NULL, 11);
            INSERT INTO {self.schema}.trip_students
                (trip_student_id, trip_id, student_id)
            VALUES (1, 1, 100);
        """)
        self._run(self.statement)
        self.assertEqual(self._state(1), ("true", "11", "16:00"))


if __name__ == "__main__":
    unittest.main()
