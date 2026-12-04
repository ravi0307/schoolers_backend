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


if __name__ == "__main__":
    unittest.main()
