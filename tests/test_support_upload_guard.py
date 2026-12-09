"""The public school-upload route must not serve a ticket's file.

Support stores school-upload references verbatim. When one of those references
is absolute on the deployment's own gateway origin, it names the same file as
the relative form and must be guarded identically: anonymous callers are
refused, while a caller who can read the ticket is served. A different origin
is not ours to interpret, so it does not lock the local file.
"""
import sys
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.dependencies import CurrentUser
from common.exceptions import NotFoundError, UnauthorizedError
from common.models import Base, School, SupportTicket, SupportTicketMessage

ROOT = Path(__file__).resolve().parents[1]

# schools_service/router.py uses bare `import repository` and
# `from schemas import ...`, so importing it means putting the service directory
# on sys.path. Pop the bare names first and restore them afterwards, the same
# way test_school_branding.py does.
_BARE = ("service", "router", "schemas", "repository")

TABLES = ("schools", "users", "support_tickets", "support_ticket_messages")
ORIGIN = "http://localhost:8000"


class SupportUploadGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = {name: sys.modules.pop(name, None) for name in _BARE}
        sys.path.insert(0, str(ROOT / "services" / "schools_service"))
        import router as schools_router  # noqa: PLC0415  (deliberately late)

        cls.guard = staticmethod(schools_router._guard_support_referenced_file)
        cls.engine = create_engine("sqlite://")
        Base.metadata.create_all(
            cls.engine,
            tables=[Base.metadata.tables[name] for name in TABLES],
        )
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        sys.path.remove(str(ROOT / "services" / "schools_service"))
        for name in _BARE:
            sys.modules.pop(name, None)
        for name, mod in cls._saved.items():
            if mod is not None:
                sys.modules[name] = mod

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


if __name__ == "__main__":
    unittest.main()
