import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from common.dependencies import CurrentUser
from common.exceptions import AppError, ForbiddenError
from common.models import LearningResource
from common.config import settings
from common.storage import resolve_document_path
from services.media_service.resources_api import ResourceUpdate, _can_access, _require_owner, _validate_resource_bytes


class LearningResourceValidationTests(unittest.TestCase):
    def test_update_rejects_explicit_null_title_and_category_but_allows_omission(self):
        self.assertEqual(ResourceUpdate().model_dump(exclude_unset=True), {})
        self.assertIsNone(ResourceUpdate(description=None).description)
        for payload in ({"title": None}, {"category": None}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                ResourceUpdate.model_validate(payload)

    def test_pdf_content_type_requires_pdf_signature(self):
        _validate_resource_bytes(b"%PDF-1.7\n", "application/pdf")
        with self.assertRaisesRegex(AppError, "do not match PDF"):
            _validate_resource_bytes(b"not a pdf", "application/pdf")

    def test_docx_must_be_a_valid_office_archive(self):
        with self.assertRaisesRegex(AppError, "do not match DOCX"):
            _validate_resource_bytes(b"not a docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")

    def test_private_resource_access_is_owner_or_admin_only(self):
        resource = LearningResource(school_id=1, uploader_user_id=7, visibility="private")
        self.assertTrue(_can_access(None, CurrentUser(7, "teacher", 1, 7), resource))
        self.assertFalse(_can_access(None, CurrentUser(8, "teacher", 1, 8), resource))
        self.assertTrue(_can_access(None, CurrentUser(8, "admin", 1), resource))

    def test_edit_and_delete_ownership_is_enforced_by_account_id(self):
        resource = LearningResource(school_id=1, uploader_user_id=7, visibility="class")
        with self.assertRaises(ForbiddenError):
            _require_owner(CurrentUser(8, "teacher", 1, 8), resource, "edit")
        _require_owner(CurrentUser(7, "teacher", 1, 7), resource, "delete")

    def test_document_lookup_finds_prior_school_slug_without_creating_directories(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "missing-media-root"
            with patch.object(settings, "UPLOAD_LOCAL_PATH", str(root)), patch.object(settings, "UPLOAD_BACKEND", "local"):
                with self.assertRaises(FileNotFoundError):
                    resolve_document_path("notes.pdf", 41, "Renamed Academy")
                self.assertFalse(root.exists())

            old_directory = root / "41-original-academy" / "documents"
            old_directory.mkdir(parents=True)
            expected = old_directory / "notes.pdf"
            expected.write_bytes(b"%PDF")
            with patch.object(settings, "UPLOAD_LOCAL_PATH", str(root)), patch.object(settings, "UPLOAD_BACKEND", "local"):
                self.assertEqual(resolve_document_path("notes.pdf", 41, "Renamed Academy"), expected)


class StaffReadScopeTests(unittest.TestCase):
    """Staff share the teacher's read-only class scope on class-visible
    resources: they may view and download what teachers in the same class
    see, but ownership rules for edits and deletes are untouched."""

    def _resource(self, visibility="class", class_id=5, uploader_user_id=7):
        return LearningResource(
            school_id=1, uploader_user_id=uploader_user_id,
            visibility=visibility, class_id=class_id,
        )

    def test_staff_monitoring_the_class_can_read_class_resources(self):
        staff = CurrentUser(user_id=9, role="staff", school_id=1, linked_person_id=9)
        with patch("common.teacher_scope.can_monitor_class", return_value=True) as monitor:
            self.assertTrue(_can_access(None, staff, self._resource()))
            monitor.assert_called_once_with(None, 9, 5, school_id=1)

    def test_staff_outside_the_class_scope_cannot_read(self):
        staff = CurrentUser(user_id=9, role="staff", school_id=1, linked_person_id=9)
        with patch("common.teacher_scope.can_monitor_class", return_value=False):
            self.assertFalse(_can_access(None, staff, self._resource()))

    def test_staff_private_resources_stay_restricted(self):
        staff = CurrentUser(user_id=9, role="staff", school_id=1, linked_person_id=9)
        with patch("common.teacher_scope.can_monitor_class", return_value=True):
            self.assertFalse(_can_access(None, staff, self._resource(visibility="private")))

    def test_unlinked_staff_account_reads_nothing(self):
        # can_monitor_class refuses a missing staff id without touching the db.
        staff = CurrentUser(user_id=9, role="staff", school_id=1, linked_person_id=None)
        self.assertFalse(_can_access(None, staff, self._resource()))

    def test_staff_cannot_edit_or_delete_resources_they_did_not_upload(self):
        staff = CurrentUser(user_id=9, role="staff", school_id=1, linked_person_id=9)
        with patch("common.teacher_scope.can_monitor_class", return_value=True):
            with self.assertRaises(ForbiddenError):
                _require_owner(staff, self._resource(), "edit")
            _require_owner(staff, self._resource(uploader_user_id=9), "delete")


if __name__ == "__main__":
    unittest.main()
