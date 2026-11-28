"""Tests for the parent gallery redesign.

The media service router uses bare module imports, so its handlers are driven
directly here (the same convention as test_media_gallery.py). Every assertion
starts from a school id resolved by the caller — exactly what
require_school_scope supplies in a real request.
"""
import ast
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import common.storage as storage
from common.dependencies import CurrentUser
from common.exceptions import AppError, ForbiddenError, NotFoundError
from common.models import (
    AcademicYear,
    Base,
    GalleryAlbum,
    GalleryCategory,
    GalleryMediaReport,
    GalleryMediaStudent,
    Media,
    Parent,
    ParentNotification,
    ParentNotificationDelivery,
    ParentNotificationPreference,
    ParentStudent,
    School,
    Student,
    User,
)
from common.storage import save_media, signed_media_url, verify_media_signature

ROOT = Path(__file__).resolve().parents[1]
_MISSING = object()

TABLES = [
    School.__table__,
    User.__table__,
    Parent.__table__,
    Student.__table__,
    ParentStudent.__table__,
    ParentNotificationPreference.__table__,
    ParentNotification.__table__,
    ParentNotificationDelivery.__table__,
    AcademicYear.__table__,
    GalleryCategory.__table__,
    GalleryAlbum.__table__,
    Media.__table__,
    GalleryMediaStudent.__table__,
    GalleryMediaReport.__table__,
]


def parent_user() -> CurrentUser:
    return CurrentUser(
        user_id=101, role="parent", school_id=1, linked_person_id=10
    )


def staff_user() -> CurrentUser:
    return CurrentUser(
        user_id=7, role="teacher", school_id=1, linked_person_id=7
    )


class ParentGalleryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Register cleanup before touching global import state so a failed
        # setup still restores the exact previous module entries.
        names = ("router", "schemas", "repository", "thumbnails")
        cls._saved = {name: sys.modules.get(name, _MISSING) for name in names}
        cls.addClassCleanup(cls._restore_import_state)
        sys.path.insert(0, str(ROOT / "services" / "media_service"))
        for name in names:
            sys.modules.pop(name, None)
        import router  # noqa: F401
        from schemas import GalleryAlbumCreate, GalleryAlbumUpdate, GalleryReportCreate

        cls.router = router
        cls.GalleryAlbumCreate = GalleryAlbumCreate
        cls.GalleryAlbumUpdate = GalleryAlbumUpdate
        cls.GalleryReportCreate = GalleryReportCreate
        cls.engine = create_engine("sqlite://")
        cls.Session = sessionmaker(bind=cls.engine)

    @classmethod
    def _restore_import_state(cls):
        for name, mod in cls._saved.items():
            if mod is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod
        sys.path.pop(0)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        Base.metadata.create_all(self.engine, tables=TABLES)
        self.db = self.Session()
        self._seed()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(self.engine, tables=TABLES)

    def _signed(self, media, key=None):
        """Preview query parameters bound to this media row's stored key."""
        file_url = f"/api/v1/media/files/{key or Path(media.file_url).name}"
        url = signed_media_url(media.media_id, media.school_id, file_url, expires_in=60)
        query = parse_qs(urlparse(url).query)
        return {"expires": query["expires"][0], "token": query["token"][0]}

    def _seed(self):
        self.db.add_all(
            [
                School(
                    school_id=1,
                    name="Riverside School",
                    address="1 Main St",
                    pincode="110001",
                    city="Delhi",
                    state="Delhi",
                    primary_contact="1111111111",
                    primary_email="office@riverside.test",
                ),
                School(
                    school_id=2,
                    name="Hilltop School",
                    address="2 Hill Rd",
                    pincode="110002",
                    city="Delhi",
                    state="Delhi",
                    primary_contact="2222222222",
                    primary_email="office@hilltop.test",
                ),
                User(
                    user_id=101,
                    school_id=1,
                    role="parent",
                    username="parent101",
                    password_hash="hash",
                    linked_person_id=10,
                ),
                Parent(parent_id=10, school_id=1, name="Parent One", phone="9999999999"),
                Student(
                    student_id=51,
                    school_id=1,
                    class_id=5,
                    admission_no="A51",
                    name="Aarav",
                    is_active=True,
                ),
                Student(
                    student_id=52,
                    school_id=1,
                    class_id=5,
                    admission_no="A52",
                    name="Diya",
                    is_active=True,
                ),
                Student(
                    student_id=99,
                    school_id=2,
                    class_id=9,
                    admission_no="B99",
                    name="Other school child",
                    is_active=True,
                ),
                ParentStudent(parent_id=10, student_id=51),
                GalleryCategory(category_id=1, school_id=1, name="Sports Day"),
                GalleryCategory(category_id=2, school_id=1, name="Annual Day"),
                GalleryCategory(category_id=3, school_id=2, name="Other School Event"),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                GalleryAlbum(
                    album_id=1,
                    school_id=1,
                    title="Sports Day 2026",
                    description="Annual sports meet",
                    category_id=1,
                    event_date=date(2026, 2, 14),
                    visibility="parents",
                    publication_status="published",
                    published_at=datetime(2026, 2, 15, 10, 0),
                ),
                GalleryAlbum(
                    album_id=2,
                    school_id=1,
                    title="Annual Day 2026",
                    description="Cultural evening",
                    category_id=2,
                    event_date=date(2026, 3, 2),
                    visibility="parents",
                    publication_status="published",
                    published_at=datetime(2026, 3, 3, 10, 0),
                ),
                GalleryAlbum(
                    album_id=3,
                    school_id=1,
                    title="Draft Album",
                    visibility="parents",
                    publication_status="draft",
                ),
                GalleryAlbum(
                    album_id=4,
                    school_id=2,
                    title="Other School Album",
                    visibility="parents",
                    publication_status="published",
                ),
            ]
        )
        now = datetime(2026, 3, 4, 12, 0)
        self.db.add_all(
            [
                self._media(
                    media_id=1,
                    school_id=1,
                    album_id=1,
                    title="Race finish",
                    description="Aarav finishes the 100m race",
                    kind="image",
                    created=now,
                ),
                self._media(
                    media_id=2,
                    school_id=1,
                    album_id=1,
                    title="Relay race",
                    description="Team relay",
                    kind="video",
                    created=now - timedelta(days=1),
                    duration=90,
                ),
                self._media(
                    media_id=3,
                    school_id=1,
                    album_id=2,
                    title="Dance practice",
                    description="Annual day rehearsals",
                    kind="image",
                    created=now - timedelta(days=2),
                ),
                self._media(
                    media_id=4,
                    school_id=1,
                    album_id=2,
                    title="Draft performance",
                    kind="image",
                    created=now,
                    publication="draft",
                ),
                self._media(
                    media_id=5,
                    school_id=1,
                    album_id=2,
                    title="Staff-only rehearsal",
                    kind="image",
                    created=now,
                    visibility="staff",
                ),
                self._media(
                    media_id=6,
                    school_id=2,
                    album_id=4,
                    title="Other school celebration",
                    kind="image",
                    created=now,
                ),
                self._media(
                    media_id=7,
                    school_id=1,
                    title="Classroom art",
                    description="Class 5 artwork",
                    kind="image",
                    created=now - timedelta(days=3),
                    allow_download=False,
                ),
                self._media(
                    media_id=8,
                    school_id=1,
                    title="Old science fair",
                    kind="video",
                    created=now - timedelta(days=30),
                ),
            ]
        )
        self.db.add_all(
            [
                GalleryMediaStudent(
                    media_id=1, student_id=51, school_id=1
                ),
                GalleryMediaStudent(
                    media_id=3, student_id=52, school_id=1
                ),
                GalleryMediaStudent(
                    media_id=6, student_id=99, school_id=2
                ),
            ]
        )
        self.db.commit()

    @staticmethod
    def _media(
        *,
        media_id: int,
        school_id: int,
        title: str,
        kind: str,
        created: datetime,
        album_id: int | None = None,
        description: str | None = None,
        publication: str = "published",
        visibility: str = "parents",
        allow_download: bool = True,
        duration: int | None = None,
    ) -> Media:
        return Media(
            media_id=media_id,
            school_id=school_id,
            class_id=None,
            title=title,
            posted_by=" Teacher ",
            file_url=f"/api/v1/media/files/media_{media_id}.jpg",
            media_kind=kind,
            description=description,
            album_id=album_id,
            publication_status=publication,
            visibility=visibility,
            allow_download=allow_download,
            duration_seconds=duration,
            published_at=created,
            created_at=created,
            is_active=True,
        )

    def _gallery(self, **overrides):
        params = dict(
            search=None,
            media_type=None,
            album_id=None,
            class_id=None,
            category_id=None,
            academic_year_id=None,
            date_from=None,
            date_to=None,
            child_id=None,
            sort="newest",
            page=1,
            page_size=12,
            db=self.db,
            school_id=1,
            current_user=parent_user(),
        )
        params.update(overrides)
        return self.router.parent_gallery_media(**params)

    # -- Visibility and tenant isolation ---------------------------------

    def test_parent_sees_only_published_parent_visible_media_in_own_school(self):
        result = self._gallery()
        ids = [item.media_id for item in result.items]
        self.assertEqual(ids, [1, 2, 3, 7, 8])
        for item in result.items:
            self.assertNotIn("/Users/", item.preview_url or "")
            self.assertNotIn("storage", item.preview_url or "")
        self.assertEqual(result.total, 5)

    def test_draft_private_archived_and_other_school_items_are_404(self):
        for media_id in (4, 5, 6):
            with self.subTest(media_id=media_id), self.assertRaises(NotFoundError):
                self.router.parent_gallery_media_detail(
                    media_id=media_id,
                    db=self.db,
                    school_id=1,
                    current_user=parent_user(),
                )
        archived = self.db.query(Media).filter(Media.media_id == 8).one()
        archived.publication_status = "archived"
        archived.is_active = False
        self.db.commit()
        with self.assertRaises(NotFoundError):
            self.router.parent_gallery_media_detail(
                media_id=8, db=self.db, school_id=1, current_user=parent_user()
            )

    def test_album_list_and_detail_hide_draft_and_cross_school_albums(self):
        result = self.router.parent_gallery_albums(
            db=self.db, school_id=1, current_user=parent_user()
        )
        self.assertEqual([a.album_id for a in result.items], [2, 1])
        with self.assertRaises(NotFoundError):
            self.router.parent_gallery_album(
                album_id=3, db=self.db, school_id=1, current_user=parent_user()
            )
        with self.assertRaises(NotFoundError):
            self.router.parent_gallery_album(
                album_id=4, db=self.db, school_id=1, current_user=parent_user()
            )

    # -- Search, filters, sorting and pagination -------------------------

    def test_search_type_album_category_and_date_filters(self):
        self.assertEqual(
            [i.media_id for i in self._gallery(search="race").items], [1, 2]
        )
        self.assertEqual(
            [i.media_id for i in self._gallery(media_type="video").items], [2, 8]
        )
        self.assertEqual(
            [i.media_id for i in self._gallery(album_id=1).items], [1, 2]
        )
        self.assertEqual(
            [i.media_id for i in self._gallery(category_id=1).items], [1, 2]
        )
        self.assertEqual(
            [i.media_id for i in self._gallery(date_from=date(2026, 3, 1)).items],
            [1, 2, 3, 7],
        )

    def test_pagination_and_sorting(self):
        page1 = self._gallery(page=1, page_size=2)
        page2 = self._gallery(page=2, page_size=2)
        self.assertEqual([i.media_id for i in page1.items], [1, 2])
        self.assertEqual([i.media_id for i in page2.items], [3, 7])
        self.assertEqual(page1.total, 5)
        self.assertEqual(page1.total_pages, 3)
        oldest = self._gallery(sort="oldest")
        self.assertEqual([i.media_id for i in oldest.items], [8, 7, 3, 2, 1])

    def test_academic_years_only_include_years_with_published_albums(self):
        self.db.add_all(
            [
                AcademicYear(
                    year_id=1,
                    school_id=1,
                    name="2025-26",
                    start_date=date(2025, 4, 1),
                    end_date=date(2026, 3, 31),
                    is_active=True,
                    is_founding=False,
                ),
                AcademicYear(
                    year_id=2,
                    school_id=1,
                    name="2026-27",
                    start_date=date(2026, 4, 1),
                    end_date=date(2027, 3, 31),
                    is_active=True,
                    is_founding=False,
                ),
                AcademicYear(
                    year_id=3,
                    school_id=2,
                    name="Other school",
                    start_date=date(2026, 4, 1),
                    end_date=date(2027, 3, 31),
                    is_active=True,
                ),
            ]
        )
        album = self.db.query(GalleryAlbum).filter(GalleryAlbum.album_id == 1).one()
        album.academic_year_id = 1
        self.db.commit()
        years = self.router.parent_gallery_academic_years(
            db=self.db, school_id=1, current_user=parent_user()
        )
        self.assertEqual([year.year_id for year in years], [1])

    def test_summary_and_categories_are_real_school_data(self):
        summary = self.router.parent_gallery_summary(
            db=self.db, school_id=1, current_user=parent_user()
        )
        self.assertEqual(summary.total_photos, 3)
        self.assertEqual(summary.total_videos, 2)
        self.assertEqual(summary.total_albums, 2)
        categories = self.router.parent_gallery_categories(
            db=self.db, school_id=1, current_user=parent_user()
        )
        self.assertEqual([c.name for c in categories], ["Annual Day", "Sports Day"])

    # -- Child association -----------------------------------------------

    def test_child_filter_and_activities_require_valid_link(self):
        with self.assertRaises(NotFoundError):
            self._gallery(child_id=52)
        with self.assertRaises(NotFoundError):
            self.router.parent_child_activities(
                student_id=99,
                db=self.db,
                school_id=1,
                current_user=parent_user(),
            )
        linked = self._gallery(child_id=51)
        self.assertEqual([i.media_id for i in linked.items], [1])
        activities = self.router.parent_child_activities(
            student_id=51, db=self.db, school_id=1, current_user=parent_user()
        )
        self.assertEqual([a.media.media_id for a in activities.items], [1])
        self.assertEqual(activities.items[0].album.album_id, 1)
        self.assertEqual(activities.items[0].event_date, date(2026, 2, 14))

    def test_activities_survive_album_hidden_after_media_page_is_read(self):
        """A racing album hide must not fail the whole activity page."""
        real_lookup = self.router.repo.parent_album_row

        def hide_then_lookup(db, school_id, album_id):
            album = db.query(GalleryAlbum).filter(
                GalleryAlbum.album_id == album_id
            ).one()
            album.publication_status = "draft"
            db.commit()
            return real_lookup(db, school_id, album_id)

        with patch.object(
            self.router.repo, "parent_album_row", side_effect=hide_then_lookup
        ):
            activities = self.router.parent_child_activities(
                student_id=51, db=self.db, school_id=1, current_user=parent_user()
            )
        self.assertEqual([item.media.media_id for item in activities.items], [1])
        self.assertIsNone(activities.items[0].album)

    # -- Downloads and reports -------------------------------------------

    def test_download_respects_permission_and_hides_storage_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = self.db.query(Media).filter(Media.media_id == 1).one()
                filename = save_media(
                    b"\x89PNG\r\n\x1a\n",
                    "image/png",
                    school_id=1,
                    school_name="Riverside School",
                )
                media.file_url = f"/api/v1/media/files/{filename}"
                self.db.commit()
                response = self.router.parent_gallery_media_download(
                    media_id=1,
                    db=self.db,
                    school_id=1,
                    current_user=parent_user(),
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    any(
                        key.lower() == "content-disposition"
                        and "gallery-media-1" in value
                        for key, value in response.headers.items()
                    )
                )
        with self.assertRaises(ForbiddenError):
            self.router.parent_gallery_media_download(
                media_id=7,
                db=self.db,
                school_id=1,
                current_user=parent_user(),
            )

    def test_preview_and_download_survive_a_school_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                media = self.db.query(Media).filter(Media.media_id == 1).one()
                filename = save_media(
                    b"\x89PNG\r\n\x1a\n",
                    "image/png",
                    school_id=1,
                    school_name="Riverside School",
                )
                media.file_url = f"/api/v1/media/files/{filename}"
                self.db.commit()
                school = self.db.query(School).filter(School.school_id == 1).one()
                school.name = "Riverside Academy"
                self.db.commit()

                download = self.router.parent_gallery_media_download(
                    media_id=1,
                    db=self.db,
                    school_id=1,
                    current_user=parent_user(),
                )
                self.assertEqual(download.status_code, 200)
                preview = self.router.serve_media_file(
                    filename, db=self.db, **self._signed(media)
                )
                self.assertTrue(Path(preview.path).is_file())

    def test_nested_key_cannot_cross_into_another_school_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                nested = Path(tmp) / "2-hilltop" / "images"
                nested.mkdir(parents=True, exist_ok=True)
                (nested / "shared.jpg").write_bytes(b"\x89PNG\r\n\x1a\n")
                media = self.db.query(Media).filter(Media.media_id == 1).one()
                media.file_url = "/api/v1/media/files/2-hilltop/images/shared.jpg"
                self.db.commit()

                with self.assertRaises(NotFoundError):
                    self.router.parent_gallery_media_download(
                        media_id=1,
                        db=self.db,
                        school_id=1,
                        current_user=parent_user(),
                    )
                key = "2-hilltop/images/shared.jpg"
                with self.assertRaises(NotFoundError):
                    self.router.serve_media_file(
                        key, db=self.db, **self._signed(media, key)
                    )

    def test_nested_download_key_cannot_use_a_foreign_flat_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("common.storage.get_upload_dir", return_value=Path(tmp)):
                flat_dir = Path(tmp).parent / "images"
                flat_dir.mkdir(parents=True, exist_ok=True)
                flat_file = flat_dir / "foreign_flat_download.png"
                flat_file.write_bytes(b"\x89PNG\r\n\x1a\n")

                media = self.db.query(Media).filter(Media.media_id == 1).one()
                nested_key = f"1-riverside-school/images/{flat_file.name}"
                media.file_url = f"/api/v1/media/files/{nested_key}"
                self.db.commit()

                with self.assertRaises(NotFoundError):
                    self.router.parent_gallery_media_download(
                        media_id=1,
                        db=self.db,
                        school_id=1,
                        current_user=parent_user(),
                    )
                self.assertTrue(flat_file.is_file())

    def test_duplicate_reports_are_prevented_and_stored(self):
        payload = self.GalleryReportCreate(
            reason="privacy", description="Please review this photo"
        )
        first = self.router.parent_gallery_media_report(
            media_id=1,
            payload=payload,
            db=self.db,
            school_id=1,
            current_user=parent_user(),
        )
        second = self.router.parent_gallery_media_report(
            media_id=1,
            payload=payload,
            db=self.db,
            school_id=1,
            current_user=parent_user(),
        )
        self.assertEqual(first.report_id, second.report_id)
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertEqual(
            self.db.query(GalleryMediaReport).filter(
                GalleryMediaReport.media_id == 1
            ).count(),
            1,
        )
        with self.assertRaises(AppError):
            self.router.parent_gallery_media_report(
                media_id=1,
                payload=self.GalleryReportCreate(reason="delete"),
                db=self.db,
                school_id=1,
                current_user=parent_user(),
            )
        with self.assertRaises(NotFoundError):
            self.router.parent_gallery_media_report(
                media_id=6,
                payload=payload,
                db=self.db,
                school_id=1,
                current_user=parent_user(),
            )

    # -- Management boundaries and notifications -------------------------

    def test_parents_cannot_reach_management_routes(self):
        tree = ast.parse((ROOT / "services/media_service/router.py").read_text())
        management = {("post", ""), ("patch", "/{media_id}"), ("delete", "/{media_id}"),
                      ("post", "/gallery/albums"), ("patch", "/gallery/albums/{album_id}"),
                      ("post", "/gallery/categories")}
        found = set()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                path = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else None
                key = (dec.func.attr, path)
                if key not in management:
                    continue
                found.add(key)
                roles = {
                    tuple(a.value for a in call.args if isinstance(a, ast.Constant))
                    for call in ast.walk(node)
                    if isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id == "require_role"
                }
                self.assertTrue(roles)
                self.assertTrue(all("parent" not in role for role in roles))
        self.assertEqual(found, management)

    def test_album_publication_notifies_linked_parents_once(self):
        payload = self.GalleryAlbumCreate(
            title="New Sports Album",
            description="Fresh photos",
            category_id=1,
            event_date=date(2026, 4, 1),
            visibility="parents",
            publication_status="published",
        )
        album = self.router.create_gallery_album(
            payload=payload,
            background_tasks=None,
            db=self.db,
            school_id=1,
            current_user=staff_user(),
        )
        published = (
            self.db.query(ParentNotification)
            .filter(ParentNotification.source_event_key.endswith(":published"))
            .all()
        )
        self.assertEqual(len(published), 1)
        self.assertEqual(
            published[0].deep_link,
            f"/parent/gallery?albumId={album.album_id}",
        )

        update_payload = self.GalleryAlbumUpdate(title="New Sports Album")
        for _ in range(2):
            self.router.update_gallery_album(
                album_id=album.album_id,
                payload=update_payload,
                background_tasks=None,
                db=self.db,
                school_id=1,
                current_user=staff_user(),
            )
        updates = (
            self.db.query(ParentNotification)
            .filter(ParentNotification.source_event_key.endswith(":updated"))
            .all()
        )
        self.assertEqual(len(updates), 1, "duplicate update notifications are suppressed")
        persisted = self.db.query(GalleryAlbum).filter(GalleryAlbum.album_id == album.album_id).one()
        self.assertEqual(persisted.visibility, "parents")
        self.assertEqual(persisted.publication_status, "published")

    def test_hidden_albums_do_not_notify_parents(self):
        hidden = []
        for visibility, status in (("private", "published"), ("parents", "draft")):
            with self.subTest(visibility=visibility, status=status):
                payload = self.GalleryAlbumCreate(
                    title=f"Hidden {visibility} {status}",
                    visibility=visibility,
                    publication_status=status,
                )
                album = self.router.create_gallery_album(
                    payload=payload,
                    background_tasks=None,
                    db=self.db,
                    school_id=1,
                    current_user=staff_user(),
                )
                hidden.append((album.album_id, visibility, status))
        notifications = self.db.query(ParentNotification).all()
        self.assertEqual(notifications, [])

        # A title-only edit must not silently reapply published/parents
        # defaults or notify parents about an album they cannot see.
        for album_id, visibility, status in hidden:
            with self.subTest(album_id=album_id, patch="title only"):
                self.router.update_gallery_album(
                    album_id=album_id,
                    payload=self.GalleryAlbumUpdate(title=f"Renamed hidden {album_id}"),
                    background_tasks=None,
                    db=self.db,
                    school_id=1,
                    current_user=staff_user(),
                )
                persisted = (
                    self.db.query(GalleryAlbum)
                    .filter(GalleryAlbum.album_id == album_id)
                    .one()
                )
                self.assertEqual(persisted.title, f"Renamed hidden {album_id}")
                self.assertEqual(persisted.visibility, visibility)
                self.assertEqual(persisted.publication_status, status)
        self.assertEqual(self.db.query(ParentNotification).all(), [])

    # -- Signed preview URLs ---------------------------------------------

    def test_signed_urls_are_scoped_and_expire(self):
        with patch.object(storage.time, "time", return_value=1_000):
            url = signed_media_url(1, 1, "/api/v1/media/files/media_1.jpg", expires_in=60)
        query = parse_qs(urlparse(url).query)
        expires = query["expires"][0]
        token = query["token"][0]
        with patch.object(storage.time, "time", return_value=1_030):
            self.assertTrue(verify_media_signature(token, expires, 1, 1))
            self.assertFalse(verify_media_signature(token, expires, 1, 2))
            self.assertFalse(verify_media_signature("tökén", expires, 1, 1))
        # The same token and timestamp must fail once the controlled clock
        # moves past expiry — not just when the timestamp is tampered with.
        with patch.object(storage.time, "time", return_value=1_061):
            self.assertFalse(verify_media_signature(token, expires, 1, 1))
        self.assertEqual(urlparse(url).path, "/api/v1/media/files/media_1.jpg")

    # -- Migration parity -------------------------------------------------

    def test_migration_matches_model_contract(self):
        standalone = (ROOT / "db-migration-parent-gallery.sql").read_text()
        consolidated = (ROOT / "db-migrations.sql").read_text()
        self.assertIn(standalone.strip(), consolidated)
        for table in (
            "gallery_categories",
            "gallery_albums",
            "gallery_media_students",
            "gallery_media_reports",
        ):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS schoolers.{table}", standalone)
        for column in (
            "description",
            "thumbnail_url",
            "duration_seconds",
            "album_id",
            "visibility",
            "publication_status",
            "allow_download",
            "published_at",
        ):
            self.assertIn(f"ADD COLUMN IF NOT EXISTS {column}", standalone)
        for constraint in (
            "media_album_fk",
            "ck_gallery_media_visibility",
            "ck_gallery_media_publication",
            "uq_gallery_media_student",
            "ck_gallery_report_status",
        ):
            self.assertIn(constraint, standalone)
        # The model is the source of truth for which columns exist. A new model
        # column without a migration would silently break fresh deployments.
        model_columns = {
            column.name for column in Media.__table__.columns
        } - {"media_id", "school_id", "class_id", "title", "posted_by", "icon",
             "uploader_user_id", "file_url", "media_kind", "created_at", "is_active",
             "modified_by", "modified_at"}
        for column in model_columns:
            self.assertIn(f"ADD COLUMN IF NOT EXISTS {column}", standalone)


if __name__ == "__main__":
    unittest.main()
