"""PostgreSQL regression tests for the barter migration backfills.

The rest of the suite uses in-memory SQLite, which silently accepts values
that ``NUMERIC(12, 2)`` rejects and has no partial-index DDL. These tests run
the exact statements from the shipped migration files against a throwaway
schema so the two edge cases CodeRabbit found are verified on Postgres.

Skipped when psql or a local Postgres instance is unavailable.
"""
import os
import shutil
import subprocess
import unittest
import uuid
from pathlib import Path

from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
EXPLICIT_DATABASE = "SCHOOLERS_TEST_DATABASE_URL" in os.environ
DSN = os.environ.get(
    "SCHOOLERS_TEST_DATABASE_URL",
    "postgresql://ravi:ravi@localhost:5432/schoolersdb",
)
PSQL = shutil.which("psql") or "psql"
PG_ENV_KEYS = ("sslmode", "sslrootcert", "sslcert", "sslkey", "options")
# libpq does not derive these variable names from the DSN parameter names.
PG_ENV_OVERRIDES = {
    "dbname": "PGDATABASE",
    "application_name": "PGAPPNAME",
    "channel_binding": "PGCHANNELBINDING",
    "target_session_attrs": "PGTARGETSESSIONATTRS",
}


def _pg_env_name(key: str) -> str:
    return PG_ENV_OVERRIDES.get(key, f"PG{key.upper()}")


def _psql_env(dsn: str = DSN) -> dict[str, str]:
    """Pass connection settings through the environment, never argv/stderr."""
    url = make_url(dsn)
    query = dict(url.query)
    env = os.environ.copy()
    values = {
        "host": query.get("host") or url.host,
        "port": query.get("port") or url.port,
        "user": query.get("user") or url.username,
        "password": query.get("password") or url.password,
        "dbname": query.get("dbname") or url.database,
    }
    for key, value in values.items():
        if value is not None:
            env[_pg_env_name(key)] = str(value)
    for key in (*PG_ENV_KEYS, *PG_ENV_OVERRIDES):
        if key != "dbname" and key in query:
            env[_pg_env_name(key)] = str(query[key])
    return env


def _psql_command(*args: str) -> list[str]:
    # -X ignores .psqlrc so exact stdout assertions are reproducible.
    return [PSQL, "-X", *args]


def _statement(sql: str, marker: str) -> str:
    """Return one complete statement starting at ``marker``."""
    start = sql.index(marker)
    end = sql.index(";", start) + 1
    return sql[start:end]


def _price_backfill(sql: str) -> str:
    """The legacy price CTE/UPDATE, taken verbatim from a migration file."""
    return _statement(sql, "WITH cleaned_prices AS (")


def _request_cleanup(sql: str) -> str:
    """The duplicate-request UPDATE, taken verbatim from a migration file."""
    return _statement(sql, "UPDATE schoolers.barter_requests AS duplicate")


def _active_index(sql: str) -> str:
    return _statement(sql, "CREATE UNIQUE INDEX IF NOT EXISTS idx_barter_requests_one_active")


class BarterPostgresMigrationTests(unittest.TestCase):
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
                _psql_command("-At", "-c", "SELECT 1"),
                env=_psql_env(), capture_output=True, text=True,
                timeout=10, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            if EXPLICIT_DATABASE:
                raise AssertionError(
                    f"SCHOOLERS_TEST_DATABASE_URL is set but psql timed out after {exc.timeout}s"
                ) from None
            raise unittest.SkipTest("local Postgres is not reachable") from None
        if probe.returncode != 0:
            if EXPLICIT_DATABASE:
                # Do not surface psql's stderr: it may describe the selected
                # database, while the URL itself must never be printed.
                raise AssertionError(
                    "SCHOOLERS_TEST_DATABASE_URL is set but the database is not reachable"
                ) from None
            raise unittest.SkipTest("local Postgres is not reachable")
        cls.schema = "barter_mig_" + uuid.uuid4().hex[:8]
        cls._run(f"CREATE SCHEMA {cls.schema}")
        # Cleanup must run even if one of the fixture statements below fails.
        cls.addClassCleanup(cls._drop_schema)
        cls._run(f"""
            CREATE TABLE {cls.schema}.barter_listings (
                listing_id SERIAL PRIMARY KEY,
                price VARCHAR(60),
                price_amount NUMERIC(12, 2)
            );
            CREATE TABLE {cls.schema}.barter_requests (
                request_id SERIAL PRIMARY KEY,
                school_id INTEGER,
                listing_id INTEGER,
                requester_user_id INTEGER,
                status VARCHAR(12),
                updated_at TIMESTAMP
            );
        """)

    @classmethod
    def _drop_schema(cls):
        cls._run(f"DROP SCHEMA IF EXISTS {cls.schema} CASCADE")

    @classmethod
    def _run(cls, sql: str) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(
                _psql_command("-v", "ON_ERROR_STOP=1", "-At", "-F", "|", "-c", sql),
                env=_psql_env(), capture_output=True, text=True,
                timeout=30, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            # Never print the DSN: it can contain credentials.
            raise AssertionError(f"psql timed out after {exc.timeout}s") from None
        if result.returncode != 0:
            raise AssertionError(f"psql failed with exit code {result.returncode}")
        return result

    def setUp(self):
        self.migrations = {
            path: (ROOT / path).read_text(encoding="utf-8")
            for path in ("db-migration-parent-barter.sql", "db-migrations.sql")
        }

    def _reset(self):
        self._run(
            f"TRUNCATE {self.schema}.barter_listings, {self.schema}.barter_requests "
            "RESTART IDENTITY"
        )
        self._run(f"DROP INDEX IF EXISTS {self.schema}.idx_barter_requests_one_active")

    def _local(self, statement: str) -> str:
        return statement.replace("schoolers.", f"{self.schema}.")

    def test_out_of_range_legacy_price_is_left_unset(self):
        for path, migration in self.migrations.items():
            with self.subTest(migration=path):
                self._reset()
                self._run(f"""
                    INSERT INTO {self.schema}.barter_listings (listing_id, price) VALUES
                        (1, 'Free'),
                        (2, 'Rs. 1,200.00'),
                        (3, '10000000000'),
                        (4, '9999999999.99'),
                        (5, '.1200.00');
                """)
                self._run(self._local(_price_backfill(migration)))
                rows = self._run(f"""
                    SELECT listing_id || '|' || COALESCE(price_amount::text, 'NULL')
                      FROM {self.schema}.barter_listings
                     ORDER BY listing_id;
                """).stdout.strip().splitlines()
                self.assertEqual(rows, [
                    "1|NULL", "2|1200.00", "3|NULL", "4|9999999999.99", "5|NULL",
                ])

    def test_accepted_request_wins_over_higher_id_duplicate(self):
        for path, migration in self.migrations.items():
            with self.subTest(migration=path):
                self._reset()
                self._run(f"""
                    INSERT INTO {self.schema}.barter_requests
                        (request_id, school_id, listing_id, requester_user_id, status)
                    VALUES
                        (10, 1, 1, 5, 'accepted'),
                        (11, 1, 1, 5, 'pending'),
                        (12, 1, 1, 5, 'countered'),
                        (20, 1, 2, 6, 'pending'),
                        (21, 1, 2, 6, 'countered');
                """)
                self._run(self._local(_request_cleanup(migration)))
                rows = self._run(f"""
                    SELECT request_id || '|' || status
                      FROM {self.schema}.barter_requests
                     ORDER BY request_id;
                """).stdout.strip().splitlines()
                self.assertEqual(rows, [
                    "10|accepted", "11|rejected", "12|rejected",
                    "20|rejected", "21|countered",
                ])
                # The cleanup must leave a state the unique index can accept.
                self._run(self._local(_active_index(migration)))


class PsqlEnvTests(unittest.TestCase):
    def test_dsn_parameters_use_libpq_environment_names(self):
        env = _psql_env(
            "postgresql://user:secret@localhost:5432/mydb"
            "?application_name=barter_tests&channel_binding=prefer"
            "&target_session_attrs=read-write&sslmode=disable"
        )
        self.assertEqual(env["PGDATABASE"], "mydb")
        self.assertEqual(env["PGAPPNAME"], "barter_tests")
        self.assertEqual(env["PGCHANNELBINDING"], "prefer")
        self.assertEqual(env["PGTARGETSESSIONATTRS"], "read-write")
        self.assertEqual(env["PGSSLMODE"], "disable")
        self.assertEqual(env["PGPASSWORD"], "secret")
        self.assertNotIn("PGDBNAME", env)


if __name__ == "__main__":
    unittest.main()
