"""
Tests for the school photo/video gallery service.

Runs against an in-memory SQLite database and pounds the media_service
repository directly. The router keeps the project's bare `import repository`
convention, so its request handlers are executed end-to-end here (like the
auth-service tests) and its decorator surface is pinned via AST.
"""
import asyncio
import ast
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from common.config import settings
from common.dependencies import CurrentUser
from common.exceptions import AppError, ForbiddenError, NotFoundError
from common.models import Base, GalleryAlbum, LearningResource, Media, School, Staff
from common.storage import (
    ALLOWED_MEDIA_TYPES,
    ALLOWED_VIDEO_TYPES,
    delete_stored_media,
    media_type_for_filename,
    resolve_upload_path,
    save_media,
    signed_media_url,
    validate_media_content,
    verify_media_signature,
)
import services.media_service.repository as repo
import services.media_service.resources_api as resources_api
from services.media_service.schemas import MediaRead

_ENGINES = []

ROOT = Path(__file__).resolve().parent.parent


def png_bytes(width: int = 2, height: int = 2) -> bytes:
    """Real PNG bytes: upload content validation decodes raster files."""
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, "PNG")
    return buffer.getvalue()


def mp4_bytes() -> bytes:
    """Minimal ISO-BMFF header accepted by the upload content check."""
    return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"


def mov_without_ftyp() -> bytes:
    """Minimal QuickTime movie that starts with mdat instead of ftyp."""
    return b"\x00\x00\x00\x20mdat" + b"\x00" * 24


ROUTER_SOURCE = ROOT / "services" / "media_service" / "router.py"

# The full metadata includes Postgres-only JSONB columns (website_builder_sites) that
# SQLite cannot render; mirror the other repo tests by creating just the
# tables the gallery exercises (plus their FK dependencies).
GALLERY_TABLES = [
    t
    for t in Base.metadata.sorted_tables
    if not any(col.type.__class__.__name__ == "JSONB" for col in t.columns)
]


def seed(db: Session):
    db.add_all(
        [
            School(
                school_id=1, name="Test School",
                address="1 Main Rd", pincode="400001",
                city="Mumbai", state="MH", country="India",
                primary_contact="+9199", primary_email="one@example.com",
            ),
            Media(
                media_id=1,
                school_id=1,
                class_id=None,
                title="Annual day practice",
                posted_by="Ms. Dora",
                uploader_user_id=4,
                file_url="/api/v1/media/files/image_a.jpg",
                media_kind="image",
            ),
            Media(
                media_id=2,
                school_id=1,
                class_id=5,
                title="Science fair setup",
                posted_by="Mr. Tripathi",
                uploader_user_id=7,
                file_url="/api/v1/media/files/video_a.mp4",
                media_kind="video",
            ),
            # Predates uploader_user_id: must stay admin-only, never guessed at.
            Media(
                media_id=5,
                school_id=1,
                title="Legacy unattributed upload",
                posted_by="Mr. Tripathi",
                uploader_user_id=None,
                file_url="/api/v1/media/files/image_legacy.jpg",
                media_kind="image",
            ),
            Media(
                media_id=3,
                school_id=2,
                title="Other school",
                posted_by="S2 Admin",
                file_url="/api/v1/media/files/image_b.jpg",
                media_kind="image",
            ),
            Media(
                media_id=4,
                school_id=1,
                title="Removed entry",
                posted_by="Ms. Dora",
                is_active=False,
                file_url="/api/v1/media/files/image_c.jpg",
                media_kind="image",
            ),
            Staff(staff_id=9, school_id=1, name="Ms. Dora", role="Other"),
            Staff(staff_id=7, school_id=1, name="Mr. Tripathi", role="Teacher",
                  person_type="teacher", phone="12345"),
        ]
    )
    db.commit()


def tearDownModule():
    for engine in _ENGINES:
        engine.dispose()


def _teacher(user_id):
    return CurrentUser(user_id=user_id, role="teacher", school_id=1, linked_person_id=7)


def _admin(user_id=4):
    return CurrentUser(user_id=user_id, role="admin", school_id=1)


def _subadmin(user_id=8):
    return CurrentUser(user_id=user_id, role="subadmin", school_id=1)


def _other_school_admin():
    return CurrentUser(user_id=8, role="admin", school_id=2)


class MediaGalleryRepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        _ENGINES.append(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    def setUp(self):
        Base.metadata.drop_all(self.engine, tables=GALLERY_TABLES)
        Base.metadata.create_all(self.engine, tables=GALLERY_TABLES)
        self.session = self.Session()
        seed(self.session)

    def tearDown(self):
        self.session.close()

    def test_create_media_persists_file_and_kind(self):
        created = repo.create_media(
            self.session,
            1,
            {
                "title": "Fun day",
                "posted_by": "Ms. Dora",
                "class_id": None,
                "file_url": "/api/v1/media/files/image_x.jpg",
                "media_kind": "image",
            },
        )
        self.assertEqual(created.school_id, 1)
        self.assertEqual(created.title, "Fun day")
        self.assertEqual(created.file_url, "/api/v1/media/files/image_x.jpg")
        self.assertEqual(created.media_kind, "image")

    def test_media_read_surfaces_created_at(self):
        """MediaRead exposes created_at so gallery albums can display timestamps."""
        created = repo.create_media(
            self.session,
            1,
            {
                "title": "Timestamped photo",
                "posted_by": "Ms. Dora",
                "class_id": None,
                "file_url": "/api/v1/media/files/img.png",
                "media_kind": "image",
            },
        )
        read = MediaRead.model_validate(created)
        self.assertIsNotNone(read.created_at)
        self.assertIsInstance(read.created_at, datetime)

    def test_list_media_scopes_to_school_and_skips_inactive(self):
        rows = repo.list_media(self.session, 1)
        ids = {m.media_id for m in rows}
        self.assertEqual(ids, {1, 2, 5})
        self.assertNotIn(3, ids)
        self.assertNotIn(4, ids)

    def test_list_media_filters_by_class(self):
        rows = repo.list_media(self.session, 1, class_id=5)
        self.assertEqual([m.media_id for m in rows], [2])

    def test_delete_media_soft_deletes_in_school(self):
        removed = repo.delete_media(self.session, 1, 1, _admin())
        self.assertFalse(removed.is_active)
        remaining = {m.media_id for m in repo.list_media(self.session, 1)}
        self.assertNotIn(1, remaining)

    def test_delete_media_rejects_other_school(self):
        with self.assertRaises(NotFoundError):
            repo.delete_media(self.session, 1, 3, _admin())

    def test_staff_can_delete_own_upload(self):
        removed = repo.delete_media(self.session, 1, 2, _teacher(7))
        self.assertFalse(removed.is_active)
        self.assertEqual(removed.media_id, 2)

    def test_staff_cannot_delete_colleagues_upload(self):
        """The core staff rule: ownership, not role, decides."""
        with self.assertRaises(ForbiddenError):
            repo.delete_media(self.session, 1, 1, _teacher(7))
        self.assertTrue(self.session.get(Media, 1).is_active)

    def test_admin_can_delete_any_media_in_own_school(self):
        removed = repo.delete_media(self.session, 1, 2, _admin())
        self.assertFalse(removed.is_active)

    def test_admin_cannot_delete_media_in_other_school(self):
        """school_id filtering must win over the admin role."""
        with self.assertRaises(NotFoundError):
            repo.delete_media(self.session, 1, 3, _other_school_admin())

    def test_staff_cannot_delete_legacy_unattributed_media(self):
        """Rows with no uploader stay admin-only instead of being guessed at."""
        with self.assertRaises(ForbiddenError):
            repo.delete_media(self.session, 1, 5, _teacher(7))
        self.assertTrue(self.session.get(Media, 5).is_active)

    def test_staff_can_edit_own_upload(self):
        media = repo.get_media_for_write(self.session, 1, 2, _teacher(7))
        updated = repo.update_media(self.session, 2, media, title="Science fair winners")
        self.assertEqual(updated.title, "Science fair winners")

    def test_staff_cannot_edit_colleagues_upload(self):
        with self.assertRaises(ForbiddenError):
            repo.get_media_for_write(self.session, 1, 1, _teacher(7))

    def test_admin_can_edit_any_media_in_own_school(self):
        media = repo.get_media_for_write(self.session, 1, 2, _admin())
        updated = repo.update_media(self.session, 2, media, title="Corrected caption")
        self.assertEqual(updated.title, "Corrected caption")

    def test_update_media_clears_class_only_when_requested(self):
        """None is a real value (clear the class), so edits are explicit."""
        media = repo.get_media_for_write(self.session, 1, 2, _admin())
        repo.update_media(self.session, 2, media, title="Class kept")
        self.assertEqual(self.session.get(Media, 2).class_id, 5)

        media = repo.get_media_for_write(self.session, 1, 2, _admin())
        repo.update_media(self.session, 2, media, class_id=None, set_class_id=True)
        self.assertIsNone(self.session.get(Media, 2).class_id)

    def test_get_media_for_write_rejects_inactive_row(self):
        with self.assertRaises(NotFoundError):
            repo.get_media_for_write(self.session, 1, 4, _admin())

    def test_media_read_exposes_uploader_user_id(self):
        read = MediaRead.model_validate(self.session.get(Media, 2))
        self.assertEqual(read.uploader_user_id, 7)
        self.assertIsNone(MediaRead.model_validate(self.session.get(Media, 5)).uploader_user_id)

    def test_resolve_poster_admin_staff_name(self):
        current_user = CurrentUser(user_id=1, role="admin", school_id=1, linked_person_id=9)
        self.assertEqual(repo.resolve_poster_name(self.session, current_user), "Ms. Dora")

    def test_resolve_poster_admin_fallback(self):
        current_user = CurrentUser(user_id=1, role="admin", school_id=1)
        self.assertEqual(repo.resolve_poster_name(self.session, current_user), "School Admin")

    def test_resolve_poster_teacher_name(self):
        current_user = CurrentUser(user_id=1, role="teacher", school_id=1, linked_person_id=7)
        self.assertEqual(repo.resolve_poster_name(self.session, current_user), "Mr. Tripathi")

    def test_resolve_poster_unlinked_teacher_raises(self):
        current_user = CurrentUser(user_id=1, role="teacher", school_id=1)
        with self.assertRaises(ForbiddenError):
            repo.resolve_poster_name(self.session, current_user)

    def test_list_media_orders_newest_first(self):
        base = datetime(2026, 9, 1, 9, 0)
        self.session.add_all(
            [
                Media(media_id=10, school_id=1, title="Oldest", posted_by="X",
                      file_url="/api/v1/media/files/image_a.jpg", media_kind="image",
                      created_at=base),
                Media(media_id=11, school_id=1, title="Middle", posted_by="X",
                      file_url="/api/v1/media/files/image_b.jpg", media_kind="image",
                      created_at=base + timedelta(minutes=5)),
                Media(media_id=12, school_id=1, title="Newest", posted_by="X",
                      file_url="/api/v1/media/files/video_c.mp4", media_kind="video",
                      created_at=base + timedelta(minutes=10)),
            ]
        )
        self.session.commit()
        titles = [m.title for m in repo.list_media(self.session, 1)]
        self.assertLess(titles.index("Newest"), titles.index("Middle"))
        self.assertLess(titles.index("Middle"), titles.index("Oldest"))

    def test_delete_media_is_idempotent(self):
        repo.delete_media(self.session, 1, 1, _admin())
        with self.assertRaises(NotFoundError):
            repo.delete_media(self.session, 1, 1, _admin())

    def test_resolve_poster_inactive_teacher_raises(self):
        teacher = self.session.query(Staff).filter_by(staff_id=7).one()
        teacher.is_active = False
        self.session.commit()
        current_user = CurrentUser(user_id=1, role="teacher", school_id=1, linked_person_id=7)
        with self.assertRaises(ForbiddenError):
            repo.resolve_poster_name(self.session, current_user)

    def test_resolve_poster_inactive_staff_falls_back(self):
        staff = self.session.query(Staff).filter_by(staff_id=9).one()
        staff.is_active = False
        self.session.commit()
        current_user = CurrentUser(user_id=1, role="admin", school_id=1, linked_person_id=9)
        self.assertEqual(repo.resolve_poster_name(self.session, current_user), "School Admin")


class MediaStorageTests(unittest.TestCase):
    def test_video_and_image_types_are_allowed(self):
        self.assertIn("video/mp4", ALLOWED_VIDEO_TYPES)
        self.assertIn("video/webm", ALLOWED_VIDEO_TYPES)
        self.assertIn("video/quicktime", ALLOWED_VIDEO_TYPES)
        self.assertIn("image/jpeg", ALLOWED_MEDIA_TYPES)
        self.assertIn("image/png", ALLOWED_MEDIA_TYPES)

    def test_video_content_validation_checks_real_headers(self):
        validate_media_content(mp4_bytes(), "video/mp4")
        # EBML header (id 1A45DFA3, size 7) containing DocType (4282, size 4).
        validate_media_content(b"\x1a\x45\xdf\xa3\x87\x42\x82\x84webm", "video/webm")
        with self.assertRaises(ValueError):
            validate_media_content(b"plain text with ftyp inside", "video/mp4")
        with self.assertRaises(ValueError):
            validate_media_content(b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01matroska", "video/webm")
        # "webm" as a substring of an unrelated element is not a DocType.
        with self.assertRaises(ValueError):
            validate_media_content(b"\x1a\x45\xdf\xa3\x8b\x42\x86\x88not_webm", "video/webm")

    def test_quicktime_allows_mov_without_ftyp_but_rejects_unrelated_bytes(self):
        validate_media_content(mov_without_ftyp(), "video/quicktime")
        # A branded MOV still goes through the strict ISO-BMFF ftyp check.
        validate_media_content(
            b"\x00\x00\x00\x18ftypqt  \x00\x00\x00\x00qt  isom", "video/quicktime"
        )
        for payload in (b"just a text file", b"\x00\x00\x00\x10junkabcd\x00\x00\x00\x00"):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                validate_media_content(payload, "video/quicktime")
        # MP4 remains strict: a bare moov/mdat header is not an MP4.
        with self.assertRaises(ValueError):
            validate_media_content(mov_without_ftyp(), "video/mp4")

    def test_save_media_stores_video_and_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                video_name = save_media(b"\x00" * 16, "video/mp4", school_id=1, school_name="Test School")
                image_name = save_media(b"\x00" * 16, "image/png", school_id=1, school_name="Test School")
                self.assertTrue(video_name.startswith("video_"))
                self.assertTrue(video_name.endswith(".mp4"))
                self.assertTrue(image_name.startswith("image_"))
                self.assertTrue(image_name.endswith(".png"))
                # School-scoped directory: <tmp>/1-test-school/videos/<filename>
                school_dir = Path(tmp) / "1-test-school"
                self.assertTrue((school_dir / "videos" / video_name).is_file())
                self.assertTrue((school_dir / "images" / image_name).is_file())

    def test_save_media_rejects_unknown_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                with self.assertRaises(ValueError):
                    save_media(b"\x00" * 16, "application/pdf", school_id=1, school_name="Test School")

    def test_save_media_maps_mov_quicktime(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                name = save_media(b"\x00" * 8, "video/quicktime", school_id=1, school_name="Test School")
                self.assertTrue(name.startswith("video_"))
                self.assertTrue(name.endswith(".mov"))

    def test_save_media_rejects_oversize_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                with self.assertRaisesRegex(ValueError, "5 MB"):
                    save_media(b"\x00" * (settings.UPLOAD_MAX_BYTES + 1), "image/png", school_id=1, school_name="Test School")

    def test_save_media_sanitizes_school_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                name = save_media(b"\x00" * 4, "video/mp4", school_id=42, school_name="My School!!")
                self.assertTrue(name.startswith("video_"))
                self.assertTrue(name.endswith(".mp4"))
                # School directory should be sanitized: 42-my-school
                school_dir = Path(tmp) / "42-my-school"
                self.assertTrue((school_dir / "videos" / name).is_file())

    def test_media_type_for_filename_maps_extensions(self):
        self.assertEqual(media_type_for_filename("a.jpg"), "image/jpeg")
        self.assertEqual(media_type_for_filename("a.png"), "image/png")
        self.assertEqual(media_type_for_filename("a.mp4"), "video/mp4")
        self.assertEqual(media_type_for_filename("a.mov"), "video/quicktime")
        self.assertIsNone(media_type_for_filename("a.txt"))

    def test_resolve_upload_path_rejects_traversal_and_separators(self):
        for bad in ("../x.png", "dir/x.png", "a/../b.png", "a\\b.png", "..%2Fx.png"):
            with self.assertRaises(FileNotFoundError):
                resolve_upload_path(bad)

    def test_resolve_upload_path_finds_school_scoped_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                name = save_media(b"\x00" * 4, "image/png", school_id=7, school_name="Alpha School")
                school_dir = Path(tmp) / "7-alpha-school" / "images"
                self.assertTrue((school_dir / name).is_file())
                found = resolve_upload_path(name, school_id=7, school_name="Alpha School", category="images")
                self.assertEqual(found, school_dir / name)

    def test_resolve_upload_path_finds_legacy_flat_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                # Simulate legacy flat file at old media root/images/name
                old_flat = Path(tmp).parent / "images"
                old_flat.mkdir(parents=True, exist_ok=True)
                legacy_name = "legacy_file.png"
                (old_flat / legacy_name).write_bytes(b"\x00" * 4)
                found = resolve_upload_path(legacy_name)
                self.assertEqual(found, old_flat / legacy_name)

    def test_delete_stored_media_removes_referenced_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                name = save_media(b"\x00" * 4, "image/png", school_id=3, school_name="Del School")
                self.assertTrue(delete_stored_media(f"/api/v1/media/files/{name}", school_id=3, school_name="Del School", category="images"))
                school_dir = Path(tmp) / "3-del-school"
                self.assertFalse((school_dir / "images" / name).exists())

    def test_delete_stored_media_is_forgiving(self):
        """Cleanup runs after the row is committed, so it must never raise."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                # Already gone, never ours, a traversal attempt, and no url.
                self.assertFalse(delete_stored_media("/api/v1/media/files/missing.png", school_id=1, school_name="Test School", category="images"))
                self.assertFalse(delete_stored_media("/uploads/school/logo.png", school_id=1, school_name="Test School", category="images"))
                self.assertFalse(delete_stored_media("/api/v1/media/files/../.env", school_id=1, school_name="Test School", category="images"))
                self.assertFalse(delete_stored_media(None, school_id=1, school_name="Test School", category="images"))
                self.assertFalse(delete_stored_media("", school_id=1, school_name="Test School", category="images"))

    def test_media_read_schema_exposes_file_fields(self):
        row = Media(media_id=5, school_id=1, class_id=None, title="T", posted_by="P",
                    file_url="/api/v1/media/files/image_x.png", media_kind="image")
        view = MediaRead.model_validate(row)
        self.assertEqual(view.media_id, 5)
        self.assertEqual(view.file_url, "/api/v1/media/files/image_x.png")
        self.assertEqual(view.media_kind, "image")
        self.assertIsNone(view.class_id)
        query = parse_qs(urlparse(view.preview_url).query)
        self.assertTrue(
            verify_media_signature(query["token"][0], query["expires"][0], 5, 1)
        )


class MediaRouterContractTests(unittest.TestCase):
    def _routes(self):
        tree = ast.parse(ROUTER_SOURCE.read_text(encoding="utf-8"))
        routes = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and getattr(dec.func.value, "id", None) == "router"
                    ):
                        path = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else None
                        routes.append((dec.func.attr, path))
        return routes

    def test_endpoints_cover_upload_list_serve_update_delete(self):
        routes = self._routes()
        self.assertIn(("post", ""), routes)
        self.assertIn(("get", ""), routes)
        self.assertIn(("get", "/files/{filename}"), routes)
        self.assertIn(("get", "/files/{file_path:path}"), routes)
        self.assertIn(("patch", "/{media_id}"), routes)
        self.assertIn(("delete", "/{media_id}"), routes)

    def test_gateway_forwards_media_segment_to_media_service(self):
        gateway = (ROOT / "gateway" / "main.py").read_text(encoding="utf-8")
        self.assertIn('"media": "media"', gateway)
        config = (ROOT / "common" / "config.py").read_text(encoding="utf-8")
        self.assertIn('"media": "http://127.0.0.1:8016"', config)

    def test_communication_service_no_longer_owns_media(self):
        router = (ROOT / "services" / "communication_service" / "router.py").read_text(encoding="utf-8")
        self.assertNotIn('router.post("/media"', router)
        self.assertNotIn('router.get("/media"', router)

    def _route_by(self, method, path):
        tree = ast.parse(ROUTER_SOURCE.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and getattr(dec.func.value, "id", None) == "router"
                    ):
                        p = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else None
                        if dec.func.attr == method and p == path:
                            return node
        self.fail(f"route {method} {path} not found")

    def _dep_roles(self, func):
        roles, school_scope = set(), False
        for node in ast.walk(func):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Depends":
                arg = node.args[0] if node.args else None
                if isinstance(arg, ast.Name) and arg.id == "require_school_scope":
                    school_scope = True
                elif isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name):
                    if arg.func.id == "require_role":
                        roles.add(tuple(a.value for a in arg.args if isinstance(a, ast.Constant)))
        return roles, school_scope

    def test_role_guards_are_pinned_per_endpoint(self):
        upload_roles, upload_scope = self._dep_roles(self._route_by("post", ""))
        self.assertEqual(upload_roles, {("teacher", "admin", "staff")})
        self.assertTrue(upload_scope)

        list_roles, list_scope = self._dep_roles(self._route_by("get", ""))
        self.assertEqual(list_roles, {("parent", "teacher", "admin", "staff")})
        self.assertTrue(list_scope)

        delete_roles, delete_scope = self._dep_roles(self._route_by("delete", "/{media_id}"))
        self.assertEqual(delete_roles, {("teacher", "admin", "staff")})
        self.assertTrue(delete_scope)

        update_roles, update_scope = self._dep_roles(self._route_by("patch", "/{media_id}"))
        self.assertEqual(update_roles, {("teacher", "admin", "staff")})
        self.assertTrue(update_scope)

    def test_parent_is_excluded_from_writes(self):
        """Parents browse the gallery read-only; they must not reach a write."""
        write_routes = {("post", ""), ("patch", "/{media_id}"), ("delete", "/{media_id}")}
        for method, path in self._routes():
            if (method, path) not in write_routes:
                continue
            roles, _ = self._dep_roles(self._route_by(method, path))
            for allowed in roles:
                self.assertNotIn("parent", allowed, f"{method} {path} must exclude parents")

    def test_upload_forms_and_responses_are_pinned(self):
        serve = self._route_by("get", "/files/{filename}")
        # Serving media files needs a DB session to resolve school-scoped file
        # paths, but must remain publicly readable (no role-based auth).
        deps = [n for n in ast.walk(serve)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "Depends"]
        dep_names = [ast.dump(d.args[0]) if d.args else str(d) for d in deps]
        self.assertTrue(
            any("get_db" in d for d in dep_names),
            "served media files need a DB session to resolve school-scoped paths"
        )
        self.assertTrue(all("get_db" in d for d in dep_names),
                        "served media files must only depend on DB session, not auth")

        src = ROUTER_SOURCE.read_text(encoding="utf-8")
        self.assertIn('title: str = Form(...)', src)
        self.assertIn('class_id: int | None = Form(default=None)', src)
        self.assertIn('file: UploadFile = File(...)', src)
        self.assertIn('class_id: int | None = Query(default=None)', src)
        self.assertIn('@router.post("", response_model=MediaRead, status_code=201)', src)
        self.assertIn('@router.get("", response_model=list[MediaRead])', src)
        self.assertIn('@router.delete("/{media_id}", response_model=MediaRead)', src)
        self.assertIn('@router.patch("/{media_id}", response_model=MediaRead)', src)
        self.assertIn('file: UploadFile | None = File(default=None)', src)

    def test_upload_records_uploader_from_session(self):
        """Ownership must come from the authenticated user, not the request."""
        src = ROUTER_SOURCE.read_text(encoding="utf-8")
        self.assertIn('"uploader_user_id": current_user.user_id', src)
        # upload_media must not accept uploader_user_id as a client-supplied field.
        upload_body = src.split("def upload_media", 1)[1].split("@router.get", 1)[0]
        self.assertNotIn("uploader_user_id: ", upload_body)


class FakeUpload:
    """Minimal stand-in for FastAPI's UploadFile — only what the handler reads."""

    def __init__(self, data, content_type, filename="upload"):
        self._data = data
        self.content_type = content_type
        self.filename = filename

    async def read(self, size=-1):
        return self._data if size < 0 else self._data[:size]


class MediaRouterHandlerTests(unittest.TestCase):
    """Execute the media router's request handlers end-to-end (validation and
    guards happen in FastAPI at call time; handlers are invoked directly here,
    mirroring how the auth-service tests drive their router)."""

    @classmethod
    def setUpClass(cls):
        # The service uses bare `import repository` / `from schemas import ...`,
        # which collide with top-level names left by other services in the same
        # test run — evict and restore them around a fresh import.
        sys.path.insert(0, str(ROOT / "services" / "media_service"))
        cls._saved = {name: sys.modules.pop(name, None) for name in ("router", "schemas", "repository")}
        try:
            import router  # noqa: F401
            cls.router = router
        except Exception:
            for name, mod in cls._saved.items():
                if mod is not None:
                    sys.modules[name] = mod
            raise
        cls.engine = create_engine("sqlite://")
        _ENGINES.append(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    @classmethod
    def tearDownClass(cls):
        for name, mod in cls._saved.items():
            if mod is not None:
                sys.modules[name] = mod
        sys.path.pop(0)

    def setUp(self):
        Base.metadata.drop_all(self.engine, tables=GALLERY_TABLES)
        Base.metadata.create_all(self.engine, tables=GALLERY_TABLES)
        self.session = self.Session()
        seed(self.session)

    def tearDown(self):
        self.session.close()

    def test_resource_routes_are_registered_before_dynamic_media_id_route(self):
        included = self.router.router.routes[0]
        self.assertEqual(included.original_router.prefix, "/resources")
        self.assertLess(
            self.router.router.routes.index(included),
            next(i for i, route in enumerate(self.router.router.routes)
                 if getattr(route, "path", None) == "/media/{media_id}"),
        )

    def test_managed_gallery_album_get_precedes_parameterized_album_mutations(self):
        routes = self.router.router.routes
        managed_index = next(
            i for i, route in enumerate(routes)
            if getattr(route, "path", None) == "/media/gallery/albums/managed"
        )
        parameterized_indices = [
            i for i, route in enumerate(routes)
            if getattr(route, "path", None) == "/media/gallery/albums/{album_id}"
        ]
        self.assertTrue(parameterized_indices)
        self.assertLess(managed_index, min(parameterized_indices))

    def _signed(self, media, key=None):
        """Query parameters for a valid preview of this row's stored key."""
        file_url = f"/api/v1/media/files/{key or Path(media.file_url).name}"
        url = signed_media_url(media.media_id, media.school_id, file_url, expires_in=60)
        query = parse_qs(urlparse(url).query)
        return {"expires": query["expires"][0], "token": query["token"][0]}

    def _upload(self, data, content_type, title="Sports day", class_id=None, role="teacher"):
        user = CurrentUser(user_id=7, role=role, school_id=1, linked_person_id=7 if role == "teacher" else 9)
        return self.router.upload_media(
            title=title,
            class_id=class_id,
            file=FakeUpload(data, content_type),
            db=self.session,
            school_id=1,
            current_user=user,
        )

    def _school_dir(self, tmp: Path, school_id: int, school_name: str, category: str) -> Path:
        """Return the school-scoped directory for a given category."""
        return tmp / f"{school_id}-{self._slugify(school_name)}" / category

    def _school_name(self, school_id: int) -> str:
        school = self.session.query(School).filter(School.school_id == school_id).first()
        return school.name if school else ""

    def _slugify(self, name: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "-", name.strip()).strip("-").lower() or "school"

    def test_upload_image_round_trips_to_file_and_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = asyncio.run(self._upload(png_bytes(), "image/png"))
                self.assertEqual(media.title, "Sports day")
                self.assertEqual(media.media_kind, "image")
                self.assertEqual(media.posted_by, "Mr. Tripathi")
                self.assertTrue(media.file_url.startswith("/api/v1/media/files/image_gallery_"))
                self.assertTrue(media.file_url.endswith(".png"))
                # Pillow 13 requires a sequence for Image.open(formats=...);
                # a valid image must still get a generated thumbnail.
                self.assertTrue(media.thumbnail_url)
                self.assertTrue(media.thumbnail_url.endswith("_thumb.jpg"))
                # File stored in school-scoped directory (school_id=1, name="Test School" -> slug "test-school")
                sdir = self._school_dir(Path(tmp), 1, self._school_name(1), "images")
                self.assertTrue((sdir / Path(media.file_url).name).is_file())

                response = self.router.serve_media_file(
                    Path(media.file_url).name, db=self.session, **self._signed(media)
                )
                self.assertEqual(response.media_type, "image/png")
                self.assertTrue(Path(response.path).is_file())

    def test_upload_video_sets_kind_and_serves_video_mime(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = asyncio.run(self._upload(mp4_bytes(), "video/quicktime", title="Assembly clip"))
                self.assertEqual(media.media_kind, "video")
                self.assertTrue(media.file_url.endswith(".mov"))
                response = self.router.serve_media_file(
                    Path(media.file_url).name, db=self.session, **self._signed(media)
                )
                self.assertEqual(response.media_type, "video/quicktime")

    def test_serve_finds_file_after_school_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = asyncio.run(self._upload(png_bytes(), "image/png"))
                old_dir = self._school_dir(Path(tmp), 1, "Test School", "images")
                old_file = old_dir / Path(media.file_url).name
                self.assertTrue(old_file.is_file())

                school = self.session.query(School).filter(School.school_id == 1).one()
                school.name = "Renamed School"
                self.session.commit()

                response = self.router.serve_media_file(
                    Path(media.file_url).name, db=self.session, **self._signed(media)
                )
                self.assertEqual(response.media_type, "image/png")
                self.assertEqual(Path(response.path), old_file)

    def test_authenticated_management_preview_is_owner_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = asyncio.run(self._upload(png_bytes(), "image/png"))
                media.visibility = "private"
                self.session.commit()
                with self.assertRaises(ForbiddenError):
                    self.router.authenticated_media_file(
                        media.media_id, db=self.session, school_id=1,
                        current_user=CurrentUser(user_id=8, role="teacher", school_id=1, linked_person_id=8),
                    )
                response = self.router.authenticated_media_file(
                    media.media_id, db=self.session, school_id=1,
                    current_user=CurrentUser(user_id=7, role="teacher", school_id=1, linked_person_id=7),
                )
                self.assertEqual(response.media_type, "image/png")

    def test_upload_rejects_class_outside_school(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                with self.assertRaisesRegex(AppError, "Class is not valid"):
                    asyncio.run(self._upload(png_bytes(), "image/png", class_id=5))

    def test_resource_upload_is_owned_and_private_download_is_guarded(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)), patch.object(settings, "UPLOAD_LOCAL_PATH", tmp):
                teacher = CurrentUser(user_id=7, role="teacher", school_id=1, linked_person_id=7)
                resource = asyncio.run(resources_api.upload_resource(
                    title="Study Notes", category="Study Notes",
                    file=FakeUpload(b"%PDF-1.7\nresource", "application/pdf", "../notes.pdf"),
                    description=None, subject_id=None, class_id=None,
                    academic_year_id=None, visibility="private", db=self.session,
                    school_id=1, user=teacher,
                ))
                self.assertEqual(resource.uploader_user_id, 7)
                self.assertEqual(resource.original_filename, "notes.pdf")
                with self.assertRaises(ForbiddenError):
                    resources_api.resource_details(
                        resource.resource_id, db=self.session, school_id=1,
                        user=CurrentUser(user_id=8, role="teacher", school_id=1, linked_person_id=8),
                    )
                response = resources_api.download_resource(
                    resource.resource_id, db=self.session, school_id=1, user=teacher,
                )
                self.assertTrue(Path(response.path).is_file())

    def test_resource_post_commit_refresh_failure_keeps_committed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)), patch.object(settings, "UPLOAD_LOCAL_PATH", tmp), patch.object(self.session, "refresh", side_effect=RuntimeError("refresh failed")):
                teacher = CurrentUser(user_id=7, role="teacher", school_id=1, linked_person_id=7)
                with self.assertRaisesRegex(RuntimeError, "refresh failed"):
                    asyncio.run(resources_api.upload_resource(
                        title="Study Notes", category="Study Notes",
                        file=FakeUpload(b"%PDF-1.7\nresource", "application/pdf", "notes.pdf"),
                        description=None, subject_id=None, class_id=None,
                        academic_year_id=None, visibility="private", db=self.session,
                        school_id=1, user=teacher,
                    ))
                resource = self.session.query(LearningResource).filter_by(title="Study Notes").one()
                self.assertTrue((Path(tmp) / "1-test-school" / "documents" / resource.file_url).is_file())

    def test_upload_rejects_non_media_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                with self.assertRaises(AppError):
                    asyncio.run(self._upload(b"%PDF-1.4", "application/pdf"))

    def test_upload_rejects_oversize_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                with self.assertRaisesRegex(AppError, "5 MB"):
                    asyncio.run(self._upload(b"\x00" * (settings.UPLOAD_MAX_BYTES + 1), "image/png"))

    def test_list_handler_scopes_to_school(self):
        by_parent = CurrentUser(user_id=3, role="parent", school_id=1)
        rows = self.router.list_media(class_id=None, db=self.session, school_id=1, current_user=by_parent)
        ids = {m.media_id for m in rows}
        self.assertEqual(ids, {1, 2, 5})

    def test_list_handler_filters_by_class(self):
        rows = self.router.list_media(class_id=5, db=self.session, school_id=1,
                                      current_user=CurrentUser(user_id=3, role="parent", school_id=1))
        self.assertEqual([m.media_id for m in rows], [2])

    def test_parent_and_teacher_lists_respect_gallery_visibility(self):
        hidden_album = GalleryAlbum(
            school_id=1, title="Private rehearsal",
            visibility="private", publication_status="draft",
        )
        visible_album = GalleryAlbum(
            school_id=1, title="Published album",
            visibility="parents", publication_status="published",
        )
        self.session.add_all([hidden_album, visible_album])
        self.session.commit()
        self.session.add_all(
            [
                Media(
                    media_id=20, school_id=1, title="Hidden album item",
                    posted_by="X", file_url="/api/v1/media/files/hidden.png",
                    media_kind="image", album_id=hidden_album.album_id,
                ),
                Media(
                    media_id=21, school_id=1, title="Visible album item",
                    posted_by="X", file_url="/api/v1/media/files/visible.png",
                    media_kind="image", album_id=visible_album.album_id,
                ),
            ]
        )
        self.session.commit()

        parent_ids = {
            m.media_id
            for m in self.router.list_media(
                class_id=None, db=self.session, school_id=1,
                current_user=CurrentUser(user_id=3, role="parent", school_id=1),
            )
        }
        self.assertNotIn(20, parent_ids)
        self.assertIn(21, parent_ids)

        for role, user_id in (("teacher", 7), ("admin", 4), ("staff", 9)):
            with self.subTest(role=role):
                staff_ids = {
                    m.media_id
                    for m in self.router.list_media(
                        class_id=None, db=self.session, school_id=1,
                        current_user=(_teacher(user_id) if role == "teacher" else CurrentUser(
                            user_id=user_id, role=role, school_id=1
                        )),
                    )
                }
                if role == "admin":
                    self.assertIn(20, staff_ids)
                    self.assertIn(21, staff_ids)
                else:
                    self.assertNotIn(20, staff_ids)
                    if role == "teacher":
                        self.assertIn(21, staff_ids)
                        self.assertNotIn(20, staff_ids)
                    else:
                        self.assertNotIn(21, staff_ids)

    def test_parent_list_hides_draft_and_staff_rows_without_albums(self):
        # The album predicate cannot protect standalone rows, so the parent
        # path must check the row's own publication state and visibility too.
        self.session.add_all(
            [
                Media(
                    media_id=30, school_id=1, title="Staff only", posted_by="X",
                    file_url="/api/v1/media/files/staff.png", media_kind="image",
                    visibility="staff", publication_status="published",
                ),
                Media(
                    media_id=31, school_id=1, title="Unpublished", posted_by="X",
                    file_url="/api/v1/media/files/draft.png", media_kind="image",
                    visibility="parents", publication_status="draft",
                ),
                Media(
                    media_id=32, school_id=1, title="Published", posted_by="X",
                    file_url="/api/v1/media/files/public.png", media_kind="image",
                    visibility="parents", publication_status="published",
                ),
            ]
        )
        self.session.commit()

        parent_ids = {
            m.media_id
            for m in self.router.list_media(
                class_id=None, db=self.session, school_id=1,
                current_user=CurrentUser(user_id=3, role="parent", school_id=1),
            )
        }
        self.assertEqual(parent_ids, {1, 2, 5, 32})

        staff_ids = {
            m.media_id
            for m in self.router.list_media(
                class_id=None, db=self.session, school_id=1, current_user=_teacher(7)
            )
        }
        self.assertEqual(staff_ids, {1, 2, 5, 32})

    def test_delete_handler_soft_deletes_and_second_delete_404s(self):
        admin = _admin()
        removed = self.router.delete_media(media_id=1, db=self.session, school_id=1, current_user=admin)
        self.assertFalse(removed.is_active)
        with self.assertRaises(NotFoundError):
            self.router.delete_media(media_id=1, db=self.session, school_id=1, current_user=admin)

    def test_upload_records_uploader_user_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = asyncio.run(self._upload(png_bytes(), "image/png"))
                self.assertEqual(media.uploader_user_id, 7)
                self.assertEqual(MediaRead.model_validate(media).uploader_user_id, 7)

    def test_update_handler_allows_owner_and_refuses_colleague(self):
        owner = _teacher(7)
        updated = asyncio.run(self.router.update_media(
            media_id=2, title="Sports week", class_id=None, set_class_id=False,
            file=None, db=self.session, school_id=1, current_user=owner,
        ))
        self.assertEqual(updated.title, "Sports week")

        with self.assertRaises(ForbiddenError):
            asyncio.run(self.router.update_media(
                media_id=1, title="Not mine", class_id=None, set_class_id=False,
                file=None, db=self.session, school_id=1, current_user=owner,
            ))

    def test_update_handler_allows_admin_on_colleagues_media(self):
        updated = asyncio.run(self.router.update_media(
            media_id=1, title="Fixed by admin", class_id=None, set_class_id=False,
            file=None, db=self.session, school_id=1, current_user=_admin(),
        ))
        self.assertEqual(updated.title, "Fixed by admin")

    def test_update_handler_rejects_empty_title_and_no_op(self):
        with self.assertRaises(AppError):
            asyncio.run(self.router.update_media(
                media_id=2, title="   ", class_id=None, set_class_id=False,
                file=None, db=self.session, school_id=1, current_user=_teacher(7),
            ))
        with self.assertRaises(AppError):
            asyncio.run(self.router.update_media(
                media_id=2, title=None, class_id=None, set_class_id=False,
                file=None, db=self.session, school_id=1, current_user=_teacher(7),
            ))

    def test_update_handler_replaces_file_and_removes_superseded_file(self):
        """The replaced file is unlinked only after the row stops pointing at it."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                original = asyncio.run(self._upload(png_bytes(), "image/png", title="Before"))
                old_name = Path(original.file_url).name
                sdir = self._school_dir(Path(tmp), 1, self._school_name(1), "images")
                self.assertTrue((sdir / old_name).is_file())

                updated = asyncio.run(self.router.update_media(
                    media_id=original.media_id, title="After", class_id=None,
                    set_class_id=False, file=FakeUpload(mp4_bytes(), "video/mp4"),
                    db=self.session, school_id=1, current_user=_teacher(7),
                ))
                new_name = Path(updated.file_url).name
                self.assertNotEqual(new_name, old_name)
                self.assertEqual(updated.media_kind, "video")
                vdir = self._school_dir(Path(tmp), 1, self._school_name(1), "videos")
                self.assertTrue((vdir / new_name).is_file())
                self.assertFalse((sdir / old_name).exists(), "old file must be unlinked")

    def test_update_handler_keeps_file_when_only_caption_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                original = asyncio.run(self._upload(png_bytes(), "image/png"))
                name = Path(original.file_url).name
                updated = asyncio.run(self.router.update_media(
                    media_id=original.media_id, title="Caption only", class_id=None,
                    set_class_id=False, file=None, db=self.session, school_id=1,
                    current_user=_teacher(7),
                ))
                self.assertEqual(updated.file_url, original.file_url)
                sdir = self._school_dir(Path(tmp), 1, self._school_name(1), "images")
                self.assertTrue((sdir / name).is_file())

    def test_update_handler_rejects_bad_replacement_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = asyncio.run(self._upload(png_bytes(), "image/png"))
                with self.assertRaises(AppError):
                    asyncio.run(self.router.update_media(
                        media_id=media.media_id, title=None, class_id=None,
                        set_class_id=False, file=FakeUpload(b"%PDF", "application/pdf"),
                        db=self.session, school_id=1, current_user=_teacher(7),
                    ))

    def test_update_rejects_oversize_replacement_before_validation_or_save(self):
        original = self.session.query(Media).filter(Media.media_id == 2).one()
        original_url = original.file_url
        with patch.object(self.router, "validate_media_content") as validate, \
                patch.object(self.router, "save_media") as save:
            with self.assertRaisesRegex(AppError, "5 MB"):
                asyncio.run(self.router.update_media(
                    media_id=2, title=None, class_id=None, set_class_id=False,
                    file=FakeUpload(
                        b"\x00" * (settings.UPLOAD_MAX_BYTES + 1), "image/png"
                    ),
                    db=self.session, school_id=1, current_user=_teacher(7),
                ))
            validate.assert_not_called()
            save.assert_not_called()
        self.assertEqual(self.session.get(Media, 2).file_url, original_url)

    def test_multipart_text_limits_are_checked_before_any_file_write(self):
        user = _teacher(7)
        with patch.object(self.router, "save_media") as save:
            with self.assertRaisesRegex(AppError, "150 characters"):
                asyncio.run(self.router.upload_media(
                    title="x" * 151,
                    class_id=None,
                    file=FakeUpload(png_bytes(), "image/png"),
                    db=self.session,
                    school_id=1,
                    current_user=user,
                ))
            with self.assertRaisesRegex(AppError, "500 characters"):
                asyncio.run(self.router.upload_media(
                    title="Valid title",
                    class_id=None,
                    file=FakeUpload(png_bytes(), "image/png"),
                    description="x" * 501,
                    db=self.session,
                    school_id=1,
                    current_user=user,
                ))
            save.assert_not_called()

        with patch.object(self.router, "save_media") as save:
            with self.assertRaisesRegex(AppError, "500 characters"):
                asyncio.run(self.router.update_media(
                    media_id=2,
                    title=None,
                    class_id=None,
                    set_class_id=False,
                    file=FakeUpload(png_bytes(), "image/png"),
                    description="x" * 501,
                    db=self.session,
                    school_id=1,
                    current_user=user,
                ))
            save.assert_not_called()

    def test_upload_does_not_treat_post_commit_refresh_as_failed_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                # The repository commits the media row itself; a later read must
                # not be mistaken for a failed write that needs file cleanup.
                with patch.object(
                    self.session, "refresh", side_effect=RuntimeError("post-commit read failed")
                ):
                    media = asyncio.run(self._upload(png_bytes(), "image/png"))
                sdir = self._school_dir(Path(tmp), 1, "Test School", "images")
                self.assertTrue((sdir / Path(media.file_url).name).is_file())
                self.assertIsNotNone(self.session.get(Media, media.media_id))

    def test_failed_update_cleans_only_the_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                original = asyncio.run(self._upload(png_bytes(), "image/png", title="Before"))
                old_name = Path(original.file_url).name
                sdir = self._school_dir(Path(tmp), 1, "Test School", "images")
                self.assertTrue((sdir / old_name).is_file())

                real_save = self.router.save_media
                saved = []

                def track_save(*args, **kwargs):
                    name = real_save(*args, **kwargs)
                    saved.append(name)
                    return name

                with patch.object(self.router, "save_media", side_effect=track_save), \
                        patch.object(
                            self.router.repo,
                            "update_media",
                            side_effect=RuntimeError("write failed"),
                        ):
                    with self.assertRaises(RuntimeError):
                        asyncio.run(self.router.update_media(
                            media_id=original.media_id,
                            title=None,
                            class_id=None,
                            set_class_id=False,
                            file=FakeUpload(mp4_bytes(), "video/mp4"),
                            db=self.session,
                            school_id=1,
                            current_user=_teacher(7),
                        ))
                self.assertEqual(len(saved), 1)
                vdir = self._school_dir(Path(tmp), 1, "Test School", "videos")
                self.assertFalse((vdir / saved[0]).exists(), "new file must be removed")
                self.assertTrue((sdir / old_name).is_file(), "old file must be kept")
                self.assertEqual(
                    self.session.get(Media, original.media_id).file_url,
                    original.file_url,
                )

    def test_update_keeps_replacement_after_post_commit_read_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                real_save = self.router.save_media
                saved = []

                def track_save(*args, **kwargs):
                    name = real_save(*args, **kwargs)
                    saved.append(name)
                    return name

                with patch.object(self.router, "save_media", side_effect=track_save):
                    with patch.object(
                        self.session,
                        "refresh",
                        side_effect=RuntimeError("post-commit read failed"),
                    ):
                        asyncio.run(self.router.update_media(
                            media_id=2,
                            title=None,
                            class_id=None,
                            set_class_id=False,
                            file=FakeUpload(mp4_bytes(), "video/mp4"),
                            db=self.session,
                            school_id=1,
                            current_user=_teacher(7),
                        ))
                vdir = self._school_dir(Path(tmp), 1, "Test School", "videos")
                self.assertTrue((vdir / saved[0]).is_file())

    def test_update_removes_superseded_nested_legacy_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                legacy_dir = self._school_dir(Path(tmp), 1, "Test School", "images")
                legacy_dir.mkdir(parents=True, exist_ok=True)
                legacy = legacy_dir / "legacy.png"
                legacy.write_bytes(png_bytes())
                media = self.session.query(Media).filter(Media.media_id == 2).one()
                media.file_url = "/api/v1/media/files/1-test-school/images/legacy.png"
                media.media_kind = "image"
                self.session.commit()

                updated = asyncio.run(self.router.update_media(
                    media_id=2,
                    title=None,
                    class_id=None,
                    set_class_id=False,
                    file=FakeUpload(mp4_bytes(), "video/mp4"),
                    db=self.session,
                    school_id=1,
                    current_user=_teacher(7),
                ))
                self.assertFalse(legacy.exists(), "nested legacy file must be unlinked")
                self.assertNotEqual(Path(updated.file_url).name, "legacy.png")

    def test_update_handler_cannot_cross_school(self):
        with self.assertRaises(NotFoundError):
            asyncio.run(self.router.update_media(
                media_id=3, title="Reach across", class_id=None, set_class_id=False,
                file=None, db=self.session, school_id=1, current_user=_admin(),
            ))

    def test_serve_handler_rejects_traversal(self):
        with self.assertRaises(NotFoundError):
            self.router.serve_media_file("../.env", db=self.session)

    def test_signed_preview_stops_working_when_album_is_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                album = GalleryAlbum(
                    school_id=1,
                    title="Sports Day",
                    visibility="parents",
                    publication_status="published",
                )
                self.session.add(album)
                self.session.commit()
                media = self.session.query(Media).filter(Media.media_id == 1).one()
                media.album_id = album.album_id
                self.session.commit()

                images = self._school_dir(Path(tmp), 1, "Test School", "images")
                images.mkdir(parents=True, exist_ok=True)
                (images / "image_a.jpg").write_bytes(png_bytes())

                url = signed_media_url(
                    media.media_id, media.school_id, media.file_url, expires_in=60
                )
                query = parse_qs(urlparse(url).query)
                kwargs = {
                    "filename": "image_a.jpg",
                    "expires": query["expires"][0],
                    "token": query["token"][0],
                    "db": self.session,
                }
                response = self.router.serve_media_file(**kwargs)
                self.assertEqual(response.media_type, "image/jpeg")

                album.publication_status = "draft"
                self.session.commit()
                with self.assertRaises(NotFoundError):
                    self.router.serve_media_file(**kwargs)

    def test_preview_requires_a_complete_matching_signature(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = asyncio.run(self._upload(png_bytes(), "image/png"))
                filename = Path(media.file_url).name
                signed = self._signed(media)
                other = self.session.query(Media).filter(Media.media_id == 2).one()
                forged = signed_media_url(
                    other.media_id, other.school_id, media.file_url, expires_in=60
                )
                forged_query = parse_qs(urlparse(forged).query)

                for kwargs in (
                    {},
                    {"token": signed["token"]},
                    {"expires": signed["expires"]},
                    {"token": forged_query["token"][0], "expires": forged_query["expires"][0]},
                ):
                    with self.subTest(kwargs=sorted(kwargs)), self.assertRaises(NotFoundError):
                        self.router.serve_media_file(filename, db=self.session, **kwargs)

                response = self.router.serve_media_file(
                    filename, db=self.session, **signed
                )
                self.assertEqual(response.media_type, "image/png")

    def test_teacher_signed_preview_can_render_owned_private_draft_and_rechecks_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = self.session.query(Media).filter(Media.media_id == 2).one()
                media.visibility = "private"
                media.publication_status = "draft"
                self.session.commit()
                path = self._school_dir(Path(tmp), 1, "Test School", "videos") / "video_a.mp4"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(mp4_bytes())

                details = self.router.media_details(
                    media.media_id, db=self.session, school_id=1, current_user=_teacher(7)
                )
                query = parse_qs(urlparse(details["preview_url"]).query)
                kwargs = {
                    "filename": "video_a.mp4", "expires": query["expires"][0],
                    "token": query["token"][0], "audience": query["audience"][0],
                    "db": self.session,
                }
                response = self.router.serve_media_file(**kwargs)
                self.assertEqual(response.media_type, "video/mp4")

                media.is_active = False
                self.session.commit()
                with self.assertRaises(NotFoundError):
                    self.router.serve_media_file(**kwargs)

    def test_subadmin_signed_preview_renders_private_draft_media(self):
        """Sub-Admins get the same management preview grant as Admins:
        media_details admits them and the signed file route must accept the
        audience it issued (previously the route only matched literal
        "admin"/"school_admin", so every Sub-Admin preview 404'd)."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = self.session.query(Media).filter(Media.media_id == 2).one()
                media.visibility = "private"
                media.publication_status = "draft"
                self.session.commit()
                path = self._school_dir(Path(tmp), 1, "Test School", "videos") / "video_a.mp4"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(mp4_bytes())

                details = self.router.media_details(
                    media.media_id, db=self.session, school_id=1, current_user=_subadmin()
                )
                query = parse_qs(urlparse(details["preview_url"]).query)
                self.assertEqual(query["audience"][0], "subadmin:8")
                kwargs = {
                    "filename": "video_a.mp4", "expires": query["expires"][0],
                    "token": query["token"][0], "audience": query["audience"][0],
                    "db": self.session,
                }
                response = self.router.serve_media_file(**kwargs)
                self.assertEqual(response.media_type, "video/mp4")

                # A forged audience role that matches no defined role must
                # still be refused even with a valid signature.
                forged = signed_media_url(
                    media.media_id, media.school_id, media.file_url,
                    expires_in=60, audience="school_admin:8",
                )
                forged_query = parse_qs(urlparse(forged).query)
                with self.assertRaises(NotFoundError):
                    self.router.serve_media_file(
                        "video_a.mp4", expires=forged_query["expires"][0],
                        token=forged_query["token"][0],
                        audience=forged_query["audience"][0], db=self.session,
                    )

    def test_album_write_responses_carry_management_metadata(self):
        """Teacher album create/update responses keep the ownership and
        publication fields the portal needs for edit/delete actions; the
        parent read model stays deliberately narrow."""
        from schemas import ParentAlbumRead, GalleryAlbumCreate, GalleryAlbumUpdate

        created = self.router.create_gallery_album(
            payload=GalleryAlbumCreate(
                title="Term Trip", visibility="parents", publication_status="draft",
            ),
            background_tasks=None, db=self.session, school_id=1, current_user=_teacher(7),
        )
        self.assertEqual(created.visibility, "parents")
        self.assertEqual(created.publication_status, "draft")
        self.assertEqual(created.created_by, 7)
        self.assertIsNotNone(created.created_at)
        self.assertIsNone(created.academic_year_id)

        updated = self.router.update_gallery_album(
            album_id=created.album_id,
            payload=GalleryAlbumUpdate(publication_status="published"),
            background_tasks=None, db=self.session, school_id=1, current_user=_teacher(7),
        )
        self.assertEqual(updated.publication_status, "published")
        self.assertEqual(updated.created_by, 7)
        self.assertIsNotNone(updated.created_at)

        self.assertNotIn("visibility", ParentAlbumRead.model_fields)
        self.assertNotIn("created_by", ParentAlbumRead.model_fields)

    def test_admin_mine_gallery_filter_limits_items_and_counts(self):
        result = self.router.teacher_gallery_page(
            q=None, media_kind=None, album_id=None, status=None, mine=True,
            page=1, page_size=100, db=self.session, school_id=1,
            current_user=_admin(4),
        )
        self.assertEqual({item["media_id"] for item in result["items"]}, {1})
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["summary"]["photos"], 1)

    def test_update_survives_invalid_cross_school_cleanup_key(self):
        """Best-effort cleanup of an old key cannot fail a committed PATCH."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = self.session.query(Media).filter(Media.media_id == 2).one()
                old_url = "/api/v1/media/files/2-other-school/images/foreign.png"
                media.file_url = old_url
                media.media_kind = "image"
                self.session.commit()

                updated = asyncio.run(self.router.update_media(
                    media_id=2, title=None, class_id=None, set_class_id=False,
                    file=FakeUpload(mp4_bytes(), "video/mp4"),
                    db=self.session, school_id=1, current_user=_teacher(7),
                ))
                self.assertNotEqual(updated.file_url, old_url)

    def test_nested_legacy_file_url_is_served(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = self.session.query(Media).filter(Media.media_id == 1).one()
                filename = save_media(
                    b"\x89PNG\r\n\x1a\n",
                    "image/png",
                    school_id=1,
                    school_name="Test School",
                )
                nested_key = f"1-test-school/images/{filename}"
                media.file_url = f"/api/v1/media/files/{nested_key}"
                self.session.commit()

                response = self.router.serve_nested_media_file(
                    nested_key, db=self.session, **self._signed(media, nested_key)
                )
                self.assertEqual(response.media_type, "image/png")
                self.assertTrue(Path(response.path).is_file())

    def test_nested_key_cannot_fall_back_to_foreign_flat_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                flat_dir = Path(tmp).parent / "images"
                flat_dir.mkdir(parents=True, exist_ok=True)
                flat_file = flat_dir / "nested_flat_collision.png"
                flat_file.write_bytes(png_bytes())

                nested_key = f"1-test-school/images/{flat_file.name}"
                category_key = f"images/{flat_file.name}"
                media = self.session.query(Media).filter(Media.media_id == 2).one()
                media.file_url = f"/api/v1/media/files/{nested_key}"
                media.media_kind = "image"
                other = self.session.query(Media).filter(Media.media_id == 1).one()
                other.file_url = f"/api/v1/media/files/{category_key}"
                self.session.commit()

                for key, owner in ((nested_key, media), (category_key, other)):
                    with self.subTest(key=key), self.assertRaises(NotFoundError):
                        self.router.serve_nested_media_file(
                            key, db=self.session, **self._signed(owner, key)
                        )

                # Cleanup follows the same rule: replacing the nested item must
                # not unlink a flat file that only shares its basename.
                asyncio.run(self.router.update_media(
                    media_id=2, title=None, class_id=None, set_class_id=False,
                    file=FakeUpload(mp4_bytes(), "video/mp4"),
                    db=self.session, school_id=1, current_user=_teacher(7),
                ))
                self.assertTrue(flat_file.is_file())

    def test_nested_file_paths_are_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                keys = (
                    "1-test-school/images/../../.env",
                    "2-other-school/images/photo.png",
                    "1-test-school/documents/photo.png",
                    "1-test-school/images/nested/photo.png",
                    "1-test-school/images/valid.png",
                )
                # Give every case a visible owning row and a real backing file
                # so a rejection proves the boundary check, not a missing
                # record or file. The school-1 row deliberately points into
                # school 2's directory to exercise cross-school isolation.
                self.session.add_all(
                    [
                        Media(
                            media_id=100 + index,
                            school_id=1,
                            title=f"Boundary case {index}",
                            posted_by="Ms. Dora",
                            file_url=f"/api/v1/media/files/{key}",
                            media_kind="image",
                        )
                        for index, key in enumerate(keys)
                    ]
                )
                self.session.commit()

                (Path(tmp) / ".env").write_bytes(b"secret")
                other_images = self._school_dir(Path(tmp), 2, "Other School", "images")
                other_images.mkdir(parents=True, exist_ok=True)
                (other_images / "photo.png").write_bytes(png_bytes())
                documents = self._school_dir(Path(tmp), 1, "Test School", "documents")
                documents.mkdir(parents=True, exist_ok=True)
                (documents / "photo.png").write_bytes(png_bytes())
                nested = self._school_dir(Path(tmp), 1, "Test School", "images") / "nested"
                nested.mkdir(parents=True, exist_ok=True)
                (nested / "photo.png").write_bytes(png_bytes())
                school_images = self._school_dir(Path(tmp), 1, "Test School", "images")
                school_images.mkdir(parents=True, exist_ok=True)
                (school_images / "valid.png").write_bytes(png_bytes())

                for index, key in enumerate(keys[:-1]):
                    owner = self.session.query(Media).filter(
                        Media.media_id == 100 + index
                    ).one()
                    with self.subTest(key=key), self.assertRaises(NotFoundError):
                        self.router.serve_nested_media_file(
                            key, db=self.session, **self._signed(owner, key)
                        )

                control_owner = self.session.query(Media).filter(
                    Media.media_id == 100 + len(keys) - 1
                ).one()
                control = self.router.serve_nested_media_file(
                    keys[-1], db=self.session, **self._signed(control_owner, keys[-1])
                )
                self.assertEqual(control.media_type, "image/png")
                self.assertTrue(Path(control.path).is_file())

    def test_kind_mapping_tracks_content_type(self):
        self.assertEqual(self.router._media_kind_for("image/png"), "image")
        self.assertEqual(self.router._media_kind_for("video/mp4"), "video")


if __name__ == "__main__":
    unittest.main()
