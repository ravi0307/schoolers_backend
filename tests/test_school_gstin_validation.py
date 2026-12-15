import importlib.util
import sys
import unittest
from pathlib import Path

from pydantic import ValidationError


SERVICE_DIR = Path(__file__).resolve().parents[1] / "services" / "schools_service"
ROOT = Path(__file__).resolve().parents[1]

# The service imports its own siblings by bare module name, so load the schema
# module under a test-only name and keep the global import state clean.
_spec = importlib.util.spec_from_file_location(
    "schools_service_test_schemas", SERVICE_DIR / "schemas.py"
)
schools_schemas = importlib.util.module_from_spec(_spec)
sys.modules["schools_service_test_schemas"] = schools_schemas
_spec.loader.exec_module(schools_schemas)

GSTIN = "29ABCDE1234F1Z5"

SCHOOL_PAYLOAD = {
    "name": "Blue Horizon",
    "address": "12 School Road",
    "pincode": "560001",
    "city": "Bengaluru",
    "state": "Karnataka",
    "primary_contact": "9999999999",
    "primary_email": "school@example.test",
}


class SchoolGstinValidationTests(unittest.TestCase):
    def test_gstin_is_upper_cased_and_whitespace_is_stripped(self):
        school = schools_schemas.SchoolCreate(**SCHOOL_PAYLOAD, gstin=f"  {GSTIN.lower()}  ")
        self.assertEqual(school.gstin, GSTIN)
        update = schools_schemas.SchoolUpdate(gstin=GSTIN.lower())
        self.assertEqual(update.gstin, GSTIN)

    def test_invalid_gstin_is_rejected_on_create_and_update(self):
        for value in ("bad", "29ABCDE1234F1Z", "29ABCDE1234F1Z55", "29ABCDE1234F1Z!"):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    schools_schemas.SchoolCreate(**SCHOOL_PAYLOAD, gstin=value)
                with self.assertRaises(ValidationError):
                    schools_schemas.SchoolUpdate(gstin=value)

    def test_non_string_gstin_is_rejected_on_create_and_update(self):
        # The mode="before" validator runs ahead of type validation, so a bare
        # number must be rejected there instead of crashing on .strip() (500).
        for value in (123, 29.5, ["29ABCDE1234F1Z5"], {"gstin": GSTIN}, True):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    schools_schemas.SchoolCreate(**SCHOOL_PAYLOAD, gstin=value)
                with self.assertRaises(ValidationError):
                    schools_schemas.SchoolUpdate(gstin=value)

    def test_blank_gstin_becomes_null(self):
        self.assertIsNone(schools_schemas.SchoolCreate(**SCHOOL_PAYLOAD, gstin=None).gstin)
        self.assertIsNone(schools_schemas.SchoolCreate(**SCHOOL_PAYLOAD, gstin="").gstin)
        self.assertIsNone(schools_schemas.SchoolCreate(**SCHOOL_PAYLOAD, gstin="   ").gstin)
        self.assertIsNone(schools_schemas.SchoolUpdate(gstin=None).gstin)

    def test_omitted_gstin_is_not_marked_as_supplied(self):
        school = schools_schemas.SchoolCreate(**SCHOOL_PAYLOAD)
        self.assertIsNone(school.gstin)
        self.assertNotIn("gstin", school.model_fields_set)
        update = schools_schemas.SchoolUpdate(name="Renamed")
        self.assertNotIn("gstin", update.model_fields_set)
        explicit = schools_schemas.SchoolUpdate(gstin=None)
        self.assertIn("gstin", explicit.model_fields_set)

    def test_read_model_still_serialises_legacy_values(self):
        # A school saved before this validation existed must not break the
        # schools API, so the read model does not validate the stored value.
        school = schools_schemas.SchoolRead(
            school_id=1, status="Active", route_enabled=False, website_enabled=False,
            library_enabled=False, fees_enabled=False, salary_enabled=False,
            gstin="legacy", **SCHOOL_PAYLOAD)
        self.assertEqual(school.gstin, "legacy")

    def test_billing_migration_must_run_before_the_services(self):
        migration = (ROOT / "db-migration-billing.sql").read_text(encoding="utf-8")
        header = "\n".join(migration.splitlines()[:8])
        self.assertIn("BEFORE deploying", header)
        self.assertNotIn("Apply after deploying", migration)
        # The shared School model maps these columns, so they must exist before
        # any updated service starts querying schools.
        self.assertIn("ADD COLUMN IF NOT EXISTS gstin", migration)
        self.assertIn("created_by_user_id", migration)


if __name__ == "__main__":
    unittest.main()
