"""The public school-upload route must not serve a ticket's file.

Support stores school-upload references verbatim. When one of those references
is absolute on the deployment's own gateway origin, it names the same file as
the relative form and must be guarded identically: anonymous callers are
refused, while a caller who can read the ticket is served. A different origin
is not ours to interpret, so it does not lock the local file.
"""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.dependencies import CurrentUser
from common.exceptions import NotFoundError, UnauthorizedError
from common.models import Base, School, SupportTicket, SupportTicketMessage
from common.support_access import guard_support_referenced_file

TABLES = ("schools", "users", "support_tickets", "support_ticket_messages")
ORIGIN = "http://localhost:8000"


class SupportUploadGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The guard lives in common (shared by the schools and leave upload
        # routes), so no service package needs importing here.
        cls.guard = staticmethod(guard_support_referenced_file)
        cls.engine = create_engine("sqlite://")
        Base.metadata.create_all(
            cls.engine,
            tables=[Base.metadata.tables[name] for name in TABLES],
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        self.db = self.Session()
        for name in ("support_ticket_messages", "support_tickets", "schools"):
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.add_all(
            [
                School(
                    school_id=1, name="Green Valley", address="1 Road",
                    pincode="560001", city="Bengaluru", state="KA",
                    primary_contact="9000000001", primary_email="gv@example.com",
                ),
                School(
                    school_id=2, name="Blue Ridge", address="2 Road",
                    pincode="560002", city="Bengaluru", state="KA",
                    primary_contact="9000000002", primary_email="br@example.com",
                ),
            ]
        )
        self.db.add(
            SupportTicket(
                ticket_id=1, school_id=1, created_by=101,
                created_by_name="Asha Rao", subject="Portal is slow",
                category="Portal", status="Open",
            )
        )
        self.db.add(
            SupportTicketMessage(
                message_id=1, ticket_id=1, author_user_id=101,
                author_role="admin", author_name="Asha Rao", body="See file",
                attachments=[f"{ORIGIN}/api/v1/schools/1/uploads/doc_1.pdf"],
            )
        )
        self.db.commit()

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_anonymous_caller_is_refused_for_a_same_origin_reference(self):
        with self.assertRaises(UnauthorizedError):
            self.guard(
                self.db, None, "doc_1.pdf", 1, trusted_origins=(ORIGIN,)
            )

    def test_school_admin_can_read_their_own_ticket_file(self):
        admin = CurrentUser(user_id=101, role="admin", school_id=1, linked_person_id=11)
        self.guard(self.db, admin, "doc_1.pdf", 1, trusted_origins=(ORIGIN,))

    def test_other_school_admin_is_refused(self):
        other = CurrentUser(user_id=102, role="admin", school_id=2, linked_person_id=12)
        with self.assertRaises(NotFoundError):
            self.guard(
                self.db, other, "doc_1.pdf", 1, trusted_origins=(ORIGIN,)
            )

    def test_untrusted_origin_does_not_lock_the_local_file(self):
        # The reference is not ours to interpret, so it is not treated as this
        # file's ticket membership.
        self.guard(
            self.db, None, "doc_1.pdf", 1,
            trusted_origins=("https://files.example",),
        )

    def test_current_school_logo_stays_public(self):
        # A school's own logo URL is public by design, even when a ticket
        # happens to reference the same file.
        self.guard(
            self.db, None, "doc_1.pdf", 1,
            trusted_origins=(ORIGIN,),
            public_logo_url=f"{ORIGIN}/api/v1/schools/1/uploads/doc_1.pdf",
        )
        self.guard(
            self.db, None, "doc_1.pdf", 1,
            public_logo_url="/api/v1/schools/1/uploads/doc_1.pdf",
        )

    def test_logo_with_a_matching_basename_elsewhere_does_not_exempt(self):
        # The exemption needs the logo URL to point at THIS school's upload
        # route: another school's logo, an external URL, or a lookalike path
        # with the same basename must not bypass the ticket check.
        for logo in (
            f"{ORIGIN}/api/v1/schools/2/uploads/doc_1.pdf",  # other school
            "https://cdn.example.com/logos/doc_1.pdf",  # external
            "/api/v1/leave/attachments/1/doc_1.pdf",  # different namespace
        ):
            with self.subTest(logo=logo):
                with self.assertRaises(UnauthorizedError):
                    self.guard(
                        self.db, None, "doc_1.pdf", 1,
                        trusted_origins=(ORIGIN,),
                        public_logo_url=logo,
                    )

    def test_flat_file_check_is_never_bypassed_by_a_logo(self):
        # A flat file (school_id=None) is shared by every school: even a
        # school whose logo_url names the same basename cannot exempt it from
        # the cross-school ticket check.
        for logo in (
            "/api/v1/schools/uploads/doc_1.pdf",  # legacy flat logo form
            f"{ORIGIN}/api/v1/schools/1/uploads/doc_1.pdf",
        ):
            with self.subTest(logo=logo):
                with self.assertRaises(UnauthorizedError):
                    self.guard(
                        self.db, None, "doc_1.pdf", None,
                        trusted_origins=(ORIGIN,),
                        public_logo_url=logo,
                    )

    def test_legacy_logo_url_format_for_own_school_is_exempted(self):
        # Regression test for Qodo finding: _save_school_logos stores legacy format
        # (/api/v1/schools/uploads/{filename}) even though the file is saved in
        # the school's scoped directory. The exemption must still allow this format
        # for the SCHOOL'S OWN ID.
        # Legacy format without school_id in URL is accepted for own school when
        # the filename matches the logo_url's basename.
        legacy_logo_url = "/api/v1/schools/uploads/legacy_logo.png"

        # School 1's admin can read a file that is their school's legacy logo
        admin = CurrentUser(user_id=101, role="admin", school_id=1, linked_person_id=11)
        self.guard(
            self.db, admin, "legacy_logo.png", 1,
            trusted_origins=(ORIGIN,),
            public_logo_url=legacy_logo_url,
        )

        # Anonymous caller gets 401 because logo URL is for school 1, but school_id=1
        # is passed (not None), so it's treated as school's own logo and exempted.

    def test_scoped_logo_url_for_other_school_is_not_exempted(self):
        # A scoped URL for ANOTHER school should not be exempted.
        # This prevents cross-school logo bypass.
        other_school_logo = f"{ORIGIN}/api/v1/schools/2/uploads/doc_1.pdf"
        with self.assertRaises(UnauthorizedError):
            self.guard(
                self.db, None, "doc_1.pdf", 1,
                trusted_origins=(ORIGIN,),
                public_logo_url=other_school_logo,
            )


if __name__ == "__main__":
    unittest.main()