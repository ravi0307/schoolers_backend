"""
Support ticket behaviour: opening, scoping, the message trail, and status.

These exercise the repository directly (the service has no HTTP harness in the
suite), which is where the rules actually live: a ticket belongs to one school,
an admin only ever reads their own school's, the master reads every school, and
the conversation and status are two separate concerns.
"""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from common.config import settings
from common.dependencies import CurrentUser
from common.exceptions import AppError
from common.models import Base, Media, School, Staff, SupportTicket, SupportTicketMessage, User
from common.storage import (
    is_flat_upload_path,
    is_school_upload_url,
    resolve_scoped_upload_path,
    resolve_upload_path,
)
import services.support_service.repository as repo

TABLES = [
    "schools", "users", "staff", "media", "support_tickets", "support_ticket_messages",
    "support_ticket_events",
]


def seed(db: Session):
    db.add_all(
        [
            # School 1 is owned by the Sub-Master (user 201); school 2 is
            # platform-owned, so a Sub-Master must not see it.
            School(
                school_id=1, name="Green Valley", address="1 Road", pincode="560001",
                city="Bengaluru", state="KA", primary_contact="9000000001",
                primary_email="gv@example.com", created_by_user_id=201,
            ),
            School(
                school_id=2, name="Blue Ridge", address="2 Road", pincode="560002",
                city="Bengaluru", state="KA", primary_contact="9000000002",
                primary_email="br@example.com",
            ),
            Staff(staff_id=11, school_id=1, name="Asha Rao", role="Admin"),
            Staff(staff_id=12, school_id=2, name="Bilal Khan", role="Admin"),
            User(user_id=101, school_id=1, role="admin", username="admin1",
                 password_hash="x", linked_person_id=11),
            User(user_id=102, school_id=2, role="admin", username="admin2",
                 password_hash="x", linked_person_id=12),
            User(user_id=1, school_id=None, role="master", username="master",
                 password_hash="x"),
            User(user_id=201, school_id=None, role="submaster", username="sub1",
                 password_hash="x"),
            User(user_id=202, school_id=None, role="submaster", username="sub2",
                 password_hash="x"),
        ]
    )
    db.commit()


class SupportTicketTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        Base.metadata.create_all(
            cls.engine,
            tables=[Base.metadata.tables[name] for name in TABLES],
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    def setUp(self):
        self.db: Session = self.Session()
        for name in TABLES:
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        seed(self.db)
        self.admin1 = CurrentUser(user_id=101, role="admin", school_id=1, linked_person_id=11)
        self.admin2 = CurrentUser(user_id=102, role="admin", school_id=2, linked_person_id=12)
        self.master = CurrentUser(user_id=1, role="master", school_id=None)
        self.submaster = CurrentUser(user_id=201, role="submaster", school_id=None)
        self.other_submaster = CurrentUser(user_id=202, role="submaster", school_id=None)

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def open_ticket(
        self,
        user=None,
        subject="Portal is slow",
        body="It hangs on login.",
        attachments=None,
    ):
        return repo.create_ticket(
            self.db,
            user or self.admin1,
            {
                "subject": subject,
                "body": body,
                "attachments": attachments
                if attachments is not None
                else ["/api/v1/schools/uploads/a.pdf"],
            },
        )

    def test_opening_a_ticket_records_the_first_message(self):
        ticket = self.open_ticket()
        self.assertEqual(ticket.status, "Open")
        self.assertEqual(ticket.school_id, 1)
        # The display name is the linked staff name, not the username.
        self.assertEqual(ticket.created_by_name, "Asha Rao")

        messages = (
            self.db.query(SupportTicketMessage)
            .filter(SupportTicketMessage.ticket_id == ticket.ticket_id)
            .all()
        )
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].author_role, "admin")
        self.assertEqual(messages[0].author_name, "Asha Rao")
        self.assertEqual(messages[0].attachments, ["/api/v1/schools/uploads/a.pdf"])

    def test_an_admin_only_lists_their_own_school(self):
        self.open_ticket(self.admin1, subject="Mine")
        self.open_ticket(self.admin2, subject="Theirs")

        mine = repo.list_tickets(self.db, school_id=self.admin1.school_id)
        self.assertEqual([t["subject"] for t in mine], ["Mine"])
        self.assertEqual(mine[0]["school_name"], "Green Valley")
        self.assertEqual(mine[0]["message_count"], 1)

    def test_the_master_lists_every_school(self):
        self.open_ticket(self.admin1, subject="Mine")
        self.open_ticket(self.admin2, subject="Theirs")

        all_tickets = repo.list_tickets(self.db)
        self.assertEqual({t["subject"] for t in all_tickets}, {"Mine", "Theirs"})
        # The school name travels with the row so the master inbox stays readable.
        self.assertEqual({t["school_name"] for t in all_tickets}, {"Green Valley", "Blue Ridge"})

    def test_status_filters_the_list(self):
        ticket = self.open_ticket()
        repo.set_status(self.db, ticket, "In progress")

        self.assertEqual(len(repo.list_tickets(self.db, status="In progress")), 1)
        self.assertEqual(repo.list_tickets(self.db, status="Completed"), [])

    def test_can_view_is_school_scoped_for_admins_and_open_for_master(self):
        ticket = self.open_ticket(self.admin1)
        self.assertTrue(repo.can_view(self.admin1, ticket))
        self.assertFalse(repo.can_view(self.admin2, ticket))
        self.assertTrue(repo.can_view(self.master, ticket))

    def test_replies_keep_both_sides_in_order(self):
        ticket = self.open_ticket(self.admin1, body="First")
        repo.add_message(self.db, ticket, self.master, {"body": "Looking into it", "attachments": []})
        repo.add_message(self.db, ticket, self.admin1, {"body": "Any update?", "attachments": []})

        detail = repo.ticket_detail(self.db, ticket)
        self.assertEqual([m["body"] for m in detail["messages"]], ["First", "Looking into it", "Any update?"])
        self.assertEqual([m["author_role"] for m in detail["messages"]], ["admin", "master", "admin"])
        self.assertEqual(detail["message_count"], 3)
        # The master has no linked staff row, so the username is the fallback.
        self.assertEqual(detail["messages"][1]["author_name"], "master")

    def test_set_status_moves_the_ticket(self):
        ticket = self.open_ticket()
        repo.set_status(self.db, ticket, "Completed")
        self.assertEqual(repo.get_ticket(self.db, ticket.ticket_id).status, "Completed")

    def test_a_missing_ticket_is_none(self):
        self.assertIsNone(repo.get_ticket(self.db, 4242))

    # ---- Sub-Master scoping -------------------------------------------------

    def test_submaster_lists_only_schools_they_created(self):
        self.open_ticket(self.admin1, subject="Mine")
        self.open_ticket(self.admin2, subject="Theirs")

        scoped = repo.list_tickets(self.db, owner_user_id=self.submaster.user_id)
        self.assertEqual([t["subject"] for t in scoped], ["Mine"])

        # A different Sub-Master owns nothing here.
        other = repo.list_tickets(self.db, owner_user_id=self.other_submaster.user_id)
        self.assertEqual(other, [])

    def test_submaster_can_only_view_tickets_in_owned_schools(self):
        mine = self.open_ticket(self.admin1)
        theirs = self.open_ticket(self.admin2)

        self.assertTrue(repo.can_view(self.submaster, mine, self.db))
        self.assertFalse(repo.can_view(self.submaster, theirs, self.db))
        # Without a session, a Sub-Master is denied rather than over-exposed.
        self.assertFalse(repo.can_view(self.submaster, mine))

    # ---- Status transitions -------------------------------------------------

    def test_status_transitions_are_validated(self):
        ticket = self.open_ticket()
        repo.set_status(self.db, ticket, "Completed", current_user=self.master)
        self.assertEqual(repo.get_ticket(self.db, ticket.ticket_id).status, "Completed")

        # Completed cannot jump straight to Cancelled; it must reopen first.
        with self.assertRaises(AppError):
            repo.set_status(self.db, ticket, "Cancelled", current_user=self.master)

    def test_same_status_is_an_idempotent_no_op(self):
        ticket = self.open_ticket()
        before = len(repo.list_events(self.db, ticket.ticket_id))
        repo.set_status(self.db, ticket, "Open", current_user=self.master)
        self.assertEqual(len(repo.list_events(self.db, ticket.ticket_id)), before)

    # ---- Activity trail -----------------------------------------------------

    def test_activity_trail_records_created_reply_and_status(self):
        ticket = self.open_ticket(attachments=[])
        repo.add_message(
            self.db,
            ticket,
            self.master,
            {"body": "Looking into it", "attachments": ["/api/v1/schools/1/uploads/doc_1.pdf"]},
        )
        repo.set_status(
            self.db, ticket, "In progress", current_user=self.master, note="Triage"
        )

        events = repo.list_events(self.db, ticket.ticket_id)
        self.assertEqual(
            [e["action"] for e in events],
            ["ticket.created", "message.added", "attachment.added", "status.changed"],
        )
        status_event = events[-1]
        self.assertEqual(status_event["details"]["from"], "Open")
        self.assertEqual(status_event["details"]["to"], "In progress")
        self.assertEqual(status_event["details"]["note"], "Triage")
        self.assertEqual(status_event["actor_role"], "master")

    def test_attachment_url_is_repointed_at_the_authenticated_route(self):
        ticket = self.open_ticket(
            attachments=["/api/v1/schools/1/uploads/doc_1.pdf"]
        )
        detail = repo.ticket_detail(self.db, ticket)
        self.assertEqual(
            detail["messages"][0]["attachments"],
            [f"/api/v1/support/tickets/{ticket.ticket_id}/attachments/doc_1.pdf"],
        )

    def test_unparseable_attachment_is_preserved(self):
        # urlparse raises ValueError for "http://["; serialization must not 500.
        ticket = self.open_ticket(attachments=["http://["])
        detail = repo.ticket_detail(self.db, ticket)
        self.assertEqual(detail["messages"][0]["attachments"], ["http://["])

    def test_external_attachment_is_never_rewritten(self):
        # An external URL whose basename collides with a local file stays as-is.
        ticket = self.open_ticket(
            attachments=["https://files.example/doc_1.pdf"]
        )
        detail = repo.ticket_detail(self.db, ticket)
        self.assertEqual(
            detail["messages"][0]["attachments"], ["https://files.example/doc_1.pdf"]
        )

    def test_same_origin_absolute_attachment_is_rewritten(self):
        ticket = self.open_ticket(
            attachments=["https://portal.example.com/api/v1/schools/1/uploads/doc_1.pdf"]
        )
        detail = repo.ticket_detail(
            self.db, ticket, trusted_origins=("https://portal.example.com",)
        )
        self.assertEqual(
            detail["messages"][0]["attachments"],
            [f"/api/v1/support/tickets/{ticket.ticket_id}/attachments/doc_1.pdf"],
        )

    def test_oversized_school_id_is_preserved(self):
        url = f"/api/v1/schools/{'9' * 5000}/uploads/doc_1.pdf"
        ticket = self.open_ticket(attachments=[url])
        detail = repo.ticket_detail(self.db, ticket)
        self.assertEqual(detail["messages"][0]["attachments"], [url])

    def test_gallery_media_cannot_be_served_through_support(self):
        # A gallery asset shares the school's directory but is not a support
        # attachment, even when a ticket names its file. The file exists on
        # disk so only the gallery-ownership check can produce the None.
        with tempfile.TemporaryDirectory() as root:
            image_dir = Path(root) / "1-green-valley" / "images"
            image_dir.mkdir(parents=True)
            (image_dir / "doc_1.pdf").write_bytes(b"gallery asset")
            self.db.add(
                Media(
                    media_id=900, school_id=1, title="Draft", posted_by="Asha",
                    file_url="/api/v1/media/files/doc_1.pdf", media_kind="image",
                )
            )
            self.db.commit()
            ticket = self.open_ticket(
                attachments=["/api/v1/schools/1/uploads/doc_1.pdf"]
            )
            with patch.object(settings, "UPLOAD_LOCAL_PATH", root):
                self.assertIsNone(repo.attachment_path(self.db, ticket, "doc_1.pdf"))

    def test_gallery_thumbnail_cannot_be_served_through_support(self):
        # The separately stored thumbnail is a real file on disk, so only the
        # thumbnail ownership check keeps the support route from exposing it.
        # The original is created too, the way a real gallery asset stores it.
        with tempfile.TemporaryDirectory() as root:
            image_dir = Path(root) / "1-green-valley" / "images"
            image_dir.mkdir(parents=True)
            (image_dir / "photo.jpg").write_bytes(b"original")
            (image_dir / "photo_thumb.jpg").write_bytes(b"thumb")
            self.db.add(
                Media(
                    media_id=901, school_id=1, title="Album", posted_by="Asha",
                    file_url="/api/v1/media/files/photo.jpg",
                    thumbnail_url="/api/v1/media/files/photo_thumb.jpg",
                    media_kind="image",
                )
            )
            self.db.commit()
            ticket = self.open_ticket(
                attachments=["/api/v1/schools/1/uploads/photo_thumb.jpg"]
            )
            with patch.object(settings, "UPLOAD_LOCAL_PATH", root):
                self.assertIsNone(
                    repo.attachment_path(self.db, ticket, "photo_thumb.jpg")
                )

    def test_unrelated_thumbnail_with_a_containing_name_does_not_block(self):
        # Ownership is an exact filename comparison, not a substring match: an
        # unrelated gallery thumbnail whose name merely *contains* this
        # attachment's basename must not reject the download.
        with tempfile.TemporaryDirectory() as root:
            image_dir = Path(root) / "1-green-valley" / "images"
            image_dir.mkdir(parents=True)
            (image_dir / "photo.pdf").write_bytes(b"attachment")
            (image_dir / "my-photo.pdf").write_bytes(b"other asset")
            self.db.add(
                Media(
                    media_id=902, school_id=1, title="Album", posted_by="Asha",
                    file_url="/api/v1/media/files/report.jpg",
                    thumbnail_url="/api/v1/media/files/my-photo.pdf",
                    media_kind="image",
                )
            )
            self.db.commit()
            ticket = self.open_ticket(
                attachments=["/api/v1/schools/1/uploads/photo.pdf"]
            )
            with patch.object(settings, "UPLOAD_LOCAL_PATH", root):
                self.assertEqual(
                    repo.attachment_path(self.db, ticket, "photo.pdf"),
                    image_dir / "photo.pdf",
                )

    def test_flat_file_referenced_by_any_schools_ticket_requires_access(self):
        # A legacy flat file lives outside every school's directory, so its
        # URL may name any school: the guard must check tickets from every
        # school, not just the one in the request path.
        ticket = self.open_ticket(
            self.admin2,  # school 2's ticket references the flat file
            attachments=["/api/v1/schools/2/uploads/flat.pdf"],
        )
        self.assertEqual(ticket.school_id, 2)
        from common.exceptions import NotFoundError, UnauthorizedError
        from common.support_access import guard_support_referenced_file

        # Anonymous callers are refused even though the request would name
        # school 1, and an out-of-scope admin gets the same 404 shape the
        # support API uses.
        with self.assertRaises(UnauthorizedError):
            guard_support_referenced_file(self.db, None, "flat.pdf", None)
        with self.assertRaises(NotFoundError):
            guard_support_referenced_file(self.db, self.admin1, "flat.pdf", None)
        # The master (and school 2's own admin) may still read it.
        guard_support_referenced_file(self.db, self.master, "flat.pdf", None)
        guard_support_referenced_file(self.db, self.admin2, "flat.pdf", None)

    def test_scoped_file_only_checks_its_own_schools_tickets(self):
        # A file inside school 1's directory is not blocked by school 2's
        # ticket naming the same basename — the scoped check stays narrow.
        ticket = self.open_ticket(
            self.admin2,
            attachments=["/api/v1/schools/2/uploads/shared-name.pdf"],
        )
        self.assertEqual(ticket.school_id, 2)
        from common.support_access import guard_support_referenced_file

        guard_support_referenced_file(
            self.db, None, "shared-name.pdf", 1, public_logo_url=None
        )

    def test_flat_upload_path_detection(self):
        # Only files directly in the upload root or its sibling images
        # directory count as flat; a school's own directories do not.
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "flat.pdf").write_bytes(b"f")
            images_dir = Path(root).parent / "images"
            with patch.object(settings, "UPLOAD_LOCAL_PATH", root):
                self.assertTrue(is_flat_upload_path(Path(root) / "flat.pdf"))
                self.assertTrue(
                    is_flat_upload_path(images_dir / "legacy.jpg")
                )
                self.assertFalse(
                    is_flat_upload_path(
                        Path(root) / "1-green-valley" / "documents" / "doc.pdf"
                    )
                )

    def test_activity_timestamps_are_utc_normalized(self):
        # The PostgreSQL branch must normalize to UTC, not cast through the
        # session timezone: a daylight-saving session would otherwise record
        # naive local wall times that order two committed transitions
        # backwards across a fall-back hour.
        class _Dialect:
            name = "postgresql"

        class _Bind:
            dialect = _Dialect()

        class _Db:
            get_bind = lambda self: _Bind()  # noqa: E731

        sql = str(repo._activity_timestamp(_Db()))
        self.assertIn("AT TIME ZONE 'UTC'", sql)

        # On SQLite (tests) the helper falls back to naive UTC, and an event
        # written without an explicit timestamp gets it from the same helper
        # rather than the column default, so every event shares one timeline.
        ticket = self.open_ticket()
        event = repo._record_event(self.db, ticket, self.master, "note.added", {})
        self.assertIsNotNone(event.created_at)
        self.assertEqual(event.created_at.tzinfo, None)
        self.assertLessEqual(event.created_at, datetime.utcnow())

    def test_default_port_variants_are_the_same_origin(self):
        self.assertEqual(
            is_school_upload_url(
                "https://portal.example.com:443/api/v1/schools/1/uploads/a.pdf",
                ("https://portal.example.com",),
            ),
            (1, "a.pdf"),
        )
        self.assertEqual(
            is_school_upload_url(
                "https://portal.example.com/api/v1/schools/1/uploads/a.pdf",
                ("https://portal.example.com:443",),
            ),
            (1, "a.pdf"),
        )
        # A non-default port is a genuinely different origin.
        self.assertIsNone(
            is_school_upload_url(
                "https://portal.example.com:8443/api/v1/schools/1/uploads/a.pdf",
                ("https://portal.example.com",),
            )
        )

    def test_origin_with_userinfo_is_external(self):
        self.assertIsNone(
            is_school_upload_url(
                "https://user:pass@portal.example.com/api/v1/schools/1/uploads/a.pdf",
                ("https://portal.example.com",),
            )
        )

    def test_legacy_flat_upload_at_the_root_is_resolved(self):
        # Upgrades keep files stored directly in the upload root reachable.
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "legacy.pdf").write_bytes(b"legacy")
            with patch.object(settings, "UPLOAD_LOCAL_PATH", root):
                self.assertEqual(
                    resolve_scoped_upload_path("legacy.pdf", 1, "Green Valley"),
                    Path(root) / "legacy.pdf",
                )
                self.assertEqual(
                    resolve_upload_path(
                        "legacy.pdf", 1, "Green Valley", "documents"
                    ),
                    Path(root) / "legacy.pdf",
                )

    def test_status_event_does_not_predate_the_ticket(self):
        ticket = self.open_ticket(attachments=[])
        repo.set_status(
            self.db, ticket, "In progress", current_user=self.master
        )
        events = repo.list_events(self.db, ticket.ticket_id)
        self.assertEqual(events[-1]["action"], "status.changed")
        self.assertGreaterEqual(events[-1]["created_at"], events[0]["created_at"])

    def test_reply_rewrites_only_its_own_school(self):
        ticket = self.open_ticket(
            attachments=["/api/v1/schools/1/uploads/doc_1.pdf"]
        )
        reply = repo.add_message(
            self.db,
            ticket,
            self.admin1,
            {
                "body": "See both files.",
                "attachments": [
                    "/api/v1/schools/1/uploads/doc_1.pdf",
                    "/api/v1/schools/2/uploads/doc_2.pdf",
                ],
            },
        )
        self.assertEqual(
            reply["attachments"],
            [
                f"/api/v1/support/tickets/{ticket.ticket_id}/attachments/doc_1.pdf",
                "/api/v1/schools/2/uploads/doc_2.pdf",
            ],
        )

    def test_non_admin_same_school_cannot_view(self):
        ticket = self.open_ticket()
        teacher = CurrentUser(user_id=301, role="teacher", school_id=1, linked_person_id=11)
        parent = CurrentUser(user_id=302, role="parent", school_id=1, linked_person_id=11)
        self.assertFalse(repo.can_view(teacher, ticket))
        self.assertFalse(repo.can_view(parent, ticket))

    def test_attachment_path_requires_a_referenced_file(self):
        ticket = self.open_ticket(
            attachments=["/api/v1/schools/1/uploads/doc_1.pdf"]
        )
        # A file that no message references is refused before touching disk.
        self.assertIsNone(repo.attachment_path(self.db, ticket, "other.pdf"))
        # A referenced file that is missing on disk is also not served.
        self.assertIsNone(repo.attachment_path(self.db, ticket, "doc_1.pdf"))
        # Path traversal is refused.
        self.assertIsNone(repo.attachment_path(self.db, ticket, "../doc_1.pdf"))


if __name__ == "__main__":
    unittest.main()
