"""Grade scale request limits."""
import unittest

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


if __name__ == "__main__":
    unittest.main()
