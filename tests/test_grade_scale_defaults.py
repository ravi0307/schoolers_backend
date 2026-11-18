"""Grade scale request limits and migration backfill behavior."""
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path

from pydantic import ValidationError

from services.academics_service.schemas import (
    GradeLevelCreate, GradeLevelUpdate, GradeScaleCreate, GradeScaleUpdate,
)


class GradeScaleRequestLimitsTests(unittest.TestCase):
    def test_optional_field_lengths_on_create_and_update(self):
        cases = (
            (GradeScaleCreate, {"name": "Alpha"}, "description", 120),
            (GradeScaleUpdate, {}, "description", 120),
            (GradeLevelCreate, {"label": "A"}, "remark", 255),
            (GradeLevelUpdate, {}, "remark", 255),
        )
        for schema, required, field, limit in cases:
            with self.subTest(schema=schema.__name__, field=field):
                self.assertNotIn(field, schema(**required).model_dump(exclude_unset=True))
                for value in (None, "", "é" * limit):
                    self.assertEqual(getattr(schema(**required, **{field: value}), field), value)
                with self.assertRaises(ValidationError):
                    schema(**required, **{field: "é" * (limit + 1)})


class GradeLevelBackfillTests(unittest.TestCase):
    def test_alpha_defaults_preserve_each_populated_field_and_are_idempotent(self):
        migration = (Path(__file__).resolve().parents[1] / "db-migration-examination-setup.sql").read_text()
        statement = "UPDATE schoolers.grade_levels AS gl" + migration.split(
            "UPDATE schoolers.grade_levels AS gl", 1
        )[1].split(";", 1)[0]
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("ATTACH DATABASE ':memory:' AS schoolers")
            db.execute("CREATE TABLE schoolers.grade_scales (scale_id INTEGER, name TEXT)")
            db.execute("CREATE TABLE schoolers.grade_levels (level_id INTEGER, scale_id INTEGER, label TEXT, grade_point INTEGER, remark TEXT)")
            db.executemany("INSERT INTO schoolers.grade_scales VALUES (?, ?)", [(1, "Alpha"), (2, "CGPA")])
            rows = [
                (1, 1, "A", None, None),
                (2, 1, "A", None, "Custom"),
                (3, 1, "A", 7, None),
                (4, 1, "A", 0, ""),
                (5, 1, "B", None, ""),
                (6, 1, "B", 9, "Custom"),
                (7, 1, "C", None, ""),
                (8, 2, "A", None, None),
                (9, 1, "A", None, " "),
            ]
            db.executemany("INSERT INTO schoolers.grade_levels VALUES (?, ?, ?, ?, ?)", rows)
            expected = [
                (1, 10, "Outstanding"), (2, 10, "Custom"),
                (3, 7, "Outstanding"), (4, 0, "Outstanding"),
                (5, 8, "Very Good"), (6, 9, "Custom"),
                (7, None, ""), (8, None, None), (9, 10, " "),
            ]
            for _ in range(2):
                db.execute(statement)
                self.assertEqual(
                    db.execute("SELECT level_id, grade_point, remark FROM schoolers.grade_levels ORDER BY level_id").fetchall(),
                    expected,
                )


if __name__ == "__main__":
    unittest.main()
