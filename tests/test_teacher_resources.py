import unittest

from common.dependencies import CurrentUser
from common.exceptions import AppError, ForbiddenError
from common.models import LearningResource
from services.media_service.resources_api import _can_access, _require_owner, _validate_resource_bytes


class LearningResourceValidationTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
