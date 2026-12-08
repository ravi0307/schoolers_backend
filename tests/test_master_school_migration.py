import re
import sqlite3
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class MasterSchoolMigrationTests(unittest.TestCase):
    def test_legacy_backfill_preserves_disabled_feature_flags(self):
        migration = (ROOT / "db-migration-master-schools.sql").read_text(encoding="utf-8")
        match = re.search(
            r"UPDATE schoolers\.schools\s+SET\s+features_configured\s*=\s*true\s*;",
            migration,
            re.IGNORECASE,
        )
        self.assertIsNotNone(match, "migration must only mark legacy rows configured")

        connection = sqlite3.connect(":memory:")
        try:
            connection.execute(
                "CREATE TABLE schools (features_configured BOOLEAN, "
                "website_enabled BOOLEAN, route_enabled BOOLEAN, "
                "fees_enabled BOOLEAN, salary_enabled BOOLEAN)"
            )
            connection.execute(
                "INSERT INTO schools VALUES (false, false, false, false, false)"
            )
            connection.execute(match.group(0).replace("schoolers.", ""))
            self.assertEqual(
                connection.execute(
                    "SELECT features_configured, website_enabled, route_enabled, "
                    "fees_enabled, salary_enabled FROM schools"
                ).fetchone(),
                (1, 0, 0, 0, 0),
            )
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
