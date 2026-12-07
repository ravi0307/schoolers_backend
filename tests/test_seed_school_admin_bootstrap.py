import unittest
from unittest.mock import Mock, patch

from common.storage import validate_media_content
from seed.fixtures import ADMIN_PW, SCHOOLS
from seed.seed import PNG, SchoolSeed


class _Connection:
    def __init__(self):
        self.result = Mock()
        self.result.scalar_one.return_value = "blue.horizon"

    def execute(self, *_args, **_kwargs):
        return self.result


class _Engine:
    def __init__(self, connection):
        self.connection = connection

    def begin(self):
        return self

    def __enter__(self):
        return self.connection

    def __exit__(self, *_args):
        return False


class SeedSchoolAdminBootstrapTests(unittest.TestCase):
    def test_seed_gallery_png_is_a_valid_decodable_image(self):
        validate_media_content(PNG, "image/png")

    def test_seed_bootstraps_admin_without_credentials_in_api_response(self):
        connection = _Connection()
        api = Mock()
        api.post.return_value = {"school_id": 17}
        engine = _Engine(connection)

        with patch("seed.seed.Api", return_value=api), \
             patch("seed.seed.db.set_user_password") as set_password:
            school = SchoolSeed(SCHOOLS[0], engine)
            school.create_school()

        self.assertEqual(school.school_id, 17)
        self.assertEqual(school.admin_username, "blue.horizon")
        self.assertEqual(school._admin_pw, ADMIN_PW)
        set_password.assert_called_once_with(connection, "blue.horizon", ADMIN_PW)
        payload = api.post.call_args.kwargs["json"]
        self.assertTrue(payload["route_enabled"])
        self.assertTrue(payload["fees_enabled"])
        self.assertTrue(payload["salary_enabled"])
        self.assertTrue(payload["website_enabled"])
        self.assertFalse(payload["examinations_enabled"])


if __name__ == "__main__":
    unittest.main()
