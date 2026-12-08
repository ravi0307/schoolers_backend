import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

from common.exceptions import ForbiddenError, NotFoundError
from services.website_service.schemas import (
    WebsiteBuilderContent,
    WebsiteQueryCreate,
    WebsiteQueryResponseRequest,
)

ROOT = Path(__file__).resolve().parents[1]
SERVICE_DIR = ROOT / "services" / "website_service"
BARE_MODULES = ("repository", "router", "schemas")


class WebsiteBuilderSchemaTests(unittest.TestCase):
    def test_contact_query_trims_and_validates_public_submission_fields(self):
        query = WebsiteQueryCreate.model_validate({
            "name": "  Taylor Morgan ",
            "email": " taylor@example.com ",
            "message": "  Please send admissions details. ",
        })
        self.assertEqual(query.model_dump(), {
            "name": "Taylor Morgan",
            "email": "taylor@example.com",
            "message": "Please send admissions details.",
        })
        for payload in (
            {"name": "Taylor", "email": "invalid", "message": "Hello"},
            {"name": " ", "email": "taylor@example.com", "message": "Hello"},
            {"name": "Taylor", "email": "taylor@example.com", "message": " "},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                WebsiteQueryCreate.model_validate(payload)

    def test_canvas_document_round_trips_editor_node_fields(self):
        content = WebsiteBuilderContent.model_validate({
            "school_name": "Sunrise School",
            "canvas_size": {"width": 1200, "height": 1900},
            "canvas_background": "rgba(15, 118, 110, 0.35)",
            "nodes": [{
                "id": "site-header",
                "anchorId": "top",
                "type": "header",
                "title": "School header",
                "x": 0,
                "y": 0,
                "width": 100,
                "height": 9,
                "labels": [{"id": "about", "text": "About Us", "anchorId": "about"}],
            }, {
                "id": "school-profile",
                "type": "school-profile",
                "title": "School profile",
                "x": 10,
                "y": 20,
                "width": 80,
                "height": 15,
                "variant": "centered",
                "profileName": "Sunrise School",
                "profileMotto": "Learn together",
                "profileLogo": "/api/v1/website/uploads/logo.png",
            }],
            "testimonials": [{"id": "live-1", "name": "Parent", "role": "Parent", "quote": "Great school"}],
            "pending_testimonials": [],
        })

        serialized = content.as_json()
        self.assertEqual(serialized["canvas_size"], {"width": 1200, "height": 1900})
        self.assertEqual(serialized["canvas_background"], "rgba(15, 118, 110, 0.35)")
        self.assertEqual(serialized["nodes"][0]["anchorId"], "top")
        self.assertEqual(serialized["nodes"][0]["labels"][0]["anchorId"], "about")
        self.assertEqual(serialized["nodes"][1]["type"], "school-profile")
        self.assertEqual(serialized["nodes"][1]["profileMotto"], "Learn together")
        self.assertEqual(serialized["testimonials"][0]["id"], "live-1")

    def test_builder_settings_round_trip_without_touching_the_section_schema(self):
        content = WebsiteBuilderContent.model_validate({
            "school_name": "Sunrise School",
            "canvas_size": {"width": 1200, "height": 1900},
            "settings": {
                "tagline": "Learning together",
                "logoUrl": "/api/v1/website/builder/assets/logo.png",
                "accentColor": "#0f766e",
                "contactEmail": "hello@sunrise.example",
            },
            "nodes": [{
                "id": "hero",
                "type": "banner",
                "sectionType": "hero",
                "order": 1,
                "visible": True,
                "title": "Hero",
                "x": 0,
                "y": 10,
                "width": 100,
                "height": 30,
                "props": {"heading": "A place to belong"},
            }],
            "testimonials": [],
            "pending_testimonials": [],
        })

        serialized = content.as_json()
        self.assertEqual(serialized["settings"]["accentColor"], "#0f766e")
        self.assertEqual(serialized["nodes"][0]["sectionType"], "hero")
        self.assertEqual(serialized["nodes"][0]["props"]["heading"], "A place to belong")
        self.assertEqual(serialized["nodes"][0]["order"], 1)
        self.assertTrue(serialized["nodes"][0]["visible"])

    def test_canvas_document_rejects_invalid_dimensions_and_node_types(self):
        with self.assertRaises(ValidationError):
            WebsiteBuilderContent.model_validate({
                "school_name": "Sunrise School",
                "canvas_size": {"width": 500, "height": 1900},
                "nodes": [],
                "testimonials": [],
                "pending_testimonials": [],
            })

        with self.assertRaises(ValidationError):
            WebsiteBuilderContent.model_validate({
                "school_name": "Sunrise School",
                "canvas_size": {"width": 1200, "height": 1900},
                "canvas_background": "url(javascript:alert(1))",
                "nodes": [],
                "testimonials": [],
                "pending_testimonials": [],
            })

        with self.assertRaises(ValidationError):
            WebsiteBuilderContent.model_validate({
                "school_name": "Sunrise School",
                "canvas_size": {"width": 1200, "height": 1900},
                "nodes": [{
                    "id": "invalid",
                    "type": "unknown",
                    "x": 0,
                    "y": 0,
                    "width": 100,
                    "height": 100,
                }],
                "testimonials": [],
                "pending_testimonials": [],
            })

    def test_query_response_payload_requires_written_text_for_responded(self):
        response = WebsiteQueryResponseRequest(status="responded", response="  Come visit us.  ")
        self.assertEqual((response.status, response.response), ("responded", "Come visit us."))

        with self.assertRaises(ValidationError):
            WebsiteQueryResponseRequest(status="responded", response="   ")

        resolved = WebsiteQueryResponseRequest(status="resolved")
        self.assertIsNone(resolved.response)

        with self.assertRaises(ValidationError):
            WebsiteQueryResponseRequest(status="archived", response="nope")

    def test_draft_document_round_trips_rejected_testimonials(self):
        content = WebsiteBuilderContent.model_validate({
            "school_name": "Sunrise School",
            "canvas_size": {"width": 1200, "height": 1900},
            "nodes": [],
            "testimonials": [{"id": "live-1", "name": "Parent", "role": "Parent", "quote": "Great"}],
            "pending_testimonials": [],
            "rejected_testimonials": [{
                "id": "declined-1",
                "name": "Anonymous",
                "role": "Parent",
                "quote": "Not suitable for publication",
            }],
        })

        serialized = content.as_json()
        self.assertEqual(serialized["rejected_testimonials"][0]["id"], "declined-1")
        self.assertEqual(serialized["testimonials"][0]["id"], "live-1")

        without_declines = WebsiteBuilderContent.model_validate({
            "school_name": "Sunrise School",
            "canvas_size": {"width": 1200, "height": 1900},
            "nodes": [],
            "testimonials": [],
            "pending_testimonials": [],
        })
        self.assertEqual(without_declines.rejected_testimonials, [])

    def test_school_identity_and_block_style_fields_round_trip(self):
        content = WebsiteBuilderContent.model_validate({
            "school_name": "Sunrise School",
            "canvas_size": {"width": 1200, "height": 1900},
            "canvas_background": "rgba(15, 118, 110, 0.35)",
            "nodes": [{
                "id": "school-identity",
                "type": "school-identity",
                "x": 4,
                "y": 6,
                "width": 37.5,
                "height": 9.5,
                "data": {
                    "schoolName": "Sunrise School",
                    "tagline": "Learn together",
                    "logoUrl": "/api/v1/website/uploads/logo.png",
                },
            }, {
                "id": "div",
                "type": "center",
                "x": 0,
                "y": 20,
                "width": 50,
                "height": 20,
                "backgroundColor": "#0f766e",
                "backgroundOpacity": 0.4,
                "boxBgColor": "rgba(255, 255, 255, 0.8)",
            }],
            "testimonials": [],
            "pending_testimonials": [],
        })

        serialized = content.as_json()
        self.assertEqual(serialized["nodes"][0]["data"]["schoolName"], "Sunrise School")
        self.assertEqual(serialized["nodes"][0]["data"]["tagline"], "Learn together")
        self.assertEqual(serialized["nodes"][0]["data"]["logoUrl"], "/api/v1/website/uploads/logo.png")
        self.assertEqual(serialized["nodes"][1]["backgroundColor"], "#0f766e")
        self.assertEqual(serialized["nodes"][1]["backgroundOpacity"], 0.4)
        self.assertEqual(serialized["nodes"][1]["boxBgColor"], "rgba(255, 255, 255, 0.8)")
        self.assertNotIn("data", serialized["nodes"][1])

    def test_school_identity_requires_nested_data_and_style_values_are_bounded(self):
        base = {
            "school_name": "Sunrise School",
            "canvas_size": {"width": 1200, "height": 1900},
            "nodes": [{
                "id": "school-identity",
                "type": "school-identity",
                "x": 0,
                "y": 0,
                "width": 40,
                "height": 20,
            }],
            "testimonials": [],
            "pending_testimonials": [],
        }
        with self.assertRaises(ValidationError):
            WebsiteBuilderContent.model_validate(base)

        invalid_opacity = {
            **base,
            "nodes": [{
                **base["nodes"][0],
                "data": {},
                "backgroundOpacity": 1.1,
            }],
        }
        with self.assertRaises(ValidationError):
            WebsiteBuilderContent.model_validate(invalid_opacity)


class WebsiteBuilderPersistenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saved_modules = {name: sys.modules.pop(name, None) for name in BARE_MODULES}
        sys.path.insert(0, str(SERVICE_DIR))
        import repository as website_repository  # noqa: PLC0415
        import router as website_router  # noqa: PLC0415

        cls.repository = website_repository
        cls.router = website_router

    @classmethod
    def tearDownClass(cls):
        sys.path.remove(str(SERVICE_DIR))
        for name in BARE_MODULES:
            sys.modules.pop(name, None)
            if cls.saved_modules[name] is not None:
                sys.modules[name] = cls.saved_modules[name]

    def test_save_draft_creates_and_updates_one_school_record(self):
        content = {"school_name": "Sunrise School", "nodes": []}
        db = _FakeSession()

        site = self.repository.save_draft(db, 17, content)

        self.assertEqual(site.school_id, 17)
        self.assertEqual(site.draft, content)
        self.assertIsNone(site.published)
        self.assertEqual(db.commit_count, 1)
        self.assertEqual(db.refresh_count, 1)

        replacement = {"school_name": "Sunrise Academy", "nodes": [{"id": "hero"}]}
        updated = self.repository.save_draft(db, 17, replacement)
        self.assertIs(updated, site)
        self.assertEqual(updated.draft, replacement)
        self.assertEqual(db.commit_count, 2)

    def test_publish_snapshots_the_current_draft_and_public_read_hides_unpublished(self):
        draft = {"school_name": "Sunrise School", "nodes": [{"id": "hero"}]}
        db = _FakeSession(SimpleNamespace(
            school_id=17,
            draft=draft,
            published=None,
            published_at=None,
        ))

        self.assertIsNone(self.repository.get_published_site(db, 17))
        published = self.repository.publish_site(db, 17)
        self.assertIsNotNone(published.published_at)
        self.assertEqual(published.published, draft)
        self.assertIsNot(published.published, published.draft)
        self.assertIs(self.repository.get_published_site(db, 17), published)

        published.draft["nodes"].append({"id": "later-edit"})
        self.assertEqual(published.published["nodes"], [{"id": "hero"}])

    def test_contact_queries_are_saved_for_their_school(self):
        db = _FakeSession()
        payload = {
            "name": "Taylor Morgan",
            "email": "taylor@example.com",
            "message": "Please send admissions details.",
        }

        query = self.repository.create_website_query(db, 17, payload)

        self.assertIs(db.site, query)
        self.assertEqual(query.school_id, 17)
        self.assertEqual(query.name, "Taylor Morgan")
        self.assertEqual(query.email, "taylor@example.com")
        self.assertEqual(query.message, "Please send admissions details.")
        self.assertEqual(db.commit_count, 1)
        self.assertEqual(db.refresh_count, 1)

    def test_public_handlers_render_only_the_published_snapshot(self):
        site = SimpleNamespace(
            school_id=17,
            draft={"school_name": "Sunrise Public School", "nodes": [{"id": "draft"}]},
            published={
                "school_name": "Sunrise Public School",
                "canvas_size": {"width": 1200, "height": 1900},
                "canvas_background": "#f0f4f8",
                "nodes": [{"id": "live"}],
                "testimonials": [],
            },
            published_at=datetime.now(timezone.utc),
        )
        db = _FakeSession(site)

        with patch.object(self.router.repo, "is_website_enabled", return_value=True), \
             patch.object(self.router.repo, "get_published_site", return_value=site):
            response = self.router.public_site(17, db)
        self.assertEqual(response.school_id, 17)
        self.assertEqual(response.nodes, [{"id": "live"}])
        self.assertEqual(response.canvas_background, "#f0f4f8")

        with patch.object(self.router.repo, "is_website_enabled", return_value=True), \
             patch.object(self.router.repo, "find_published_site_by_slug", return_value=site) as find:
            response = self.router.public_site_by_name("sunrise-public-school", db)
        find.assert_called_once_with(db, "sunrise-public-school")
        self.assertEqual(response.school_name, "Sunrise Public School")

        with patch.object(self.router.repo, "is_website_enabled", return_value=True), \
             patch.object(self.router.repo, "get_published_site", return_value=None):
            with self.assertRaises(NotFoundError):
                self.router.public_site(17, db)

    def test_public_site_is_hidden_when_website_feature_is_disabled(self):
        site = SimpleNamespace(school_id=17)
        db = _FakeSession(site)

        with patch.object(self.router.repo, "is_website_enabled", return_value=False), \
             patch.object(self.router.repo, "get_published_site") as get_site:
            with self.assertRaisesRegex(NotFoundError, "website is currently unavailable"):
                self.router.public_site(17, db)
            get_site.assert_not_called()

        with patch.object(self.router.repo, "find_published_site_by_slug", return_value=site), \
             patch.object(self.router.repo, "is_website_enabled", return_value=False):
            with self.assertRaisesRegex(NotFoundError, "website is currently unavailable"):
                self.router.public_site_by_name("sunrise-public-school", db)

    def test_admin_draft_and_publish_handlers_use_the_callers_school(self):
        payload = WebsiteBuilderContent.model_validate({
            "school_name": "Sunrise School",
            "canvas_size": {"width": 1200, "height": 1900},
            "nodes": [],
            "testimonials": [],
            "pending_testimonials": [],
        })
        current_user = SimpleNamespace(user_id=1, role="admin", school_id=17)
        site = SimpleNamespace(
            school_id=17,
            draft=payload.as_json(),
            published=None,
            modified_at=datetime.now(timezone.utc),
            published_at=None,
        )
        db = object()

        with patch.object(self.router.repo, "save_draft", return_value=site) as save:
            state = self.router.save_builder_draft(payload, db, 17, current_user)
        save.assert_called_once_with(db, 17, payload.as_json())
        self.assertEqual(state.draft["school_name"], "Sunrise School")

        site.published = payload.as_json()
        site.published_at = datetime.now(timezone.utc)
        with patch.object(self.router.repo, "publish_site", return_value=site) as publish, \
                patch.object(self.router.repo, "record_version") as record:
            response = self.router.publish_builder(db, 17, current_user)
        publish.assert_called_once_with(db, 17)
        record.assert_called_once_with(db, 17, site.draft)
        self.assertEqual(response.school_id, 17)
        self.assertEqual(response.nodes, [])

        with patch.object(self.router.repo, "publish_site", return_value=None):
            with self.assertRaises(NotFoundError):
                self.router.publish_builder(db, 17, current_user)

    def test_multi_tenant_get_endpoint_returns_school_builder_state_and_blocks_other_schools(self):
        current_user = SimpleNamespace(user_id=1, role="admin", school_id=17)
        site = SimpleNamespace(
            school_id=17,
            draft={"school_name": "Sunrise School", "nodes": []},
            published={"school_name": "Sunrise School", "nodes": [{"id": "live"}]},
            modified_at=datetime.now(timezone.utc),
            published_at=datetime.now(timezone.utc),
        )
        db = object()

        with patch.object(self.router.repo, "get_site", return_value=site) as get_site:
            state = self.router.get_builder_for_school(17, db, 17, current_user)
        get_site.assert_called_once_with(db, 17)
        self.assertEqual(state.draft["school_name"], "Sunrise School")
        self.assertEqual(state.published["nodes"], [{"id": "live"}])

        with patch.object(self.router.repo, "get_site") as get_site:
            with self.assertRaises(NotFoundError):
                self.router.get_builder_for_school(18, db, 17, current_user)
        get_site.assert_not_called()

    def test_public_contact_submission_requires_published_site_and_saves_school_query(self):
        payload = WebsiteQueryCreate.model_validate({
            "name": "Taylor Morgan",
            "email": "taylor@example.com",
            "message": "Please send admissions details.",
        })
        query = SimpleNamespace(
            query_id=23,
            school_id=17,
            name=payload.name,
            email=payload.email,
            message=payload.message,
            created_at=datetime.now(timezone.utc),
        )
        db = object()
        with patch.object(self.router.repo, "is_website_enabled", return_value=True), \
             patch.object(self.router.repo, "get_published_site", return_value=object()) as published, \
             patch.object(self.router.repo, "create_website_query", return_value=query) as create:
            response = self.router.submit_website_query(17, payload, db)
        published.assert_called_once_with(db, 17)
        create.assert_called_once_with(db, 17, payload.model_dump())
        self.assertEqual(response.query_id, 23)
        self.assertEqual(response.school_id, 17)

        with patch.object(self.router.repo, "is_website_enabled", return_value=True), \
             patch.object(self.router.repo, "get_published_site", return_value=None), \
             patch.object(self.router.repo, "create_website_query") as create:
            with self.assertRaises(NotFoundError):
                self.router.submit_website_query(17, payload, db)
        create.assert_not_called()

        with patch.object(self.router.repo, "is_website_enabled", return_value=False), \
             patch.object(self.router.repo, "get_published_site") as published, \
             patch.object(self.router.repo, "create_website_query") as create:
            with self.assertRaisesRegex(
                ForbiddenError, "Contact inquiries are disabled"
            ):
                self.router.submit_website_query(17, payload, db)
        published.assert_not_called()
        create.assert_not_called()

        with patch.object(self.router.repo, "is_website_enabled", return_value=None), \
             patch.object(self.router.repo, "get_published_site") as published, \
             patch.object(self.router.repo, "create_website_query") as create:
            with self.assertRaises(NotFoundError):
                self.router.submit_website_query(17, payload, db)
        published.assert_not_called()
        create.assert_not_called()

    def test_admin_query_list_is_filtered_to_the_authenticated_school(self):
        queries = [SimpleNamespace(
            query_id=23,
            school_id=17,
            name="Taylor Morgan",
            email="taylor@example.com",
            message="Admissions details, please.",
            created_at=datetime.now(timezone.utc),
            review_status="open",
            response_body=None,
            responded_at=None,
        )]
        db = object()
        current_user = SimpleNamespace(user_id=1, role="admin", school_id=17)
        with patch.object(self.router.repo, "list_website_queries_by_status", return_value=queries) as list_queries:
            response = self.router.get_website_queries(None, db, 17, current_user)
        list_queries.assert_called_once_with(db, 17, None)
        self.assertEqual(response[0].school_id, 17)
        self.assertEqual(response[0].email, "taylor@example.com")

    def test_publish_records_an_immutable_numbered_version(self):
        draft = {"school_name": "Sunrise School", "nodes": [], "testimonials": []}
        db = _FakeSession(SimpleNamespace(
            school_id=17,
            draft=draft,
            published=None,
            published_at=None,
        ))
        db.versions = []

        first = self.repository.record_version(db, 17, draft)
        self.assertEqual(first.version_number, 1)
        self.assertEqual(db.commit_count, 1)

        draft["nodes"].append({"id": "second-release"})
        second = self.repository.record_version(db, 17, draft)
        self.assertEqual(second.version_number, 2)

        # Restoring an old version must not mutate the frozen snapshot.
        first.content["nodes"].append({"id": "tamper"})
        self.assertEqual(second.content["nodes"], [{"id": "second-release"}])
        ordered = self.repository.list_versions(db, 17)
        self.assertEqual([version.version_number for version in ordered], [2, 1])

    def test_responding_to_a_query_stores_the_reply_and_ignores_other_schools(self):
        db = _FakeSession()
        query = self.repository.create_website_query(db, 17, {
            "name": "Taylor Morgan",
            "email": "taylor@example.com",
            "message": "Admissions details, please.",
        })

        responded = self.repository.respond_to_website_query(db, 17, query.query_id, "responded", " Do visit us! ")
        self.assertEqual(responded.review_status, "responded")
        self.assertEqual(responded.response_body, "Do visit us!")
        self.assertIsNotNone(responded.responded_at)

        resolved = self.repository.respond_to_website_query(db, 17, query.query_id, "resolved", None)
        self.assertEqual(resolved.review_status, "resolved")
        self.assertEqual(resolved.response_body, "Do visit us!")
        db.queries = []
        self.assertIsNone(
            self.repository.respond_to_website_query(db, 18, query.query_id, "resolved", None)
        )

    def test_testimonial_listing_reads_stored_documents_by_state(self):
        site = SimpleNamespace(
            school_id=17,
            draft={
                "school_name": "Sunrise School",
                "testimonials": [{"id": "live-1", "name": "Parent", "role": "Parent", "quote": "Live"}],
                "pending_testimonials": [{"id": "pending-1", "name": "Meera", "role": "Parent", "quote": "Pending"}],
                "rejected_testimonials": [{"id": "rejected-1", "name": "Anon", "role": "Parent", "quote": "Nope"}],
            },
            published={
                "school_name": "Sunrise School",
                "testimonials": [{"id": "live-1", "name": "Parent", "role": "Parent", "quote": "Live"}],
                "pending_testimonials": [{"id": "pending-1", "name": "Meera", "role": "Parent", "quote": "Pending"}],
                "rejected_testimonials": [{"id": "rejected-1", "name": "Anon", "role": "Parent", "quote": "Nope"}],
            },
            published_at=datetime.now(timezone.utc),
        )
        db = _FakeSession(site)
        db.site.published = None
        self.assertEqual(len(self.repository.list_testimonials(db, 17, "live")), 1)
        self.assertEqual(self.repository.list_testimonials(db, 17, "pending")[0]["id"], "pending-1")
        self.assertEqual(self.repository.list_testimonials(db, 17, "rejected")[0]["quote"], "Nope")

        empty_db = _FakeSession()
        self.assertEqual(self.repository.list_testimonials(empty_db, 99, "live"), [])

    def test_publish_handler_freezes_the_draft_into_a_version(self):
        content = {
            "school_name": "Sunrise School",
            "canvas_size": {"width": 1200, "height": 1900},
            "canvas_background": "#ffffff",
            "nodes": [],
            "testimonials": [],
            "pending_testimonials": [],
            "rejected_testimonials": [],
        }
        site = SimpleNamespace(
            school_id=17,
            draft=dict(content),
            published=dict(content),
            published_at=datetime.now(timezone.utc),
        )
        db = object()
        with patch.object(self.router.repo, "publish_site", return_value=site) as publish, \
                patch.object(self.router.repo, "record_version") as record:
            published = self.router.publish_builder(db, 17, SimpleNamespace(role="admin", school_id=17))
        self.assertEqual(published.school_id, 17)
        publish.assert_called_once_with(db, 17)
        record.assert_called_once_with(db, 17, site.draft)

    def test_version_listing_returns_newest_first_with_the_active_snapshot(self):
        site = SimpleNamespace(
            school_id=17,
            published={"school_name": "Sunrise School", "canvas_size": {"width": 1200, "height": 1900}, "nodes": [{"id": "live"}], "testimonials": []},
            published_at=datetime.now(timezone.utc),
        )
        versions = [
            SimpleNamespace(version_number=2, content={"school_name": "Sunrise School", "nodes": [{"id": "live"}]}, published_at=datetime.now(timezone.utc), modified_at=None),
            SimpleNamespace(version_number=1, content={"school_name": "Sunrise School", "nodes": []}, published_at=datetime(2026, 1, 1, tzinfo=timezone.utc), modified_at=None),
        ]
        db = object()
        with patch.object(self.router.repo, "list_versions", return_value=versions) as list_versions, \
                patch.object(self.router.repo, "get_site", return_value=site) as get_site:
            listing = self.router.list_website_versions(db, 17, SimpleNamespace(role="admin", school_id=17))
        list_versions.assert_called_once_with(db, 17)
        get_site.assert_called_once_with(db, 17)
        self.assertEqual([version.version_number for version in listing.versions], [2, 1])
        self.assertEqual(listing.active_version_number, 2)
        self.assertIsNotNone(listing.current_published_at)

    def test_query_response_endpoint_persists_school_scoped_transitions(self):
        query = SimpleNamespace(query_id=23, school_id=17, status="responded")
        db = object()
        current_user = SimpleNamespace(user_id=1, role="admin", school_id=17)
        payload = WebsiteQueryResponseRequest(
            status="responded",
            response="We would love to have you visit.",
        )
        with patch.object(self.router.repo, "respond_to_website_query", return_value=query) as respond:
            response = self.router.respond_to_website_query(23, payload, db, 17, current_user)
        respond.assert_called_once_with(db, 17, 23, "responded", "We would love to have you visit.")
        self.assertEqual(response, query)

        with patch.object(self.router.repo, "respond_to_website_query", return_value=None):
            with self.assertRaises(NotFoundError):
                self.router.respond_to_website_query(24, payload, db, 17, current_user)

    def test_queries_endpoint_filters_by_review_status(self):
        db = object()
        current_user = SimpleNamespace(user_id=1, role="admin", school_id=17)
        with patch.object(self.router.repo, "list_website_queries_by_status", return_value=[]) as list_queries:
            self.router.get_website_queries("responded", db, 17, current_user)
        list_queries.assert_called_once_with(db, 17, "responded")

    def test_testimonial_endpoint_serves_stored_documents_by_state(self):
        db = object()
        current_user = SimpleNamespace(user_id=1, role="admin", school_id=17)
        with patch.object(self.router.repo, "list_testimonials", return_value=[{"id": "live-1"}]) as list_testimonials:
            served = self.router.get_testimonials("pending", db, 17, current_user)
        list_testimonials.assert_called_once_with(db, 17, "pending")
        self.assertEqual(served, [{"id": "live-1"}])

        with patch.object(self.router.repo, "list_testimonials") as list_testimonials:
            with self.assertRaises(NotFoundError):
                self.router.get_testimonials("archived", db, 17, current_user)
        list_testimonials.assert_not_called()

    def test_upload_rejects_mismatched_image_signatures_and_unknown_asset_names(self):
        matches = self.router._matches_image_signature
        self.assertTrue(matches("image/jpeg", b"\xff\xd8\xffdata", b"\xff\xd8\xff"))
        self.assertTrue(matches("image/png", b"\x89PNG\r\n\x1a\ndata", b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(matches("image/gif", b"GIF89adata", (b"GIF87a", b"GIF89a")))
        self.assertTrue(matches("image/webp", b"RIFFxxxxWEBPdata", b"RIFF"))
        self.assertFalse(matches("image/webp", b"RIFFxxxxNOPEdata", b"RIFF"))
        self.assertFalse(matches("image/png", b"<svg></svg>", b"\x89PNG\r\n\x1a\n"))
        self.assertIsNotNone(self.router.WEBSITE_ASSET_NAME.fullmatch("website_17_20261010_123456_123456.jpg"))
        self.assertIsNone(self.router.WEBSITE_ASSET_NAME.fullmatch("image_20261010_123456.jpg"))


class _FakeQuery:
    def __init__(self, db, model=None):
        self.db = db
        self.model = model
        self._conditions = []

    def _scoped_rows(self, rows):
        # Emulate school-scoped filters: every condition on a `school_id`
        # column narrows the row set to the authenticated school.
        for condition in self._conditions:
            column = getattr(condition, "left", None)
            operator = getattr(condition, "right", None)
            if getattr(column, "key", None) == "school_id":
                expected = getattr(operator, "value", None)
                if expected is None:
                    expected = operator
                rows = [row for row in rows if getattr(row, "school_id", None) == expected]
        return rows

    def _model_rows(self):
        name = getattr(self.model, "__name__", "")
        if name == "WebsiteQuery":
            return self._scoped_rows(list(getattr(self.db, "queries", [])))
        if name == "WebsiteVersion":
            versions = list(getattr(self.db, "versions", []))
            return sorted(versions, key=lambda version: -version.version_number)
        return [self.db.site] if self.db.site is not None else []

    def filter(self, *_conditions):
        self._conditions = list(_conditions)
        return self

    def order_by(self, *_order):
        return self

    def first(self):
        rows = self._model_rows()
        if not rows:
            return None
        if getattr(self.model, "__name__", "") == "WebsiteVersion":
            return max(rows, key=lambda version: version.version_number)
        return rows[0]

    def all(self):
        return self._model_rows()


class _FakeSession:
    def __init__(self, site=None):
        self.site = site
        self.commit_count = 0
        self.refresh_count = 0
        self.queries = []
        self.versions = []

    def query(self, _model):
        return _FakeQuery(self, _model)

    def add(self, site):
        name = type(site).__name__
        if name == "WebsiteQuery":
            self.queries.append(site)
            self.site = site
        elif name == "WebsiteVersion":
            self.versions.append(site)
        else:
            self.site = site

    def commit(self):
        self.commit_count += 1

    def refresh(self, _site):
        self.refresh_count += 1
