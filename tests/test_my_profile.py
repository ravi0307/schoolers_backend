"""GET/PATCH /auth/me/profile and the avatar endpoints.

The unified My Profile page reads one endpoint instead of seven role-specific
ones, and edits through a field allowlist. These tests pin:

* the per-role payload (which record owns the name/phone/address),
* the server-side write allowlist (role, school, login and employment fields
  are unreachable from the profile),
* the admin/master/submaster read-only rule,
* avatar type/size/serving rules and replacement cleanup,
* that GET /auth/me keeps its existing shape.

Like test_user_profile.py, the auth router uses bare `import service` /
`from schemas import ...`, so the service directory goes on sys.path and the
bare module names are swapped out for the duration of the class.
"""
import asyncio
import base64
import inspect
import io
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.audit import set_current_actor
from common.config import settings
from common.database import Base
from common.dependencies import CurrentUser
from common.exceptions import AppError, ForbiddenError, NotFoundError, UnauthorizedError
from common.models import Parent, School, Staff, User
from common.storage import AVATAR_MAX_BYTES, resolve_avatar_path

ROOT = Path(__file__).resolve().parents[1]
_BARE = ("service", "router", "schemas")

SCHOOL_A = 1
# A real 1x1 PNG: the avatar writer decodes raster bytes when Pillow is
# available, so a fabricated header would be rejected in this environment.
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

TEACHER_FIELDS = (
    "full_name",
    "phone",
    "date_of_birth",
    "gender",
    "marital_status",
    "present_address",
    "permanent_address",
    "emergency_number",
)
PARENT_FIELDS = ("full_name", "address", "emergency_number")


class _FakeUpload:
    """Just enough of Starlette's UploadFile for the route under test."""

    def __init__(self, data: bytes, content_type: str):
        self._data = data
        self.content_type = content_type
        # Sync file-like object for the now-synchronous upload handler
        self.file = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._data
        return self._data[:size]


class MyProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = {name: sys.modules.pop(name, None) for name in _BARE}
        sys.path.insert(0, str(ROOT / "services" / "auth_service"))
        import router as auth_router  # noqa: PLC0415  (deliberately late)

        cls.me = staticmethod(auth_router.me)
        cls.my_profile = staticmethod(auth_router.my_profile)
        cls.update_my_profile = staticmethod(auth_router.update_my_profile)
        cls.upload_my_avatar = staticmethod(auth_router.upload_my_avatar)
        cls.delete_my_avatar = staticmethod(auth_router.delete_my_avatar)
        cls.serve_avatar = staticmethod(auth_router.serve_avatar)

        cls._media_root = tempfile.TemporaryDirectory()
        cls._saved_upload_path = settings.UPLOAD_LOCAL_PATH
        settings.UPLOAD_LOCAL_PATH = cls._media_root.name

        cls.engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
        Base.metadata.create_all(
            cls.engine,
            tables=[
                Base.metadata.tables["schools"],
                Base.metadata.tables["staff"],
                Base.metadata.tables["parents"],
                Base.metadata.tables["users"],
            ],
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        settings.UPLOAD_LOCAL_PATH = cls._saved_upload_path
        cls._media_root.cleanup()
        sys.path.remove(str(ROOT / "services" / "auth_service"))
        for name in _BARE:
            sys.modules.pop(name, None)
        for name, mod in cls._saved.items():
            if mod is not None:
                sys.modules[name] = mod

    def setUp(self):
        self.db = self.Session()
        set_current_actor(None)
        self.db.query(User).delete()
        self.db.query(Staff).delete()
        self.db.query(Parent).delete()
        self.db.query(School).delete()
        self.db.commit()
        self._clear_avatar_dir()

        db = self.db
        db.add(School(
            school_id=SCHOOL_A,
            name="Green Valley Public School",
            address="12 Campus Road",
            pincode="560001",
            city="Bengaluru",
            state="Karnataka",
            primary_contact="080-1234-5678",
            primary_email="office@greenvalley.test",
            first_name="Meera",
            last_name="Nair",
        ))
        db.add_all([
            Staff(
                staff_id=1, school_id=SCHOOL_A, name="Ravi Tejaswi",
                role="Teacher", role_title="Senior Teacher", person_type="teacher",
                phone="9000000001", email="ravi@greenvalley.test",
                date_of_birth=date(1990, 1, 2), gender="Male",
                marital_status="Married", present_address="1 Present Street",
                permanent_address="2 Permanent Street", emergency_number="9000000002",
            ),
            Staff(
                staff_id=2, school_id=SCHOOL_A, name="Asha Menon",
                role="Pilot", person_type="pilot", phone="9000000003",
            ),
            Staff(
                staff_id=3, school_id=SCHOOL_A, name="Deepa Rao",
                role="Sub-Admin", role_title="Transport Sub-Admin", person_type="staff",
                phone="9000000004",
            ),
            Staff(
                staff_id=4, school_id=SCHOOL_A, name="Gopal Iyer",
                role="Staff", person_type="staff", phone="9000000005",
            ),
            Parent(
                parent_id=1, school_id=SCHOOL_A, name="Priya Sharma",
                phone="9000000006", email="priya@families.test",
                address="3 Family Lane", emergency_number="9000000007",
            ),
        ])
        db.commit()

        users = [
            (1, "teacher", 1, SCHOOL_A),
            (2, "pilot", 2, SCHOOL_A),
            (3, "subadmin", 3, SCHOOL_A),
            (4, "parent", 1, SCHOOL_A),
            (5, "admin", None, SCHOOL_A),
            (6, "master", None, None),
            (7, "submaster", None, None),
            (8, "staff", 4, SCHOOL_A),
        ]
        for user_id, role, linked, school_id in users:
            db.add(User(
                user_id=user_id, role=role, school_id=school_id,
                username=f"{role}{user_id}", email=f"{role}{user_id}@accounts.test",
                password_hash="x", linked_person_id=linked,
            ))
        db.commit()

    def tearDown(self):
        self.db.close()

    def _clear_avatar_dir(self):
        from common.storage import get_avatar_dir

        for p in get_avatar_dir().iterdir():
            p.unlink(missing_ok=True)

    # -- helpers -------------------------------------------------------------

    def _get(self, user_id, role="teacher", school_id=SCHOOL_A):
        return self.my_profile(
            db=self.db,
            current_user=CurrentUser(
                user_id=user_id, role=role, school_id=school_id, linked_person_id=None
            ),
        )

    def _patch(self, user_id, role="teacher", school_id=SCHOOL_A, **fields):
        from schemas import MyProfileUpdate  # noqa: PLC0415

        return self.update_my_profile(
            MyProfileUpdate(**fields),
            db=self.db,
            current_user=CurrentUser(
                user_id=user_id, role=role, school_id=school_id, linked_person_id=None
            ),
        )

    def _upload(self, user_id, data=PNG_1X1, content_type="image/png"):
        return self.upload_my_avatar(
            file=_FakeUpload(data, content_type),
            db=self.db,
            current_user=CurrentUser(
                user_id=user_id, role="teacher", school_id=SCHOOL_A, linked_person_id=None
            ),
        )

    def _delete_avatar(self, user_id):
        return self.delete_my_avatar(
            db=self.db,
            current_user=CurrentUser(
                user_id=user_id, role="teacher", school_id=SCHOOL_A, linked_person_id=None
            ),
        )

    # -- what the page reads -------------------------------------------------

    def test_teacher_profile_comes_from_the_staff_row(self):
        out = self._get(1, "teacher")
        self.assertEqual(out["display_name"], "Ravi Tejaswi")
        self.assertEqual(out["username"], "teacher1")
        self.assertEqual(out["email"], "teacher1@accounts.test")
        self.assertEqual(out["phone"], "9000000001")
        self.assertEqual(out["date_of_birth"], date(1990, 1, 2))
        self.assertEqual(out["gender"], "Male")
        self.assertEqual(out["marital_status"], "Married")
        self.assertEqual(out["present_address"], "1 Present Street")
        self.assertEqual(out["permanent_address"], "2 Permanent Street")
        self.assertEqual(out["emergency_number"], "9000000002")
        self.assertEqual(out["designation"], "Senior Teacher")
        self.assertEqual(out["person_type"], "teacher")
        self.assertIsNotNone(out["joined_on"])
        self.assertEqual(out["school_name"], "Green Valley Public School")
        self.assertTrue(out["is_active"])
        self.assertEqual(out["account_status"], "Active")
        self.assertEqual(tuple(out["editable_fields"]), TEACHER_FIELDS)

    def test_parent_profile_uses_the_parents_row(self):
        out = self._get(4, "parent")
        self.assertEqual(out["display_name"], "Priya Sharma")
        self.assertEqual(out["phone"], "9000000006")
        self.assertEqual(out["address"], "3 Family Lane")
        self.assertEqual(out["emergency_number"], "9000000007")
        self.assertIsNone(out["date_of_birth"])
        self.assertIsNone(out["present_address"])
        self.assertEqual(tuple(out["editable_fields"]), PARENT_FIELDS)

    def test_admin_name_and_phone_come_from_the_school_and_are_read_only(self):
        out = self._get(5, "admin")
        self.assertEqual(out["display_name"], "Meera Nair")
        self.assertEqual(out["phone"], "080-1234-5678")
        self.assertEqual(out["address"], "12 Campus Road")
        self.assertEqual(out["editable_fields"], [])
        self.assertIsNone(out["date_of_birth"])

    def test_master_and_submaster_have_username_only_profiles(self):
        for user_id, role in ((6, "master"), (7, "submaster")):
            with self.subTest(role=role):
                out = self._get(user_id, role, None)
                self.assertEqual(out["display_name"], f"{role}{user_id}")
                self.assertIsNone(out["phone"])
                self.assertIsNone(out["school_name"])
                self.assertEqual(out["editable_fields"], [])

    def test_pilot_and_staff_are_staff_like(self):
        cases = [
            (2, "pilot", "Asha Menon", "Pilot"),
            (8, "staff", "Gopal Iyer", "Staff"),
        ]
        for user_id, role, name, designation in cases:
            with self.subTest(role=role):
                out = self._get(user_id, role)
                self.assertEqual(out["display_name"], name)
                self.assertEqual(out["designation"], designation)
                self.assertEqual(tuple(out["editable_fields"]), TEACHER_FIELDS)

    def test_subadmin_profile_is_read_only(self):
        out = self._get(3, "subadmin")
        self.assertEqual(out["display_name"], "Deepa Rao")
        self.assertEqual(out["designation"], "Transport Sub-Admin")
        self.assertEqual(out["editable_fields"], [])

    def test_admin_person_type_without_subadmin_login_stays_editable(self):
        """An "Admin Assistant" is administrative staff, not a Sub-Admin.

        ``infer_person_type`` maps any "Admin..." label to ``person_type ==
        "admin"``, but only the Sub-Admin label provisions a privileged
        ``subadmin`` login. Keying self-service on ``person_type`` made these
        ordinary accounts read-only.
        """
        self.db.add(Staff(
            staff_id=9, school_id=SCHOOL_A, name="Nisha Verma",
            role="Admin Assistant", person_type="admin", phone="9000000009",
        ))
        self.db.add(User(
            user_id=9, role="staff", school_id=SCHOOL_A, linked_person_id=9,
            username="staff9", email="staff9@accounts.test", password_hash="x",
        ))
        self.db.commit()

        out = self._get(9, "staff")
        self.assertEqual(out["display_name"], "Nisha Verma")
        self.assertEqual(tuple(out["editable_fields"]), TEACHER_FIELDS)

    def test_account_email_wins_and_admin_falls_back_to_the_school(self):
        self.db.query(User).filter(User.user_id == 3).update({"email": None})
        self.db.query(User).filter(User.user_id == 5).update({"email": None})
        self.db.commit()
        # Sub-admin has no account email: the linked staff row supplies it.
        self.assertIsNone(self._get(3, "subadmin")["email"])
        self.assertEqual(
            self._get(5, "admin")["email"], "office@greenvalley.test"
        )

    def test_missing_user_row_is_rejected(self):
        with self.assertRaises(UnauthorizedError):
            self._get(9999, "teacher")

    def test_details_come_from_the_session_not_a_parameter(self):
        """There is no user-id argument anywhere on the profile endpoint."""
        self.assertEqual(
            list(inspect.signature(self.my_profile).parameters),
            ["db", "current_user"],
        )
        self.assertEqual(
            list(inspect.signature(self.update_my_profile).parameters),
            ["payload", "db", "current_user"],
        )

    # -- editing: the field allowlist ---------------------------------------

    def test_teacher_can_edit_every_allowed_field(self):
        set_current_actor(1)
        out = self._patch(
            1,
            full_name="  Ravi T.  ",
            phone="9111111111",
            date_of_birth=date(1991, 3, 4),
            gender="Male",
            marital_status="Single",
            present_address="10 New Present",
            permanent_address="20 New Permanent",
            emergency_number="9222222222",
        )
        self.assertEqual(out["display_name"], "Ravi T.")
        self.assertEqual(out["phone"], "9111111111")
        self.assertEqual(out["date_of_birth"], date(1991, 3, 4))
        self.assertEqual(out["present_address"], "10 New Present")

        staff = self.db.query(Staff).filter(Staff.staff_id == 1).first()
        self.db.refresh(staff)
        self.assertEqual(staff.name, "Ravi T.")
        self.assertEqual(staff.gender, "Male")
        self.assertEqual(staff.emergency_number, "9222222222")
        # The audit listener stamps the acting account on the person row.
        self.assertEqual(staff.modified_by, 1)

    def test_parent_can_edit_only_parent_fields(self):
        out = self._patch(
            4, role="parent", full_name="Priya S.", address="30 New Lane",
            emergency_number="9444444444",
        )
        self.assertEqual(out["display_name"], "Priya S.")
        self.assertEqual(out["address"], "30 New Lane")

        for field, value in (
            ("phone", "9333333333"),
            ("date_of_birth", date(1980, 1, 1)),
            ("gender", "Female"),
            ("marital_status", "Married"),
            ("present_address", "x"),
            ("permanent_address", "y"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(ForbiddenError):
                    self._patch(4, role="parent", **{field: value})

    def test_admin_master_and_submaster_cannot_edit_anything(self):
        for user_id, role, school_id in (
            (5, "admin", SCHOOL_A),
            (6, "master", None),
            (7, "submaster", None),
        ):
            with self.subTest(role=role):
                with self.assertRaises(ForbiddenError):
                    self._patch(user_id, role=role, school_id=school_id, full_name="X")

    def test_login_and_employment_fields_are_rejected_at_the_schema(self):
        from schemas import MyProfileUpdate  # noqa: PLC0415

        for field, value in (
            ("role", "admin"),
            ("school_id", 2),
            ("user_id", 999),
            ("email", "attacker@example.test"),
            ("username", "root"),
            ("is_active", False),
            ("person_type", "admin"),
            ("role_title", "Principal"),
            ("employee_id", "TCH0001"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(ValidationError):
                    MyProfileUpdate(**{field: value})

    def test_known_field_outside_the_role_allowlist_is_403(self):
        # `address` is a real profile field, but only parents own one.
        with self.assertRaises(ForbiddenError):
            self._patch(1, address="Nope")

    def test_parent_phone_cannot_be_cleared(self):
        with self.assertRaises(AppError):
            self._patch(4, role="parent", phone=None)

    def test_blank_full_name_is_rejected(self):
        with self.assertRaises(AppError):
            self._patch(1, full_name="   ")
        self.assertEqual(
            self.db.query(Staff).filter(Staff.staff_id == 1).first().name,
            "Ravi Tejaswi",
        )

    def test_empty_update_is_rejected(self):
        with self.assertRaises(AppError):
            self._patch(1)

    def test_optional_fields_can_be_cleared(self):
        out = self._patch(1, phone=None, gender=None)
        self.assertIsNone(out["phone"])
        self.assertIsNone(out["gender"])

    def test_role_is_read_from_the_database_not_the_token(self):
        # A stale token claiming "teacher" cannot edit an admin account.
        with self.assertRaises(ForbiddenError):
            self._patch(5, role="teacher", full_name="X")

    def test_missing_person_row_is_not_silently_ignored(self):
        self.db.query(User).filter(User.user_id == 1).update({"linked_person_id": 9999})
        self.db.commit()
        with self.assertRaises(NotFoundError):
            self._patch(1, full_name="Ghost")

    # -- avatars -------------------------------------------------------------

    def test_upload_sets_an_unguessable_avatar_url_and_writes_the_file(self):
        out = self._upload(1)
        self.assertTrue(out["avatar_url"].startswith("/api/v1/auth/avatars/"))
        filename = out["avatar_url"].rsplit("/", 1)[-1]
        self.assertRegex(filename, r"^[0-9a-f]{32}\.png$")
        self.assertTrue(resolve_avatar_path(filename).is_file())

        user = self.db.query(User).filter(User.user_id == 1).first()
        self.db.refresh(user)
        self.assertEqual(user.avatar_url, out["avatar_url"])
        self.assertEqual(self._get(1)["avatar_url"], out["avatar_url"])

    def test_replacing_an_avatar_removes_the_previous_file(self):
        first = self._upload(1)["avatar_url"]
        old_filename = first.rsplit("/", 1)[-1]
        second = self._upload(1)["avatar_url"]
        new_filename = second.rsplit("/", 1)[-1]

        self.assertNotEqual(old_filename, new_filename)
        self.assertTrue(resolve_avatar_path(new_filename).is_file())
        with self.assertRaises(FileNotFoundError):
            resolve_avatar_path(old_filename)

    def test_definite_rollback_removes_new_file(self):
        """Commit fails and the reference check confirms the old URL: the new
        file is deleted from disk and the previous avatar is untouched."""
        from unittest.mock import patch

        from common.storage import get_avatar_dir

        previous = self._upload(1)["avatar_url"].rsplit("/", 1)[-1]

        # A valid PNG passes validation and is written to disk, then the commit
        # raises; the reference check finds the previous URL, so the new file
        # must be removed.
        with patch.object(self.db, "commit", side_effect=Exception("commit failed")):
            with self.assertRaises(Exception):
                self._upload(1)

        on_disk = {p.name for p in get_avatar_dir().iterdir()}
        self.assertEqual(on_disk, {previous})
        self.assertTrue(resolve_avatar_path(previous).is_file())

    def test_ambiguous_commit_retains_new_file_on_query_failure(self):
        """Commit may have landed but the confirmation read fails (transport
        error): the new file is retained rather than deleted speculatively."""
        from unittest.mock import patch

        from common.storage import get_avatar_dir

        previous = self._upload(1)["avatar_url"].rsplit("/", 1)[-1]

        original_query = self.db.query
        reads = {"n": 0}

        def failing_reference_read(*args, **kwargs):
            reads["n"] += 1
            if reads["n"] > 1:
                # First db.query is the locked row read; the second is the
                # post-failure reference check. Simulate a transport error
                # there so the commit's outcome stays ambiguous.
                raise Exception("transport error")
            return original_query(*args, **kwargs)

        with patch.object(
            self.db, "commit", side_effect=Exception("commit ack lost")
        ), patch.object(self.db, "query", side_effect=failing_reference_read):
            with self.assertRaises(Exception):
                self._upload(1)

        self.assertEqual(reads["n"], 2)
        on_disk = {p.name for p in get_avatar_dir().iterdir()}
        new_files = on_disk - {previous}
        # The just-written file survives the ambiguous failure...
        self.assertEqual(len(new_files), 1)
        self.assertTrue(resolve_avatar_path(new_files.pop()).is_file())
        # ...and the previous avatar is untouched too.
        self.assertTrue(resolve_avatar_path(previous).is_file())

    def test_rejects_svg_and_other_types(self):
        for content_type in ("image/svg+xml", "image/gif", "text/plain"):
            with self.subTest(content_type=content_type):
                with self.assertRaises(AppError):
                    self._upload(1, content_type=content_type)

    def test_rejects_bytes_that_contradict_the_declared_type(self):
        with self.assertRaises(AppError):
            self._upload(1, data=b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")

    def test_rejects_oversized_images(self):
        with self.assertRaises(AppError):
            self._upload(1, data=b"x" * (AVATAR_MAX_BYTES + 1))

    def test_delete_clears_the_url_and_removes_the_file(self):
        url = self._upload(1)["avatar_url"]
        filename = url.rsplit("/", 1)[-1]

        self._delete_avatar(1)

        user = self.db.query(User).filter(User.user_id == 1).first()
        self.db.refresh(user)
        self.assertIsNone(user.avatar_url)
        with self.assertRaises(FileNotFoundError):
            resolve_avatar_path(filename)

    def test_avatar_belongs_to_the_caller_only(self):
        self._upload(1)
        self.assertIsNone(self._get(4, "parent")["avatar_url"])

    def test_serving_a_minted_avatar_returns_the_file(self):
        filename = self._upload(1)["avatar_url"].rsplit("/", 1)[-1]
        response = self.serve_avatar(filename)
        self.assertTrue(Path(response.path).is_file())
        self.assertEqual(response.media_type, "image/png")
        self.assertIn("immutable", response.headers["cache-control"])

    def test_serving_unknown_or_traversal_names_is_404(self):
        for filename in (
            "0123456789abcdef0123456789abcdef.png",
            "../../etc/passwd",
            "avatar.png",
        ):
            with self.subTest(filename=filename):
                with self.assertRaises(NotFoundError):
                    self.serve_avatar(filename)

    # -- compatibility and wiring -------------------------------------------

    def test_auth_me_keeps_its_existing_shape(self):
        # Profile additions must not ride on the endpoint every other screen
        # already parses.
        out = self.me(db=self.db, current_user=CurrentUser(
            user_id=1, role="teacher", school_id=SCHOOL_A, linked_person_id=1
        ))
        self.assertEqual(
            set(out),
            {
                "user_id", "role", "school_id", "linked_person_id",
                "school_name", "school_logo_url", "username", "email",
                "display_name", "features", "marking_system",
            },
        )

    def test_routes_are_registered_under_auth(self):
        import router as auth_router  # noqa: PLC0415

        paths = {
            (route.path, method)
            for route in auth_router.router.routes
            for method in route.methods
        }
        self.assertIn(("/auth/me/profile", "GET"), paths)
        self.assertIn(("/auth/me/profile", "PATCH"), paths)
        self.assertIn(("/auth/me/avatar", "POST"), paths)
        self.assertIn(("/auth/me/avatar", "DELETE"), paths)
        self.assertIn(("/auth/avatars/{filename}", "GET"), paths)


class RasterPixelBudgetTests(unittest.TestCase):
    """Regression tests for the thread-safe pixel budget in _validate_raster.

    The budget must come from the module's own MAX_IMAGE_PIXELS constant
    (checked as width * height), not from mutating Pillow's shared
    Image.MAX_IMAGE_PIXELS global, which concurrent avatar uploads can race on.
    """

    PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

    def test_oversized_raster_is_rejected_before_pixels_are_decoded(self):
        from unittest.mock import MagicMock, patch  # noqa: PLC0415

        from PIL import Image  # noqa: PLC0415

        from common.storage import MAX_IMAGE_PIXELS, _validate_raster  # noqa: PLC0415

        fake_image = MagicMock()
        fake_image.__enter__.return_value = fake_image
        fake_image.format = "PNG"
        fake_image.width = 1
        fake_image.height = MAX_IMAGE_PIXELS + 1
        fake_image.load.side_effect = AssertionError("pixels were decoded")
        with patch("PIL.Image.open", return_value=fake_image):
            with self.assertRaisesRegex(ValueError, "40,000,000-pixel limit"):
                _validate_raster(self.PNG_MAGIC, "image/png")
        fake_image.load.assert_not_called()

    def test_pixel_budget_check_does_not_mutate_pillow_global(self):
        from io import BytesIO  # noqa: PLC0415

        from PIL import Image  # noqa: PLC0415

        from common.storage import _validate_raster  # noqa: PLC0415

        buffer = BytesIO()
        Image.new("RGB", (2, 2), "green").save(buffer, format="PNG")
        before = Image.MAX_IMAGE_PIXELS
        _validate_raster(buffer.getvalue(), "image/png")
        self.assertEqual(Image.MAX_IMAGE_PIXELS, before)


if __name__ == "__main__":
    unittest.main()
