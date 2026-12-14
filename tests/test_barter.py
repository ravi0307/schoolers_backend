"""
Parent Portal Barter backend tests.

Runs against in-memory SQLite with the barter tables only, so it needs no live
Postgres. Covers marketplace retrieval and filters, ownership, request state
machine, transactions, favourites, images, inquiries and cross-school isolation
(the marketplace's most important rule).
"""
import ast
import asyncio
import unittest
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from common.config import settings
from common.dependencies import CurrentUser
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError
from common.models import (
    Base, BarterFavourite, BarterImage, BarterInquiry, BarterListing,
    BarterReport, BarterRequest, BarterTransaction, Parent, School, User,
)
import services.barter_service.repository as repo
from services.barter_service.schemas import (
    BarterCreate, BarterUpdate, CounterUpdate, RequestCreate,
    _parse_price_amount, normalize_legacy_create_payload,
    normalize_legacy_update_payload,
)
from services.barter_service.uploads import declared_upload_size, read_upload_limited

TABLES = [
    "schools", "users", "parents", "barter_listings", "barter_requests",
    "barter_transactions", "barter_favourites", "barter_images",
    "barter_inquiries", "barter_reports",
]

SCHOOL_A = 1
SCHOOL_B = 2
NOW = datetime(2026, 11, 27, 10, 0, 0)
def _rendered_png() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (2, 2), "green").save(buffer, format="PNG")
    return buffer.getvalue()


PNG_BYTES = _rendered_png()
TRUNCATED_PNG_BYTES = PNG_BYTES[:20]


class FakeUpload:
    """Minimal UploadFile shape for the bounded-read helper tests."""

    def __init__(self, chunks, *, size=None, content_length=None):
        self.chunks = list(chunks)
        self.size = size
        self.headers = {}
        if content_length is not None:
            self.headers["content-length"] = str(content_length)
        self.read_sizes = []

    async def read(self, size=-1):
        self.read_sizes.append(size)
        return self.chunks.pop(0) if self.chunks else b""


class BarterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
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
        self._seed()
        self.parent_a = CurrentUser(user_id=10, role="parent", school_id=SCHOOL_A, linked_person_id=100)
        self.parent_b = CurrentUser(user_id=11, role="parent", school_id=SCHOOL_A, linked_person_id=101)
        self.parent_d = CurrentUser(user_id=13, role="parent", school_id=SCHOOL_A, linked_person_id=103)
        self.parent_other_school = CurrentUser(
            user_id=12, role="parent", school_id=SCHOOL_B, linked_person_id=102
        )

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def _seed(self):
        db = self.db
        db.add_all([
            School(school_id=SCHOOL_A, name="School A", address="A", pincode="1",
                   city="City", state="State", primary_contact="111",
                   primary_email="a@example.com", status="Active"),
            School(school_id=SCHOOL_B, name="School B", address="B", pincode="2",
                   city="City", state="State", primary_contact="222",
                   primary_email="b@example.com", status="Active"),
        ])
        db.add_all([
            Parent(parent_id=100, school_id=SCHOOL_A, name="Parent A", phone="900", email="a@example.com"),
            Parent(parent_id=101, school_id=SCHOOL_A, name="Parent B", phone="901", email="b@example.com"),
            Parent(parent_id=103, school_id=SCHOOL_A, name="Parent D", phone="903", email="d@example.com"),
            Parent(parent_id=102, school_id=SCHOOL_B, name="Parent C", phone="902", email="c@example.com"),
        ])
        db.add_all([
            User(user_id=10, school_id=SCHOOL_A, role="parent", username="parenta",
                 password_hash="x", linked_person_id=100),
            User(user_id=11, school_id=SCHOOL_A, role="parent", username="parentb",
                 password_hash="x", linked_person_id=101),
            User(user_id=13, school_id=SCHOOL_A, role="parent", username="parentd",
                 password_hash="x", linked_person_id=103),
            User(user_id=12, school_id=SCHOOL_B, role="parent", username="parentc",
                 password_hash="x", linked_person_id=102),
        ])
        db.commit()

    def _listing(self, listing_id, *, school_id=SCHOOL_A, seller=10, seller_name="Parent A",
                 title="Maths textbook", listing_type="sale", price_amount=200,
                 category="books_stationery", condition="good", status="active",
                 is_active=True, created_at=None, expires_at=None):
        row = BarterListing(
            listing_id=listing_id, school_id=school_id, seller_user_id=seller,
            listed_by=seller_name, title=title, price="Free" if listing_type == "free" else f"₹{price_amount}",
            price_amount=None if listing_type in ("free", "exchange") else price_amount,
            listing_type=listing_type, category=category, condition=condition,
            exchange_item="Expected book" if listing_type == "exchange" else None,
            status=status, is_active=is_active,
            created_at=created_at or NOW - timedelta(days=listing_id),
            expires_at=expires_at,
        )
        self.db.add(row)
        self.db.commit()
        return row

    def _payload(self, **overrides):
        data = {
            "title": "School blazer",
            "listing_type": "sale",
            "condition": "good",
            "category": "uniforms",
            "price_amount": 700,
            "description": "Size 32, gently used",
            "pickup_location": "School gate",
        }
        data.update(overrides)
        return data

    # ------------------------------------------------------------------
    # Marketplace retrieval and filtering
    # ------------------------------------------------------------------
    def test_listings_are_school_scoped_and_only_active(self):
        self._listing(1, title="School A book")
        self._listing(2, school_id=SCHOOL_B, seller=12, seller_name="Parent C", title="School B book")
        self._listing(3, title="Withdrawn book", status="withdrawn", is_active=False)
        self._listing(4, title="Draft book", status="draft", is_active=True)
        self._listing(5, title="Expired book", expires_at=NOW - timedelta(days=1))

        # Expiry is relative to the repository clock, not the test runner's
        # wall clock; freezing it keeps this assertion deterministic.
        with patch.object(repo, "_now", return_value=NOW):
            result = repo.list_listings(self.db, SCHOOL_A, self.parent_a)
        titles = {item["title"] for item in result["items"]}
        self.assertEqual(titles, {"School A book"})
        self.assertEqual(result["total"], 1)

    def test_legacy_catalogue_returns_more_than_one_page(self):
        for listing_id in range(1, 106):
            self._listing(listing_id, title=f"Listing {listing_id}")
        items = repo.legacy_active_listings(self.db, SCHOOL_A, self.parent_a)
        self.assertEqual(len(items), 105)
        self.assertEqual(items[0]["title"], "Listing 1")

    def test_cross_school_listing_cannot_be_fetched_by_id(self):
        self._listing(77, school_id=SCHOOL_B, seller=12, seller_name="Parent C")
        with self.assertRaises(NotFoundError):
            repo.get_listing(self.db, SCHOOL_A, self.parent_a, 77)

    def test_search_category_type_condition_price_and_sort(self):
        self._listing(1, title="Maths textbook", category="books_stationery", price_amount=200)
        self._listing(2, title="Hockey stick", category="sports", price_amount=900, listing_type="sale")
        self._listing(3, title="Free calculator", category="electronics", listing_type="free", price_amount=0)
        self._listing(4, title="School bag", category="bags", listing_type="exchange", price_amount=None)

        self.assertEqual(repo.list_listings(self.db, SCHOOL_A, self.parent_a, search="maths")["total"], 1)
        self.assertEqual(repo.list_listings(self.db, SCHOOL_A, self.parent_a, category="sports")["total"], 1)
        self.assertEqual(repo.list_listings(self.db, SCHOOL_A, self.parent_a, listing_type="free")["total"], 1)
        self.assertEqual(repo.list_listings(self.db, SCHOOL_A, self.parent_a, condition="new")["total"], 0)
        self.assertEqual(repo.list_listings(self.db, SCHOOL_A, self.parent_a, min_price=500)["total"], 1)
        self.assertEqual(repo.list_listings(self.db, SCHOOL_A, self.parent_a, max_price=250)["total"], 1)
        self.assertEqual(repo.list_listings(self.db, SCHOOL_A, self.parent_a, location="gate")["total"], 0)
        asc = repo.list_listings(self.db, SCHOOL_A, self.parent_a, sort="price_asc")["items"]
        self.assertEqual([item["listing_id"] for item in asc], [1, 2, 3, 4])
        desc = repo.list_listings(self.db, SCHOOL_A, self.parent_a, sort="price_desc")["items"]
        self.assertEqual([item["listing_id"] for item in desc], [2, 1, 3, 4])

    def test_detail_increments_views_only_for_other_parents(self):
        self._listing(1)
        first = repo.get_listing(self.db, SCHOOL_A, self.parent_b, 1)
        self.assertEqual(first["views"], 1)
        own = repo.get_listing(self.db, SCHOOL_A, self.parent_a, 1)
        self.assertEqual(own["views"], 1)
        self.assertTrue(own["is_own"])

    # ------------------------------------------------------------------
    # Listing lifecycle
    # ------------------------------------------------------------------
    def test_create_listing_derives_owner_from_token(self):
        result = repo.create_listing(self.db, SCHOOL_A, self.parent_a, self._payload())
        self.assertEqual(result["seller_user_id"], 10)
        self.assertEqual(result["seller_name"], "Parent A")
        self.assertEqual(result["school_id"], SCHOOL_A)
        self.assertEqual(result["status"], "active")
        self.assertEqual(result["price_amount"], 700)
        self.assertIn("700", result["price"])

    def test_create_free_and_exchange_listings_have_no_price(self):
        free = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a,
            self._payload(listing_type="free", price_amount=None),
        )
        exchange = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a,
            self._payload(listing_type="exchange", price_amount=None, exchange_item="Physics book"),
        )
        self.assertEqual(free["price"], "Free")
        self.assertIsNone(free["price_amount"])
        self.assertEqual(exchange["price"], "Exchange")
        self.assertEqual(exchange["exchange_item"], "Physics book")

    def test_sale_requires_price_and_publish_requires_condition(self):
        with self.assertRaises(AppError):
            repo.create_listing(
                self.db, SCHOOL_A, self.parent_a,
                self._payload(price_amount=None),
            )
        with self.assertRaises(AppError):
            repo.create_listing(
                self.db, SCHOOL_A, self.parent_a,
                self._payload(condition=None),
            )
        draft = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a,
            self._payload(status="draft", condition=None),
        )
        self.assertEqual(draft["status"], "draft")

    def test_only_owner_can_update_and_complete_listings_are_immutable(self):
        self._listing(1)
        with self.assertRaises(ForbiddenError):
            repo.update_listing(self.db, SCHOOL_A, self.parent_b, 1, {"title": "Hacked"})
        updated = repo.update_listing(self.db, SCHOOL_A, self.parent_a, 1, {"title": "New title"})
        self.assertEqual(updated["title"], "New title")
        self._listing(2, status="completed", is_active=False)
        with self.assertRaises(ForbiddenError):
            repo.update_listing(self.db, SCHOOL_A, self.parent_a, 2, {"title": "Changed"})

    def test_status_transitions_withdrawal_and_cross_school_owner(self):
        self._listing(1)
        with self.assertRaises(ConflictError):
            repo.set_listing_status(self.db, SCHOOL_A, self.parent_a, 1, "completed")
        reserved = repo.set_listing_status(self.db, SCHOOL_A, self.parent_a, 1, "reserved")
        self.assertEqual(reserved["status"], "reserved")
        released = repo.set_listing_status(self.db, SCHOOL_A, self.parent_a, 1, "active")
        self.assertEqual(released["status"], "active")
        repo.delete_listing(self.db, SCHOOL_A, self.parent_a, 1)
        self.assertEqual(repo.list_listings(self.db, SCHOOL_A, self.parent_a)["total"], 0)
        self._listing(2, school_id=SCHOOL_B, seller=12, seller_name="Parent C")
        with self.assertRaises(NotFoundError):
            repo.set_listing_status(self.db, SCHOOL_A, self.parent_b, 2, "withdrawn")

    def test_summary_counts_come_from_database(self):
        self._listing(1, seller=10, seller_name="Parent A")
        self._listing(2, seller=11, seller_name="Parent B")
        self.db.add(BarterRequest(
            school_id=SCHOOL_A, listing_id=2, requester_user_id=10, owner_user_id=11,
            request_type="purchase", offered_price=200, status="pending",
        ))
        self.db.add(BarterTransaction(
            school_id=SCHOOL_A, listing_id=1, seller_id=10, buyer_id=11,
            transaction_type="sale", final_price=200, status="completed",
            completed_at=NOW,
        ))
        self.db.commit()
        result = repo.summary(self.db, SCHOOL_A, self.parent_a)
        self.assertEqual(result["school_name"], "School A")
        self.assertEqual(result["available_items"], 2)
        self.assertEqual(result["my_active_listings"], 1)
        self.assertEqual(result["my_pending_requests"], 1)
        self.assertEqual(result["completed_exchanges"], 1)

    # ------------------------------------------------------------------
    # Requests and offers
    # ------------------------------------------------------------------
    def test_request_cannot_target_own_or_inactive_or_cross_school_listing(self):
        own = self._listing(1, seller=10, seller_name="Parent A")
        self._listing(2, status="withdrawn", is_active=False)
        self._listing(3, school_id=SCHOOL_B, seller=12, seller_name="Parent C")
        with self.assertRaises(ForbiddenError):
            repo.create_request(self.db, SCHOOL_A, self.parent_a, {"listing_id": own.listing_id, "offered_price": 100})
        with self.assertRaises(NotFoundError):
            repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 2, "offered_price": 100})
        with self.assertRaises(NotFoundError):
            repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 3, "offered_price": 100})

    def test_request_type_must_match_listing_type(self):
        self._listing(1, listing_type="sale")
        free = self._listing(2, listing_type="free", price_amount=None)
        exchange = self._listing(3, listing_type="exchange", price_amount=None)
        with self.assertRaises(AppError):
            repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 2, "offered_price": 5})
        with self.assertRaises(AppError):
            repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 3, "offered_price": 5})
        with self.assertRaises(AppError):
            repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "request_type": "exchange"})
        row = repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150})
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["seller_name"], "Parent A")

    def test_duplicate_active_requests_are_rejected(self):
        self._listing(1)
        repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150})
        with self.assertRaises(ConflictError):
            repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 160})

    def test_accept_reserves_listing_and_blocks_second_reservation(self):
        self._listing(1)
        first = repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150})
        second = repo.create_request(self.db, SCHOOL_A, self.parent_d, {"listing_id": 1, "offered_price": 180})
        with self.assertRaises(ForbiddenError):
            repo.respond_request(self.db, SCHOOL_A, self.parent_b, first["request_id"], "accept")
        accepted = repo.respond_request(self.db, SCHOOL_A, self.parent_a, first["request_id"], "accept")
        self.assertEqual(accepted["status"], "accepted")
        listing = self.db.query(BarterListing).filter_by(listing_id=1).one()
        self.assertEqual(listing.status, "reserved")
        self.assertFalse(listing.is_active)
        self.assertEqual(
            self.db.query(BarterRequest).filter_by(request_id=second["request_id"]).one().status,
            "rejected",
        )
        transactions = self.db.query(BarterTransaction).filter_by(listing_id=1).all()
        self.assertEqual(len(transactions), 1)
        with self.assertRaises(ConflictError):
            repo.respond_request(self.db, SCHOOL_A, self.parent_a, second["request_id"], "accept")

    def test_reject_withdraw_and_counter(self):
        self._listing(1)
        row = repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150})
        with self.assertRaises(ForbiddenError):
            repo.respond_request(self.db, SCHOOL_A, self.parent_d, row["request_id"], "reject")
        rejected = repo.respond_request(self.db, SCHOOL_A, self.parent_a, row["request_id"], "reject")
        self.assertEqual(rejected["status"], "rejected")
        other = repo.create_request(self.db, SCHOOL_A, self.parent_d, {"listing_id": 1, "offered_price": 140})
        countered = repo.counter_request(
            self.db, SCHOOL_A, self.parent_a, other["request_id"], {"counter_price": 170}
        )
        self.assertEqual(countered["status"], "countered")
        withdrawn = repo.respond_request(self.db, SCHOOL_A, self.parent_d, other["request_id"], "withdraw")
        self.assertEqual(withdrawn["status"], "withdrawn")

    def test_exchange_requires_own_same_school_listing(self):
        self._listing(1, listing_type="exchange", seller=10, seller_name="Parent A", price_amount=None)
        own = self._listing(2, listing_type="exchange", seller=11, seller_name="Parent B", price_amount=None)
        cross = self._listing(3, school_id=SCHOOL_B, seller=12, seller_name="Parent C", listing_type="exchange", price_amount=None)
        with self.assertRaises(ForbiddenError):
            repo.create_request(
                self.db, SCHOOL_A, self.parent_b,
                {"listing_id": 1, "request_type": "exchange", "exchange_listing_id": cross.listing_id},
            )
        row = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": 1, "request_type": "exchange", "exchange_listing_id": own.listing_id},
        )
        self.assertEqual(row["exchange_item_title"], "Maths textbook")
        self.assertIsNone(row["offered_price"])

    def test_request_lists_are_directional_and_school_scoped(self):
        self._listing(1, seller=10, seller_name="Parent A")
        self.db.add(BarterRequest(
            request_id=1, school_id=SCHOOL_A, listing_id=1,
            requester_user_id=11, owner_user_id=10,
            request_type="purchase", offered_price=150, status="pending",
        ))
        # This row uses the School A participants but belongs to School B, so
        # dropping the school filter would change the asserted IDs and totals.
        self.db.add(BarterRequest(
            request_id=2, school_id=SCHOOL_B, listing_id=1,
            requester_user_id=11, owner_user_id=10,
            request_type="purchase", offered_price=150, status="pending",
        ))
        self.db.add(BarterRequest(
            request_id=3, school_id=SCHOOL_B, listing_id=1,
            requester_user_id=12, owner_user_id=12,
            request_type="purchase", offered_price=150, status="pending",
        ))
        self.db.commit()
        received = repo.list_requests(self.db, SCHOOL_A, self.parent_a, direction="received")
        sent = repo.list_requests(self.db, SCHOOL_A, self.parent_b, direction="sent")
        self.assertEqual([row["request_id"] for row in received["items"]], [1])
        self.assertEqual(received["total"], 1)
        self.assertEqual([row["request_id"] for row in sent["items"]], [1])
        self.assertEqual(sent["total"], 1)
        self.assertEqual(repo.list_requests(self.db, SCHOOL_B, self.parent_other_school, direction="received")["total"], 1)

    # ------------------------------------------------------------------
    # Transactions
    # ------------------------------------------------------------------
    def test_transaction_completes_only_after_both_confirmations(self):
        self._listing(1)
        request = repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150})
        repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")
        rows = repo.list_transactions(self.db, SCHOOL_A, self.parent_a)["items"]
        self.assertEqual(len(rows), 1)
        transaction_id = rows[0]["transaction_id"]
        # Non-participants get the same 404 as a missing transaction, whatever
        # its status, so transaction state cannot be probed by school peers.
        with self.assertRaises(NotFoundError):
            repo.confirm_transaction(self.db, SCHOOL_A, self.parent_d, transaction_id, "buyer")
        pending = repo.confirm_transaction(self.db, SCHOOL_A, self.parent_b, transaction_id, "buyer")
        self.assertEqual(pending["status"], "pending")
        done = repo.confirm_transaction(self.db, SCHOOL_A, self.parent_a, transaction_id, "seller")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(self.db.query(BarterListing).filter_by(listing_id=1).one().status, "completed")
        self.assertEqual(
            self.db.query(BarterRequest).filter_by(request_id=request["request_id"]).one().status,
            "completed",
        )

    def test_cannot_access_other_school_transaction(self):
        self.db.add(BarterTransaction(
            school_id=SCHOOL_B, listing_id=None, seller_id=12, buyer_id=12,
            transaction_type="sale", status="completed", completed_at=NOW,
        ))
        self.db.commit()
        with self.assertRaises(NotFoundError):
            repo.get_transaction(self.db, SCHOOL_A, self.parent_a, 1)

    # ------------------------------------------------------------------
    # Favourites and images
    # ------------------------------------------------------------------
    def test_favourites_are_unique_and_school_scoped(self):
        self._listing(1)
        self._listing(2, school_id=SCHOOL_B, seller=12, seller_name="Parent C")
        first = repo.add_favourite(self.db, SCHOOL_A, self.parent_b, 1)
        second = repo.add_favourite(self.db, SCHOOL_A, self.parent_b, 1)
        self.assertTrue(first["added"])
        self.assertFalse(second["added"])
        self.assertEqual(len(repo.list_favourites(self.db, SCHOOL_A, self.parent_b)), 1)
        with self.assertRaises(NotFoundError):
            repo.add_favourite(self.db, SCHOOL_A, self.parent_b, 2)
        repo.remove_favourite(self.db, SCHOOL_A, self.parent_b, 1)
        self.assertEqual(repo.list_favourites(self.db, SCHOOL_A, self.parent_b), [])

    def test_favourites_show_cent_accurate_price_and_redact_drafts(self):
        listing = self._listing(1, price_amount=123456.78)
        # Simulate a legacy rounded display string; reads must use the stored
        # numeric amount so display, filters and sorting stay consistent.
        listing.price = "₹123457"
        self.db.commit()
        repo.add_favourite(self.db, SCHOOL_A, self.parent_b, 1)
        self.assertEqual(
            repo.get_listing(self.db, SCHOOL_A, self.parent_b, 1)["price"],
            "₹123456.78",
        )
        self.assertEqual(
            repo.list_favourites(self.db, SCHOOL_A, self.parent_b)[0]["price"],
            "₹123456.78",
        )

        listing.title = "Unpublished title"
        listing.status = "draft"
        listing.price_amount = 999
        self.db.commit()
        favourite = repo.list_favourites(self.db, SCHOOL_A, self.parent_b)[0]
        self.assertEqual(favourite["title"], repo.REDACTED_TITLE)
        # A later draft price is private: it must not leak to a non-owner.
        self.assertNotEqual(favourite["price"], "₹999.00")
        self.assertEqual(favourite["price"], repo.REDACTED_PRICE)
        repo.remove_favourite(self.db, SCHOOL_A, self.parent_b, 1)
        self.assertEqual(repo.list_favourites(self.db, SCHOOL_A, self.parent_b), [])

    def test_images_must_belong_to_uploader_and_school(self):
        own = BarterImage(
            school_id=SCHOOL_A, uploader_user_id=10, file_name="image_a.png",
            file_url="/api/v1/barter/images/1", is_active=True,
        )
        cross = BarterImage(
            school_id=SCHOOL_B, uploader_user_id=12, file_name="image_b.png",
            file_url="/api/v1/barter/images/2", is_active=True,
        )
        self.db.add_all([own, cross])
        self.db.commit()
        result = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a,
            self._payload(image_ids=[own.image_id]),
        )
        self.assertEqual(result["images"][0]["image_id"], own.image_id)
        with self.assertRaises(ForbiddenError):
            repo.create_listing(
                self.db, SCHOOL_A, self.parent_a,
                self._payload(image_ids=[cross.image_id]),
            )
        with self.assertRaises(ForbiddenError):
            repo.create_listing(
                self.db, SCHOOL_A, self.parent_b,
                self._payload(image_ids=[own.image_id]),
            )

    def test_cross_school_image_cannot_be_read(self):
        listing_b = self._listing(
            2, school_id=SCHOOL_B, seller=12, seller_name="Parent C"
        )
        image = BarterImage(
            school_id=SCHOOL_B, uploader_user_id=12, listing_id=listing_b.listing_id,
            file_name="image_b.png", file_url="/api/v1/barter/images/1", is_active=True,
        )
        self.db.add(image)
        self.db.commit()
        # Attach the image to a published School B listing. Without the image
        # school filter, the School A lookup would reach _visible_listing and
        # only then fail; the mock makes that regression observable.
        with patch.object(repo, "resolve_upload_path", return_value=Path("image_b.png")) as resolver, patch.object(
            repo, "_visible_listing", wraps=repo._visible_listing
        ) as visible:
            path, filename = repo.image_path(
                self.db, SCHOOL_B, self.parent_other_school, image.image_id
            )
            self.assertEqual((path, filename), (Path("image_b.png"), "image_b.png"))
            resolver.assert_called_once()

            resolver.reset_mock()
            visible.reset_mock()
            with self.assertRaises(NotFoundError):
                repo.image_path(self.db, SCHOOL_A, self.parent_b, image.image_id)
            resolver.assert_not_called()
            visible.assert_not_called()

    # ------------------------------------------------------------------
    # Inquiries and reports
    # ------------------------------------------------------------------
    def test_inquiry_thread_reply_and_close(self):
        self._listing(1)
        with self.assertRaises(ForbiddenError):
            repo.create_inquiry(self.db, SCHOOL_A, self.parent_a, {"listing_id": 1, "body": "Hi"})
        inquiry = repo.create_inquiry(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "body": "Is this available?"})
        self.assertEqual(inquiry["other_parent_name"], "Parent A")
        replied = repo.reply_inquiry(self.db, SCHOOL_A, self.parent_a, inquiry["inquiry_id"], "Yes it is")
        self.assertEqual(len(replied["messages"]), 2)
        closed = repo.close_inquiry(self.db, SCHOOL_A, self.parent_b, inquiry["inquiry_id"])
        self.assertEqual(closed["status"], "closed")
        with self.assertRaises(ConflictError):
            repo.reply_inquiry(self.db, SCHOOL_A, self.parent_a, inquiry["inquiry_id"], "Again")

    def test_inquiry_rate_limit_and_cross_school_isolation(self):
        for listing_id in range(1, 7):
            self._listing(listing_id)
        for listing_id in range(1, 6):
            repo.create_inquiry(
                self.db, SCHOOL_A, self.parent_b,
                {"listing_id": listing_id, "body": "Interested"},
            )
        with self.assertRaises(AppError):
            repo.create_inquiry(self.db, SCHOOL_A, self.parent_b, {"listing_id": 6, "body": "Interested"})
        cross = self._listing(7, school_id=SCHOOL_B, seller=12, seller_name="Parent C")
        with self.assertRaises(NotFoundError):
            repo.create_inquiry(self.db, SCHOOL_A, self.parent_b, {"listing_id": cross.listing_id, "body": "Hi"})

    def test_inquiry_whitespace_is_rejected_and_history_redacts_drafts(self):
        listing = self._listing(1, title="Public title")
        with self.assertRaisesRegex(AppError, "Message must be between"):
            repo.create_inquiry(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "body": "   "})
        self.assertEqual(repo.list_inquiries(self.db, SCHOOL_A, self.parent_b), [])

        inquiry = repo.create_inquiry(
            self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "body": "  Is this free?  "}
        )
        self.assertEqual(inquiry["messages"][0]["body"], "Is this free?")
        listing.title = "Secret draft title"
        listing.status = "draft"
        self.db.commit()
        self.assertEqual(
            repo.list_inquiries(self.db, SCHOOL_A, self.parent_a)[0]["item_title"],
            repo.REDACTED_TITLE,
        )

    def test_legacy_whitespace_inquiry_body_does_not_break_history(self):
        self._listing(1)
        inquiry = repo.create_inquiry(
            self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "body": "Hello"}
        )
        row = self.db.query(BarterInquiry).filter(
            BarterInquiry.inquiry_id == inquiry["inquiry_id"]
        ).one()
        messages = [dict(message) for message in row.messages]
        messages[0]["body"] = "   "
        row.messages = messages
        self.db.commit()
        # Old rows were stored before whitespace input was rejected; reads must
        # stay tolerant even though new input is validated.
        self.assertEqual(
            repo.list_inquiries(self.db, SCHOOL_A, self.parent_b)[0]["messages"][0]["body"],
            "   ",
        )

    def test_report_is_school_scoped(self):
        self._listing(1)
        cross = self._listing(2, school_id=SCHOOL_B, seller=12, seller_name="Parent C")
        report = repo.create_report(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": 1, "reason": "misleading", "details": "Wrong condition"},
        )
        self.assertEqual(report["school_id"], SCHOOL_A)
        with self.assertRaises(NotFoundError):
            repo.create_report(
                self.db, SCHOOL_A, self.parent_b,
                {"listing_id": cross.listing_id, "reason": "prohibited"},
            )

    # ------------------------------------------------------------------
    # PR #97 review regressions
    # ------------------------------------------------------------------
    def test_saved_image_url_uses_numeric_serving_id(self):
        with patch.object(repo, "save_media", return_value="image_review.png"):
            created = repo.save_images(
                self.db, SCHOOL_A, self.parent_a,
                [{"data": PNG_BYTES, "content_type": "image/png"}],
            )
        expected = f"/api/v1/barter/images/{created[0]['image_id']}"
        self.assertEqual(created[0]["file_url"], expected)
        row = self.db.query(BarterImage).filter_by(image_id=created[0]["image_id"]).one()
        self.assertEqual(row.file_url, expected)
        self.assertEqual(row.file_name, "image_review.png")

    def test_image_access_requires_public_listing_and_active_parent(self):
        listing = self._listing(1)
        image = BarterImage(
            school_id=SCHOOL_A, uploader_user_id=10, listing_id=listing.listing_id,
            file_name="image_a.png", file_url="/api/v1/barter/images/1", is_active=True,
        )
        self.db.add(image)
        self.db.commit()
        with patch.object(repo, "resolve_upload_path", return_value=Path("image_a.png")):
            path, filename = repo.image_path(self.db, SCHOOL_A, self.parent_b, image.image_id)
            self.assertEqual(filename, "image_a.png")
            self.assertEqual(path, Path("image_a.png"))

            # The uploader may preview its own unattached photo.
            image.listing_id = None
            self.db.commit()
            repo.image_path(self.db, SCHOOL_A, self.parent_a, image.image_id)
            with self.assertRaises(NotFoundError):
                repo.image_path(self.db, SCHOOL_A, self.parent_b, image.image_id)

            # A draft listing is not publishable to other parents.
            image.listing_id = listing.listing_id
            listing.status = "draft"
            self.db.commit()
            with self.assertRaises(NotFoundError):
                repo.image_path(self.db, SCHOOL_A, self.parent_b, image.image_id)

            # An unexpired token is not enough after deactivation.
            self.db.query(User).filter_by(user_id=11).one().is_active = False
            self.db.commit()
            with self.assertRaises(ForbiddenError):
                repo.image_path(self.db, SCHOOL_A, self.parent_b, image.image_id)

    def test_exchange_accept_reserves_both_listings_and_rejects_competitors(self):
        target = self._listing(1, listing_type="exchange", seller=10, seller_name="Parent A", price_amount=None)
        offered = self._listing(2, listing_type="exchange", seller=11, seller_name="Parent B", price_amount=None)
        other_offered = self._listing(3, listing_type="exchange", seller=13, seller_name="Parent D", price_amount=None)
        first = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": target.listing_id, "request_type": "exchange", "exchange_listing_id": offered.listing_id},
        )
        competing = repo.create_request(
            self.db, SCHOOL_A, self.parent_d,
            {"listing_id": target.listing_id, "request_type": "exchange", "exchange_listing_id": other_offered.listing_id},
        )
        targeting_offered = repo.create_request(
            self.db, SCHOOL_A, self.parent_a,
            {"listing_id": offered.listing_id, "request_type": "exchange", "exchange_listing_id": target.listing_id},
        )
        accepted = repo.respond_request(self.db, SCHOOL_A, self.parent_a, first["request_id"], "accept")
        self.assertEqual(accepted["status"], "accepted")

        for listing_id in (target.listing_id, offered.listing_id):
            row = self.db.query(BarterListing).filter_by(listing_id=listing_id).one()
            self.assertEqual(row.status, "reserved")
            self.assertFalse(row.is_active)
        statuses = {
            row.request_id: row.status
            for row in self.db.query(BarterRequest).filter(
                BarterRequest.request_id.in_([
                    first["request_id"], competing["request_id"], targeting_offered["request_id"],
                ])
            ).all()
        }
        self.assertEqual(statuses[first["request_id"]], "accepted")
        self.assertEqual(statuses[competing["request_id"]], "rejected")
        self.assertEqual(statuses[targeting_offered["request_id"]], "rejected")
        self.assertEqual(self.db.query(BarterTransaction).filter_by(listing_id=target.listing_id).count(), 1)

        with self.assertRaises(NotFoundError):
            repo.create_request(
                self.db, SCHOOL_A, self.parent_d,
                {"listing_id": offered.listing_id, "request_type": "exchange", "exchange_listing_id": other_offered.listing_id},
            )

    def test_counteroffers_are_accepted_only_by_requester_with_latest_terms(self):
        listing = self._listing(1)
        request = repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150})
        with self.assertRaises(ForbiddenError):
            repo.respond_request(self.db, SCHOOL_A, self.parent_b, request["request_id"], "accept")
        repo.counter_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], {"counter_price": 175})
        # The seller cannot accept their own counteroffer before the buyer agrees.
        with self.assertRaises(ForbiddenError):
            repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")
        self.assertEqual(
            self.db.query(BarterRequest).filter_by(request_id=request["request_id"]).one().status,
            "countered",
        )
        # A countered request cannot be accepted without the revision the buyer
        # reviewed; omitting it is how a replaced counter used to slip through.
        with self.assertRaises(ConflictError):
            repo.respond_request(self.db, SCHOOL_A, self.parent_b, request["request_id"], "accept")
        accepted = repo.respond_request(
            self.db, SCHOOL_A, self.parent_b, request["request_id"],
            "accept", expected_revision=1,
        )
        self.assertEqual(accepted["status"], "accepted")
        transaction = self.db.query(BarterTransaction).filter_by(request_id=request["request_id"]).one()
        self.assertEqual(float(transaction.final_price), 175)

        self._listing(2, seller=11, seller_name="Parent B", title="Second item")
        second = repo.create_request(self.db, SCHOOL_A, self.parent_d, {"listing_id": 2, "offered_price": 120})
        second_counter = repo.counter_request(
            self.db, SCHOOL_A, self.parent_b, second["request_id"], {"counter_price": 190}
        )
        with self.assertRaises(ForbiddenError):
            repo.respond_request(self.db, SCHOOL_A, self.parent_b, second["request_id"], "accept")
        repo.respond_request(
            self.db, SCHOOL_A, self.parent_d, second["request_id"],
            "accept", expected_revision=second_counter["revision"],
        )
        second_transaction = self.db.query(BarterTransaction).filter_by(request_id=second["request_id"]).one()
        self.assertEqual(float(second_transaction.final_price), 190)

    def test_reopening_reserved_listing_cancels_deal_and_releases_both_items(self):
        target = self._listing(1, listing_type="exchange", seller=10, seller_name="Parent A", price_amount=None)
        offered = self._listing(2, listing_type="exchange", seller=11, seller_name="Parent B", price_amount=None)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": target.listing_id, "request_type": "exchange", "exchange_listing_id": offered.listing_id},
        )
        repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")
        transaction = self.db.query(BarterTransaction).filter_by(request_id=request["request_id"]).one()

        reopened = repo.set_listing_status(self.db, SCHOOL_A, self.parent_a, target.listing_id, "active")
        self.assertEqual(reopened["status"], "active")
        self.assertTrue(
            self.db.query(BarterListing).filter_by(listing_id=target.listing_id).one().is_active
        )
        self.assertEqual(
            self.db.query(BarterRequest).filter_by(request_id=request["request_id"]).one().status,
            "withdrawn",
        )
        for listing_id in (target.listing_id, offered.listing_id):
            released = self.db.query(BarterListing).filter_by(listing_id=listing_id).one()
            self.assertEqual(released.status, "active")
            self.assertTrue(released.is_active)
        self.db.refresh(transaction)
        self.assertEqual(transaction.status, "cancelled")

        # The released item can be reserved by a new deal. Parent B owns the
        # offered item and its previous request was cancelled.
        replacement = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": target.listing_id, "request_type": "exchange", "exchange_listing_id": offered.listing_id},
        )
        self.assertEqual(
            repo.respond_request(self.db, SCHOOL_A, self.parent_a, replacement["request_id"], "accept")["status"],
            "accepted",
        )

    def test_second_confirmation_sees_first_confirmation_after_refresh(self):
        self._listing(1)
        request = repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150})
        repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")
        transaction_id = self.db.query(BarterTransaction).filter_by(request_id=request["request_id"]).one().transaction_id

        # Load a stale snapshot into this session, then commit the buyer's
        # confirmation from another session before the seller confirms.
        stale = self.db.query(BarterTransaction).filter_by(transaction_id=transaction_id).one()
        self.assertIsNone(stale.buyer_confirmed_at)
        other = self.Session()
        try:
            other_transaction = other.query(BarterTransaction).filter_by(transaction_id=transaction_id).one()
            other_transaction.buyer_confirmed_at = datetime.utcnow()
            other.commit()
        finally:
            other.close()

        completed = repo.confirm_transaction(self.db, SCHOOL_A, self.parent_a, transaction_id, "seller")
        self.assertEqual(completed["status"], "completed")
        self.db.refresh(stale)
        self.assertIsNotNone(stale.seller_confirmed_at)
        self.assertIsNotNone(stale.buyer_confirmed_at)
        self.assertEqual(
            self.db.query(BarterListing).filter_by(listing_id=1).one().status,
            "completed",
        )

    def test_overlapping_inquiry_messages_are_not_lost(self):
        self._listing(1)
        inquiry = repo.create_inquiry(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "body": "Hello"})
        first = repo.reply_inquiry(self.db, SCHOOL_A, self.parent_a, inquiry["inquiry_id"], "Seller reply")
        second = repo.create_inquiry(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "body": "Buyer follow-up"})
        bodies = [message["body"] for message in second["messages"]]
        self.assertEqual(bodies, ["Hello", "Seller reply", "Buyer follow-up"])
        self.assertEqual(len(first["messages"]), 2)

    def test_message_limit_counts_thread_replies_and_new_messages(self):
        self._listing(1)
        inquiry = repo.create_inquiry(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "body": "Message 1"})
        for index in range(2, 6):
            result = repo.create_inquiry(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "body": f"Message {index}"})
            self.assertEqual(len(result["messages"]), index)
        with self.assertRaises(AppError):
            repo.create_inquiry(self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "body": "Flood"})
        with self.assertRaises(AppError):
            repo.reply_inquiry(self.db, SCHOOL_A, self.parent_b, inquiry["inquiry_id"], "Flood reply")

    def test_ambiguous_legacy_owner_does_not_route_private_inquiry(self):
        listing = self._listing(1, seller=None, seller_name="Parent A")
        self.db.add_all([
            Parent(parent_id=104, school_id=SCHOOL_A, name="Parent A", phone="904", email="dup@example.com"),
            User(
                user_id=14, school_id=SCHOOL_A, role="parent", username="parenta2",
                password_hash="x", linked_person_id=104,
            ),
        ])
        self.db.commit()
        with self.assertRaises(ConflictError):
            repo.create_request(self.db, SCHOOL_A, self.parent_b, {"listing_id": listing.listing_id, "offered_price": 100})
        with self.assertRaises(ConflictError):
            repo.create_inquiry(self.db, SCHOOL_A, self.parent_b, {"listing_id": listing.listing_id, "body": "Private"})

    def test_draft_exchange_listing_is_validated_and_title_hidden(self):
        sale_target = self._listing(1)
        exchange_target = self._listing(4, listing_type="exchange", seller=10, seller_name="Parent A", price_amount=None)
        own_draft = self._listing(2, seller=11, seller_name="Parent B", title="Secret draft", status="draft")
        other_draft = self._listing(3, seller=13, seller_name="Parent D", title="Other secret", status="draft")
        # A draft cannot be offered in a real exchange.
        with self.assertRaises(ConflictError):
            repo.create_request(
                self.db, SCHOOL_A, self.parent_b,
                {"listing_id": exchange_target.listing_id, "request_type": "exchange", "exchange_listing_id": own_draft.listing_id},
            )
        with self.assertRaises(ForbiddenError):
            repo.create_request(
                self.db, SCHOOL_A, self.parent_b,
                {"listing_id": exchange_target.listing_id, "request_type": "exchange", "exchange_listing_id": other_draft.listing_id},
            )
        # A stray id on a purchase request is dropped, never stored.
        purchase = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": sale_target.listing_id, "offered_price": 100, "exchange_listing_id": own_draft.listing_id},
        )
        self.assertIsNone(purchase["exchange_item_title"])
        self.assertIsNone(
            self.db.query(BarterRequest).filter_by(request_id=purchase["request_id"]).one().exchange_listing_id
        )

        # Even a legacy/stale row that references a draft must not leak its
        # title through request serialization.
        row = self.db.query(BarterRequest).filter_by(request_id=purchase["request_id"]).one()
        row.exchange_listing_id = own_draft.listing_id
        self.db.commit()
        shown = repo.list_requests(self.db, SCHOOL_A, self.parent_b, direction="sent")["items"][0]
        self.assertEqual(shown["item_title"], sale_target.title)
        self.assertIsNone(shown["exchange_item_title"])

    def test_legacy_seeder_payload_gets_default_condition_and_4xx_errors(self):
        payload = normalize_legacy_create_payload({
            "title": "Grade III Maths textbook",
            "price": "₹200",
            "listed_by": "Parent A",
        })
        self.assertEqual(payload["condition"], "good")
        self.assertEqual(payload["price_amount"], 200.0)
        created = repo.create_listing(self.db, SCHOOL_A, self.parent_a, payload)
        self.assertEqual(created["condition"], "good")
        self.assertEqual(created["status"], "active")
        with self.assertRaises(AppError):
            normalize_legacy_create_payload({"price": "₹200"})

    def test_upload_helper_rejects_declared_and_streamed_oversize_files(self):
        declared = FakeUpload([], size=settings.UPLOAD_MAX_BYTES + 1)
        self.assertEqual(declared_upload_size(declared), settings.UPLOAD_MAX_BYTES + 1)
        with self.assertRaises(AppError):
            asyncio.run(read_upload_limited(declared))
        self.assertEqual(declared.read_sizes, [])

        by_header = FakeUpload([], content_length=settings.UPLOAD_MAX_BYTES + 1)
        self.assertEqual(declared_upload_size(by_header), settings.UPLOAD_MAX_BYTES + 1)

        streamed = FakeUpload([b"x" * (settings.UPLOAD_MAX_BYTES + 1)])
        with self.assertRaises(AppError):
            asyncio.run(read_upload_limited(streamed))
        self.assertTrue(streamed.read_sizes)

        small = FakeUpload([b"abc", b"def"])
        self.assertEqual(asyncio.run(read_upload_limited(small)), b"abcdef")

    # ------------------------------------------------------------------
    # CodeRabbit review regressions (second round)
    # ------------------------------------------------------------------
    def test_manual_completion_of_reserved_listing_is_rejected(self):
        listing = self._listing(1, status="reserved", is_active=False)
        with self.assertRaises(ConflictError):
            repo.set_listing_status(self.db, SCHOOL_A, self.parent_a, listing.listing_id, "completed")
        self.assertEqual(
            self.db.query(BarterListing).filter_by(listing_id=listing.listing_id).one().status,
            "reserved",
        )

    def test_legacy_display_name_cannot_authorize_edits(self):
        listing = self._listing(1, seller=None, seller_name="Parent B")
        self.db.add_all([
            Parent(parent_id=105, school_id=SCHOOL_A, name="Parent B", phone="905", email="dup2@example.com"),
            User(
                user_id=15, school_id=SCHOOL_A, role="parent", username="parentb2",
                password_hash="x", linked_person_id=105,
            ),
        ])
        self.db.commit()
        namesake = CurrentUser(user_id=15, role="parent", school_id=SCHOOL_A, linked_person_id=105)
        for user in (self.parent_b, namesake):
            with self.assertRaises(ForbiddenError):
                repo.update_listing(self.db, SCHOOL_A, user, listing.listing_id, {"title": "Hijacked"})
            with self.assertRaises(ForbiddenError):
                repo.set_listing_status(self.db, SCHOOL_A, user, listing.listing_id, "withdrawn")
        self.assertEqual(repo.my_listings(self.db, SCHOOL_A, self.parent_b)["total"], 0)
        self.assertEqual(repo.summary(self.db, SCHOOL_A, self.parent_b)["my_active_listings"], 0)

    def test_price_sorts_have_a_stable_tie_breaker(self):
        self._listing(3, title="Third", price_amount=500, created_at=NOW)
        self._listing(1, title="First", price_amount=500, created_at=NOW)
        self._listing(2, title="Second", price_amount=500, created_at=NOW)
        for sort in ("price_asc", "price_desc"):
            items = repo.list_listings(
                self.db, SCHOOL_A, self.parent_a, sort=sort, page_size=100
            )["items"]
            self.assertEqual([item["listing_id"] for item in items], [3, 2, 1])

    def test_update_locks_new_images_in_sorted_order(self):
        self._listing(1)
        locked = []

        def fake_attachment(db, school_id, user_id, listing_id, image_id):
            locked.append(image_id)
            return MagicMock(listing_id=None)

        with patch.object(repo, "_image_for_attachment", side_effect=fake_attachment), \
                patch.object(repo, "_attach_images"):
            repo.update_listing(
                self.db, SCHOOL_A, self.parent_a, 1, {"image_ids": [3, 1, 2]}
            )
        self.assertEqual(locked, [1, 2, 3])

    def test_update_keeps_retained_images_and_removes_only_dropped(self):
        listing = self._listing(1)
        images = [
            BarterImage(
                school_id=SCHOOL_A, uploader_user_id=10, listing_id=listing.listing_id,
                file_name=f"image_{index}.png", file_url=f"/api/v1/barter/images/{index}",
                is_active=True,
            )
            for index in (1, 2)
        ]
        self.db.add_all(images)
        self.db.commit()
        first_id, second_id = images[0].image_id, images[1].image_id

        with self.assertRaises(ForbiddenError):
            repo.update_listing(
                self.db, SCHOOL_A, self.parent_a, listing.listing_id,
                {"image_ids": [first_id, 999999]},
            )
        self.assertEqual(
            [image["image_id"] for image in repo.get_listing(
                self.db, SCHOOL_A, self.parent_a, listing.listing_id
            )["images"]],
            [first_id, second_id],
        )

        kept = repo.update_listing(
            self.db, SCHOOL_A, self.parent_a, listing.listing_id, {"image_ids": [first_id]}
        )
        self.assertEqual([image["image_id"] for image in kept["images"]], [first_id])
        self.assertTrue(self.db.query(BarterImage).filter_by(image_id=first_id).one().is_active)
        self.assertFalse(self.db.query(BarterImage).filter_by(image_id=second_id).one().is_active)

        with patch.object(repo, "save_media", return_value="third.png"):
            added = repo.save_images(
                self.db, SCHOOL_A, self.parent_a,
                [{"data": PNG_BYTES, "content_type": "image/png"}],
            )
        combined = repo.update_listing(
            self.db, SCHOOL_A, self.parent_a, listing.listing_id,
            {"image_ids": [first_id, added[0]["image_id"]]},
        )
        self.assertEqual(
            {image["image_id"] for image in combined["images"]},
            {first_id, added[0]["image_id"]},
        )

    def test_one_active_request_per_buyer_and_listing(self):
        self._listing(1)
        payload = {"listing_id": 1, "offered_price": 100}
        first = repo.create_request(self.db, SCHOOL_A, self.parent_b, payload)
        with self.assertRaises(ConflictError):
            repo.create_request(self.db, SCHOOL_A, self.parent_b, payload)
        repo.counter_request(
            self.db, SCHOOL_A, self.parent_a, first["request_id"], {"counter_price": 125}
        )
        with self.assertRaises(ConflictError):
            repo.create_request(self.db, SCHOOL_A, self.parent_b, payload)
        repo.respond_request(self.db, SCHOOL_A, self.parent_b, first["request_id"], "withdraw")
        retry = repo.create_request(self.db, SCHOOL_A, self.parent_b, payload)
        self.assertEqual(retry["listing_id"], 1)

    def test_unique_index_conflict_maps_to_409(self):
        self._listing(1)
        racer = self.Session()
        try:
            with patch.object(
                racer, "commit", side_effect=IntegrityError("duplicate key", None, Exception())
            ):
                with self.assertRaises(ConflictError):
                    repo.create_request(
                        racer, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 100}
                    )
        finally:
            racer.close()

    def test_accept_revalidates_request_type_against_current_listing(self):
        listing = self._listing(1, listing_type="sale", price_amount=200)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": listing.listing_id, "request_type": "purchase", "offered_price": 150},
        )
        listing.listing_type = "free"
        listing.price = "Free"
        listing.price_amount = None
        self.db.commit()
        with self.assertRaises(ConflictError):
            repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")

    def test_favourite_conflict_returns_the_existing_row(self):
        self._listing(1)
        first = repo.add_favourite(self.db, SCHOOL_A, self.parent_b, 1)
        racer = self.Session()
        real_query = racer.query
        favourite_lookups = 0

        class EmptyQuery:
            def filter(self, *args, **kwargs):
                return self

            @staticmethod
            def first():
                return None

        def query(*args, **kwargs):
            nonlocal favourite_lookups
            result = real_query(*args, **kwargs)
            if "barter_favourites" in str(result).lower():
                favourite_lookups += 1
                if favourite_lookups == 1:
                    # Simulate the losing racer missing the row that the
                    # winning request committed just before our insert.
                    return EmptyQuery()
            return result

        try:
            with patch.object(racer, "query", side_effect=query), patch.object(
                racer, "commit", side_effect=IntegrityError("duplicate key", None, Exception())
            ) as commit:
                second = repo.add_favourite(racer, SCHOOL_A, self.parent_b, 1)
            commit.assert_called_once()
        finally:
            racer.close()
        self.assertEqual(favourite_lookups, 2)
        self.assertEqual(second, {
            "favourite_id": first["favourite_id"], "listing_id": 1, "added": False,
        })

    def test_failed_upload_batch_cleans_up_written_files(self):
        with patch.object(
            repo, "save_media", side_effect=["first.png", ValueError("bad image")]
        ), patch.object(repo, "_remove_written_file") as cleanup:
            with self.assertRaises(AppError):
                repo.save_images(self.db, SCHOOL_A, self.parent_a, [
                    {"data": PNG_BYTES, "content_type": "image/png"},
                    {"data": PNG_BYTES + b"second", "content_type": "image/png"},
                ])
        cleanup.assert_called_once_with("first.png", SCHOOL_A, "School A")
        self.assertEqual(self.db.query(BarterImage).count(), 0)

        with patch.object(repo, "save_media") as save_media:
            with self.assertRaises(AppError):
                repo.save_images(self.db, SCHOOL_A, self.parent_a, [
                    {"data": PNG_BYTES, "content_type": "image/png"},
                    {"data": b"bad", "content_type": "text/html"},
                ])
            save_media.assert_not_called()

    def test_oversized_second_file_leaves_no_partial_batch(self):
        # A valid first file followed by an oversized second file must not
        # write either file or commit either database row.
        with patch.object(repo, "save_media") as save_media:
            with self.assertRaises(AppError):
                repo.save_images(self.db, SCHOOL_A, self.parent_a, [
                    {"data": PNG_BYTES, "content_type": "image/png"},
                    {
                        "data": b"x" * (settings.UPLOAD_MAX_BYTES + 1),
                        "content_type": "image/png",
                    },
                ])
            save_media.assert_not_called()
        self.assertEqual(self.db.query(BarterImage).count(), 0)

    def test_negative_sale_price_is_rejected_everywhere(self):
        with self.assertRaises(ValidationError):
            BarterCreate(
                title="Bad draft", listing_type="sale", status="draft",
                condition="good", price_amount=-5,
            )
        with self.assertRaises(AppError):
            repo.create_listing(
                self.db, SCHOOL_A, self.parent_a, self._payload(status="draft", price_amount=-1)
            )
        draft = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a, self._payload(status="draft")
        )
        with self.assertRaises(AppError):
            repo.update_listing(
                self.db, SCHOOL_A, self.parent_a, draft["listing_id"], {"price_amount": -1}
            )
        row = self.db.query(BarterListing).filter_by(listing_id=draft["listing_id"]).one()
        row.price_amount = -1
        self.db.commit()
        with self.assertRaises(AppError):
            repo.set_listing_status(self.db, SCHOOL_A, self.parent_a, draft["listing_id"], "active")

    def test_legacy_price_parser_validates_before_casting(self):
        self.assertEqual(_parse_price_amount("Rs. 1,200.00"), 1200.0)
        self.assertEqual(_parse_price_amount("₹200"), 200.0)
        self.assertEqual(_parse_price_amount("INR 45.50"), 45.5)
        self.assertIsNone(_parse_price_amount(".1200.00"))
        self.assertIsNone(_parse_price_amount("Rs. 200.123"))
        self.assertIsNone(_parse_price_amount("Free"))
        payload = normalize_legacy_create_payload({
            "title": "Grade III Maths textbook",
            "price": "Rs. 1,200.00",
            "listed_by": "Parent A",
        })
        self.assertEqual(payload["price_amount"], 1200.0)

    def test_update_rejects_explicit_nulls_for_required_fields(self):
        for field in ("title", "listing_type", "negotiable"):
            with self.assertRaises(ValidationError):
                BarterUpdate.model_validate({field: None})
            with self.assertRaises(AppError):
                normalize_legacy_update_payload({field: None})
        self.assertNotIn("title", normalize_legacy_update_payload({"description": "New"}))

    def test_repeat_confirmation_keeps_original_timestamps(self):
        self._listing(1)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150}
        )
        repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")
        transaction_id = (
            self.db.query(BarterTransaction).filter_by(request_id=request["request_id"]).one().transaction_id
        )
        buyer = repo.confirm_transaction(self.db, SCHOOL_A, self.parent_b, transaction_id, "buyer")
        buyer_at = buyer["buyer_confirmed_at"]
        self.assertIsNotNone(buyer_at)
        buyer_retry = repo.confirm_transaction(self.db, SCHOOL_A, self.parent_b, transaction_id, "buyer")
        self.assertEqual(buyer_retry["buyer_confirmed_at"], buyer_at)

        done = repo.confirm_transaction(self.db, SCHOOL_A, self.parent_a, transaction_id, "seller")
        completed_at = done["completed_at"]
        self.assertIsNotNone(completed_at)
        retry = repo.confirm_transaction(self.db, SCHOOL_A, self.parent_a, transaction_id, "seller")
        self.assertEqual(retry["completed_at"], completed_at)
        self.assertEqual(retry["buyer_confirmed_at"], buyer_at)

    # ------------------------------------------------------------------
    # CodeRabbit review regressions (third round)
    # ------------------------------------------------------------------
    def test_single_unrelated_namesake_cannot_claim_legacy_listing(self):
        # Only one Parent A account exists (user 10 from setUp). The removed
        # display-name fallback would route parent B's request and private
        # inquiry to that account, so this test must use a different sender.
        listing = self._listing(1, seller=None, seller_name="Parent A")
        senders = self.db.query(User).filter(User.user_id == 10).all()
        self.assertEqual(len(senders), 1)
        with self.assertRaises(ConflictError):
            repo.create_request(
                self.db, SCHOOL_A, self.parent_b,
                {"listing_id": listing.listing_id, "offered_price": 100},
            )
        with self.assertRaises(ConflictError):
            repo.create_inquiry(
                self.db, SCHOOL_A, self.parent_b,
                {"listing_id": listing.listing_id, "body": "Private"},
            )
        self.assertEqual(self.db.query(BarterRequest).count(), 0)
        self.assertEqual(self.db.query(BarterInquiry).count(), 0)

    def test_numeric_12_2_price_range_is_enforced_everywhere(self):
        huge = "10000000000"
        self.assertIsNone(_parse_price_amount(huge))
        self.assertIsNone(_parse_price_amount(10000000000))
        self.assertEqual(_parse_price_amount("9999999999.99"), 9999999999.99)
        with self.assertRaises(ValidationError):
            BarterCreate(
                title="Huge", listing_type="sale", status="draft",
                condition="good", price_amount=10000000000,
            )
        with self.assertRaises(ValidationError):
            BarterUpdate.model_validate({"price_amount": 10000000000})
        self.assertIsNone(normalize_legacy_create_payload({
            "title": "Huge legacy", "price": huge, "listed_by": "Parent A",
            "status": "draft",
        })["price_amount"])
        with self.assertRaises(AppError):
            repo.create_listing(
                self.db, SCHOOL_A, self.parent_a,
                self._payload(status="draft", price_amount=10000000000),
            )

        draft = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a, self._payload(status="draft")
        )
        with self.assertRaises(AppError):
            repo.update_listing(
                self.db, SCHOOL_A, self.parent_a, draft["listing_id"],
                {"price_amount": 10000000000},
            )
        row = self.db.query(BarterListing).filter_by(listing_id=draft["listing_id"]).one()
        row.price_amount = 10000000000
        self.db.commit()
        with self.assertRaises(AppError):
            repo.set_listing_status(
                self.db, SCHOOL_A, self.parent_a, draft["listing_id"], "active"
            )

    # ------------------------------------------------------------------
    # CodeRabbit review regressions (sixth round)
    # ------------------------------------------------------------------
    def test_requests_scope_never_exposes_draft_edits(self):
        draft = self._listing(4, title="Private draft", status="draft", is_active=True)
        visible = self._listing(5, title="Reserved item", status="reserved", is_active=False)
        self.db.add_all([
            BarterRequest(
                school_id=SCHOOL_A, listing_id=draft.listing_id,
                requester_user_id=11, owner_user_id=10, request_type="purchase",
                offered_price=100, status="withdrawn",
            ),
            BarterRequest(
                school_id=SCHOOL_A, listing_id=visible.listing_id,
                requester_user_id=11, owner_user_id=10, request_type="purchase",
                offered_price=100, status="pending",
            ),
        ])
        self.db.commit()
        items = repo.list_listings(
            self.db, SCHOOL_A, self.parent_b, scope="requests"
        )["items"]
        ids = {item["listing_id"] for item in items}
        self.assertIn(visible.listing_id, ids)
        self.assertNotIn(draft.listing_id, ids)

    def test_sale_listings_cannot_be_public_without_a_price(self):
        draft = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a,
            self._payload(status="draft", price_amount=None),
        )
        with self.assertRaises(AppError):
            repo.set_listing_status(
                self.db, SCHOOL_A, self.parent_a, draft["listing_id"], "active"
            )

        active = self._listing(2, price_amount=200)
        row = self.db.query(BarterListing).filter_by(listing_id=active.listing_id).one()
        row.price_amount = None
        self.db.commit()
        with self.assertRaises(AppError):
            repo.update_listing(
                self.db, SCHOOL_A, self.parent_a, active.listing_id, {"title": "Still mine"}
            )

        free = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a,
            self._payload(status="draft", listing_type="sale", price_amount=0),
        )
        self.assertEqual(
            repo.set_listing_status(
                self.db, SCHOOL_A, self.parent_a, free["listing_id"], "active"
            )["status"],
            "active",
        )

    def test_image_replacements_lock_the_listing_before_reading_attachments(self):
        listing = self._listing(1)
        events = []
        real_lock = repo._lock
        real_images = repo._images_for

        def tracking_lock(query, db):
            entity = query.column_descriptions[0]["entity"]
            events.append(("lock", getattr(entity, "__name__", str(entity))))
            return real_lock(query, db)

        def tracking_images(db, school_id, listing_id):
            events.append(("images", listing_id))
            return real_images(db, school_id, listing_id)

        with patch.object(repo, "_lock", side_effect=tracking_lock), patch.object(
            repo, "_images_for", side_effect=tracking_images
        ):
            repo.update_listing(
                self.db, SCHOOL_A, self.parent_a, listing.listing_id, {"image_ids": []}
            )
        listing_locks = [index for index, event in enumerate(events)
                         if event == ("lock", "BarterListing")]
        attachment_reads = [index for index, event in enumerate(events)
                            if event[0] == "images"]
        self.assertTrue(listing_locks)
        self.assertTrue(attachment_reads)
        self.assertLess(listing_locks[0], attachment_reads[0])

    def test_confirmation_locks_request_before_transaction_and_listing(self):
        self._listing(1)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150}
        )
        repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")
        transaction_id = (
            self.db.query(BarterTransaction)
            .filter_by(request_id=request["request_id"])
            .one()
            .transaction_id
        )
        repo.confirm_transaction(self.db, SCHOOL_A, self.parent_b, transaction_id, "buyer")

        events = []
        real_lock = repo._lock

        def tracking_lock(query, db):
            entity = query.column_descriptions[0]["entity"]
            events.append(getattr(entity, "__name__", str(entity)))
            return real_lock(query, db)

        with patch.object(repo, "_lock", side_effect=tracking_lock):
            repo.confirm_transaction(self.db, SCHOOL_A, self.parent_a, transaction_id, "seller")
        self.assertEqual(
            events[:3],
            ["BarterListing", "BarterRequest", "BarterTransaction"],
        )

    def test_non_participant_gets_not_found_for_any_transaction_status(self):
        ids = []
        request_ids = []
        for index in range(1, 4):
            self._listing(index)
            request = repo.create_request(
                self.db, SCHOOL_A, self.parent_b,
                {"listing_id": index, "offered_price": 150},
            )
            repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")
            transaction_id = (
                self.db.query(BarterTransaction)
                .filter_by(request_id=request["request_id"])
                .one()
                .transaction_id
            )
            ids.append(transaction_id)
            request_ids.append(request["request_id"])

        repo.respond_request(self.db, SCHOOL_A, self.parent_b, request_ids[1], "withdraw")
        repo.confirm_transaction(self.db, SCHOOL_A, self.parent_b, ids[2], "buyer")
        repo.confirm_transaction(self.db, SCHOOL_A, self.parent_a, ids[2], "seller")
        self.assertEqual(
            [
                self.db.query(BarterTransaction)
                .filter_by(transaction_id=transaction_id)
                .one()
                .status
                for transaction_id in ids
            ],
            ["pending", "cancelled", "completed"],
        )

        for transaction_id in ids:
            with self.subTest(transaction_id=transaction_id):
                with self.assertRaises(NotFoundError):
                    repo.confirm_transaction(
                        self.db, SCHOOL_A, self.parent_d, transaction_id, "buyer"
                    )

    def test_withdrawing_a_reserved_listing_cancels_the_deal(self):
        target = self._listing(1, listing_type="exchange", seller=10, seller_name="Parent A", price_amount=None)
        offered = self._listing(2, listing_type="exchange", seller=11, seller_name="Parent B", price_amount=None)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": target.listing_id, "request_type": "exchange", "exchange_listing_id": offered.listing_id},
        )
        repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")
        transaction = self.db.query(BarterTransaction).filter_by(request_id=request["request_id"]).one()

        result = repo.set_listing_status(
            self.db, SCHOOL_A, self.parent_a, target.listing_id, "withdrawn"
        )
        self.assertEqual(result["status"], "withdrawn")
        self.assertFalse(
            self.db.query(BarterListing)
            .filter_by(listing_id=target.listing_id)
            .one()
            .is_active
        )
        self.assertEqual(
            self.db.query(BarterRequest).filter_by(request_id=request["request_id"]).one().status,
            "withdrawn",
        )
        self.db.refresh(transaction)
        self.assertEqual(transaction.status, "cancelled")
        self.assertEqual(
            self.db.query(BarterListing).filter_by(listing_id=offered.listing_id).one().status,
            "active",
        )

    def test_acceptance_rejects_exchanges_offering_the_accepted_target(self):
        target = self._listing(1, listing_type="exchange", seller=10, seller_name="Parent A", price_amount=None)
        offered = self._listing(2, listing_type="exchange", seller=11, seller_name="Parent B", price_amount=None)
        third = self._listing(3, listing_type="exchange", seller=13, seller_name="Parent D", price_amount=None)
        accepted_request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": target.listing_id, "request_type": "exchange", "exchange_listing_id": offered.listing_id},
        )
        competing_request = repo.create_request(
            self.db, SCHOOL_A, self.parent_a,
            {"listing_id": third.listing_id, "request_type": "exchange", "exchange_listing_id": target.listing_id},
        )
        repo.respond_request(
            self.db, SCHOOL_A, self.parent_a, accepted_request["request_id"], "accept"
        )
        self.assertEqual(
            self.db.query(BarterRequest)
            .filter_by(request_id=competing_request["request_id"])
            .one()
            .status,
            "rejected",
        )

    def test_acceptance_is_bound_to_the_counteroffer_revision(self):
        self._listing(1)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150}
        )
        first = repo.counter_request(
            self.db, SCHOOL_A, self.parent_a, request["request_id"], {"counter_price": 175}
        )
        self.assertEqual(first["revision"], 1)
        with self.assertRaises(ConflictError):
            repo.respond_request(
                self.db, SCHOOL_A, self.parent_b, request["request_id"],
                "accept", expected_revision=0,
            )
        second = repo.counter_request(
            self.db, SCHOOL_A, self.parent_a, request["request_id"], {"counter_price": 190}
        )
        self.assertEqual(second["revision"], 2)
        with self.assertRaises(ConflictError):
            repo.respond_request(
                self.db, SCHOOL_A, self.parent_b, request["request_id"],
                "accept", expected_revision=1,
            )
        accepted = repo.respond_request(
            self.db, SCHOOL_A, self.parent_b, request["request_id"],
            "accept", expected_revision=2,
        )
        self.assertEqual(accepted["status"], "accepted")
        transaction = (
            self.db.query(BarterTransaction)
            .filter_by(request_id=request["request_id"])
            .one()
        )
        self.assertEqual(float(transaction.final_price), 190)

    def test_acceptance_rejects_a_missing_deal_participant(self):
        listing = self._listing(1)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150}
        )
        row = self.db.query(BarterRequest).filter_by(request_id=request["request_id"]).one()
        row.requester_user_id = None
        self.db.commit()
        with self.assertRaisesRegex(ConflictError, "participants"):
            repo.respond_request(
                self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept"
            )
        self.assertEqual(
            self.db.query(BarterListing).filter_by(listing_id=listing.listing_id).one().status,
            "active",
        )
        self.assertEqual(
            self.db.query(BarterTransaction)
            .filter_by(request_id=request["request_id"])
            .count(),
            0,
        )

    def test_non_sale_request_cannot_carry_a_monetary_counter(self):
        listing = self._listing(1, listing_type="free", price_amount=None)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": listing.listing_id, "request_type": "request"},
        )
        with self.assertRaisesRegex(AppError, "counter price"):
            repo.counter_request(
                self.db, SCHOOL_A, self.parent_a, request["request_id"],
                {"counter_price": 50},
            )
        row = self.db.query(BarterRequest).filter_by(request_id=request["request_id"]).one()
        self.assertIsNone(row.counter_price)
        self.assertEqual(row.status, "pending")

    def test_acceptance_rechecks_expiry_after_deal_locks(self):
        listing = self._listing(1)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150}
        )
        # First call passes the initial eligibility check; the second observes
        # the clock advancing while the shared deal rows were being locked.
        with patch.object(repo, "_listing_has_expired", side_effect=[False, True]):
            with self.assertRaisesRegex(ConflictError, "no longer available"):
                repo.respond_request(
                    self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept"
                )
        self.assertEqual(
            self.db.query(BarterListing).filter_by(listing_id=1).one().status,
            "active",
        )
        self.assertEqual(
            self.db.query(BarterTransaction)
            .filter_by(request_id=request["request_id"])
            .count(),
            0,
        )

    def test_accept_route_declares_and_forwards_the_expected_revision(self):
        # Importing the service router by its bare module name collides with
        # other services during full discovery, so inspect the registered
        # handler's AST; repository tests cover the enforcement itself.
        source = (Path(__file__).resolve().parents[1] / "services" / "barter_service" / "router.py").read_text(encoding="utf-8")
        tree = ast.parse(source)

        def is_accept_handler(node):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return False
            return any(
                isinstance(decorator, ast.Call)
                and any(
                    isinstance(arg, ast.Constant)
                    and arg.value == "/requests/{request_id}/accept"
                    for arg in decorator.args
                )
                for decorator in node.decorator_list
            )

        handlers = [node for node in tree.body if is_accept_handler(node)]
        self.assertEqual(len(handlers), 1)
        handler = handlers[0]
        self.assertIn(
            "expected_revision",
            {arg.arg for arg in handler.args.args},
        )
        forwarded = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "respond_request"
            and any(
                keyword.arg == "expected_revision"
                and isinstance(keyword.value, ast.Name)
                and keyword.value.id == "expected_revision"
                for keyword in node.keywords
            )
            for node in ast.walk(handler)
        )
        self.assertTrue(forwarded)

    def test_exchange_completion_marks_both_listings_complete(self):
        target = self._listing(1, listing_type="exchange", seller=10, seller_name="Parent A", price_amount=None)
        offered = self._listing(2, listing_type="exchange", seller=11, seller_name="Parent B", price_amount=None)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": target.listing_id, "request_type": "exchange", "exchange_listing_id": offered.listing_id},
        )
        repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")
        transaction_id = (
            self.db.query(BarterTransaction)
            .filter_by(request_id=request["request_id"])
            .one()
            .transaction_id
        )
        repo.confirm_transaction(self.db, SCHOOL_A, self.parent_b, transaction_id, "buyer")
        repo.confirm_transaction(self.db, SCHOOL_A, self.parent_a, transaction_id, "seller")
        for listing_id in (target.listing_id, offered.listing_id):
            row = self.db.query(BarterListing).filter_by(listing_id=listing_id).one()
            self.assertEqual(row.status, "completed")
            self.assertFalse(row.is_active)
        self.assertEqual(
            self.db.query(BarterRequest).filter_by(request_id=request["request_id"]).one().status,
            "completed",
        )

    def test_new_inquiry_thread_uses_application_clock_for_updated_at(self):
        self._listing(1)
        with patch.object(repo, "_now", return_value=NOW):
            repo.create_inquiry(
                self.db, SCHOOL_A, self.parent_b,
                {"listing_id": 1, "body": "Is this available?"},
            )
        row = self.db.query(BarterInquiry).one()
        self.assertEqual(row.updated_at, NOW)
        self.assertEqual(row.messages[0]["created_at"], "2026-11-27T10:00:00")

    def test_upload_bytes_are_validated_before_any_file_is_written(self):
        with patch.object(repo, "save_media") as save_media:
            with self.assertRaises(AppError):
                repo.save_images(self.db, SCHOOL_A, self.parent_a, [
                    {"data": b"plain text", "content_type": "image/png"},
                ])
            save_media.assert_not_called()
        self.assertEqual(self.db.query(BarterImage).count(), 0)

        svg = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
        with patch.object(repo, "save_media", return_value="valid.svg"):
            created = repo.save_images(self.db, SCHOOL_A, self.parent_a, [
                {"data": svg, "content_type": "image/svg+xml"},
            ])
        self.assertEqual(len(created), 1)
        self.assertEqual(self.db.query(BarterImage).count(), 1)

    def test_truncated_raster_image_is_rejected_before_writing(self):
        # A valid signature alone must not produce a successful upload for a
        # file the browser cannot render.
        with patch.object(repo, "save_media") as save_media:
            with self.assertRaises(AppError):
                repo.save_images(self.db, SCHOOL_A, self.parent_a, [
                    {"data": TRUNCATED_PNG_BYTES, "content_type": "image/png"},
                ])
            save_media.assert_not_called()
        self.assertEqual(self.db.query(BarterImage).count(), 0)

    def test_valid_then_invalid_batch_leaves_no_partial_commit(self):
        with patch.object(repo, "save_media") as save_media:
            with self.assertRaises(AppError):
                repo.save_images(self.db, SCHOOL_A, self.parent_a, [
                    {"data": PNG_BYTES, "content_type": "image/png"},
                    {"data": TRUNCATED_PNG_BYTES, "content_type": "image/png"},
                ])
            save_media.assert_not_called()
        self.assertEqual(self.db.query(BarterImage).count(), 0)

    # ------------------------------------------------------------------
    # PR #99 follow-up review regressions
    # ------------------------------------------------------------------
    def test_create_trims_bounded_text_before_storing(self):
        created = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a,
            self._payload(
                title="  School blazer  ",
                icon="  📚  ",
                exchange_item="  Expected book  ",
                pickup_location="  School gate  ",
            ),
        )
        self.assertEqual(created["title"], "School blazer")
        self.assertEqual(created["icon"], "📚")
        self.assertEqual(created["pickup_location"], "School gate")

        padded = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a, self._payload(icon="ABCDEFGHIJ  ")
        )
        self.assertEqual(padded["icon"], "ABCDEFGHIJ")
        with self.assertRaisesRegex(AppError, "icon"):
            repo.create_listing(
                self.db, SCHOOL_A, self.parent_a, self._payload(icon="ABCDEFGHIJK  ")
            )

    def test_legacy_catalogue_fetches_all_images_in_one_query(self):
        for listing_id in range(1, 4):
            self._listing(listing_id)
        self.db.add_all([
            BarterImage(
                school_id=SCHOOL_A, uploader_user_id=10, file_name=f"image_{i}.png",
                file_url=f"/images/{i}", listing_id=1, is_active=True,
            )
            for i in (1, 2)
        ])
        self.db.add(BarterImage(
            school_id=SCHOOL_A, uploader_user_id=10, file_name="image_3.png",
            file_url="/images/3", listing_id=3, is_active=True,
        ))
        self.db.commit()

        with patch.object(
            repo, "_images_for", side_effect=AssertionError("per-listing image query")
        ):
            items = repo.legacy_active_listings(self.db, SCHOOL_A, self.parent_a)
        self.assertEqual([item["listing_id"] for item in items], [1, 2, 3])
        self.assertEqual(
            [image["image_id"] for image in items[0]["images"]],
            sorted(image["image_id"] for image in items[0]["images"]),
        )
        self.assertEqual(len(items[0]["images"]), 2)
        self.assertEqual(items[1]["images"], [])
        self.assertEqual(len(items[2]["images"]), 1)

    def test_invalid_legacy_price_does_not_clear_a_sale_draft_price(self):
        draft = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a,
            self._payload(status="draft", price_amount=25),
        )
        listing_id = draft["listing_id"]
        with self.assertRaisesRegex(AppError, "Asking price"):
            repo.update_listing(
                self.db, SCHOOL_A, self.parent_a, listing_id, {"price": "invalid"}
            )
        self.assertEqual(
            float(self.db.query(BarterListing).filter_by(listing_id=listing_id).one().price_amount),
            25,
        )
        zero = repo.update_listing(
            self.db, SCHOOL_A, self.parent_a, listing_id, {"price": "₹0"}
        )
        self.assertEqual(zero["price_amount"], 0)
        unchanged = repo.update_listing(
            self.db, SCHOOL_A, self.parent_a, listing_id, {"description": "Notes only"}
        )
        self.assertEqual(unchanged["price_amount"], 0)

    def test_withdrawing_offered_listing_releases_the_target(self):
        target = self._listing(
            1, listing_type="exchange", seller=10, seller_name="Parent A", price_amount=None
        )
        offered = self._listing(
            2, listing_type="exchange", seller=11, seller_name="Parent B", price_amount=None
        )
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {
                "listing_id": target.listing_id,
                "request_type": "exchange",
                "exchange_listing_id": offered.listing_id,
            },
        )
        repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")
        result = repo.set_listing_status(
            self.db, SCHOOL_A, self.parent_b, offered.listing_id, "withdrawn"
        )
        self.assertEqual(result["status"], "withdrawn")
        rows = {
            row.listing_id: row
            for row in self.db.query(BarterListing).all()
        }
        self.assertEqual(rows[target.listing_id].status, "active")
        self.assertTrue(rows[target.listing_id].is_active)
        self.assertEqual(rows[offered.listing_id].status, "withdrawn")
        self.assertEqual(
            self.db.query(BarterRequest).filter_by(request_id=request["request_id"]).one().status,
            "withdrawn",
        )
        self.assertEqual(self.db.query(BarterTransaction).one().status, "cancelled")

    def test_withdrawal_looks_up_its_transaction_after_locking_the_request(self):
        self._listing(1)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b, {"listing_id": 1, "offered_price": 150}
        )
        repo.respond_request(self.db, SCHOOL_A, self.parent_a, request["request_id"], "accept")

        events = []
        lock_request = repo._locked_request_row
        transaction_ids = repo._transaction_ids_for_requests

        def record_request_lock(*args, **kwargs):
            events.append("request")
            return lock_request(*args, **kwargs)

        def record_transaction_lookup(*args, **kwargs):
            events.append("transaction")
            return transaction_ids(*args, **kwargs)

        with patch.object(repo, "_locked_request_row", side_effect=record_request_lock):
            with patch.object(repo, "_transaction_ids_for_requests", side_effect=record_transaction_lookup):
                repo.respond_request(
                    self.db, SCHOOL_A, self.parent_b, request["request_id"], "withdraw"
                )
        self.assertEqual(events, ["request", "transaction"])
        self.assertEqual(self.db.query(BarterTransaction).one().status, "cancelled")

    def test_monetary_counter_requires_purchase_or_offer_request(self):
        listing = self._listing(1, listing_type="free", price_amount=None)
        request = repo.create_request(
            self.db, SCHOOL_A, self.parent_b,
            {"listing_id": listing.listing_id, "request_type": "request"},
        )
        # The seller retypes an old free request's item as a sale.
        listing.listing_type = "sale"
        listing.price = "₹50"
        listing.price_amount = 50
        self.db.commit()
        with self.assertRaisesRegex(AppError, "counter price"):
            repo.counter_request(
                self.db, SCHOOL_A, self.parent_a, request["request_id"],
                {"counter_price": 50},
            )
        row = self.db.query(BarterRequest).filter_by(request_id=request["request_id"]).one()
        self.assertIsNone(row.counter_price)
        self.assertEqual(row.status, "pending")

    # ------------------------------------------------------------------
    # CodeRabbit review regressions (seventh round)
    # ------------------------------------------------------------------
    def test_create_rejects_blank_normalized_exchange_terms(self):
        active = dict(listing_type="exchange", price_amount=None)
        for terms in (
            {"exchange_item": "   "},
            {"exchange_preferences": "   "},
            {"exchange_item": "  ", "exchange_preferences": "  "},
        ):
            with self.assertRaisesRegex(AppError, "exchange listing needs"):
                repo.create_listing(
                    self.db, SCHOOL_A, self.parent_a, self._payload(**active, **terms)
                )
        published = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a,
            self._payload(**active, exchange_preferences="  Any book  "),
        )
        self.assertEqual(published["exchange_preferences"], "Any book")
        draft = repo.create_listing(
            self.db, SCHOOL_A, self.parent_a, self._payload(**active, status="draft")
        )
        self.assertEqual(draft["status"], "draft")
        self.assertIsNone(draft["exchange_item"])

    def test_exchange_create_locks_both_listings_in_id_order(self):
        self._listing(1, listing_type="exchange", seller=11, seller_name="Parent B", price_amount=None)
        target = self._listing(2, listing_type="exchange", seller=10, seller_name="Parent A", price_amount=None)
        locked = []
        original = repo._locked_listing_row

        def record_lock(db, school_id, listing_id, **kwargs):
            locked.append(listing_id)
            return original(db, school_id, listing_id, **kwargs)

        with patch.object(repo, "_locked_listing_row", side_effect=record_lock):
            repo.create_request(
                self.db, SCHOOL_A, self.parent_b,
                {"listing_id": target.listing_id, "request_type": "exchange", "exchange_listing_id": 1},
            )
        self.assertEqual(locked, [1, 2])

    def test_exchange_create_rechecks_offered_listing_under_lock(self):
        self._listing(1, listing_type="exchange", seller=11, seller_name="Parent B", price_amount=None)
        target = self._listing(2, listing_type="exchange", seller=10, seller_name="Parent A", price_amount=None)
        original = repo._locked_listing_row

        def reserve_during_lock(db, school_id, listing_id, **kwargs):
            row = original(db, school_id, listing_id, **kwargs)
            if listing_id == 1:
                row.status = "reserved"
                row.is_active = False
            return row

        with patch.object(repo, "_locked_listing_row", side_effect=reserve_during_lock):
            with self.assertRaisesRegex(ConflictError, "offered listing"):
                repo.create_request(
                    self.db, SCHOOL_A, self.parent_b,
                    {"listing_id": target.listing_id, "request_type": "exchange", "exchange_listing_id": 1},
                )

    def test_request_prices_reject_booleans_and_lossy_decimals(self):
        with self.assertRaises(ValidationError):
            RequestCreate(listing_id=1, offered_price=True)
        with self.assertRaises(ValidationError):
            RequestCreate(listing_id=1, offered_price="1.00000000000000001")
        self.assertEqual(RequestCreate(listing_id=1, offered_price=0).offered_price, 0.0)
        with self.assertRaises(ValidationError):
            CounterUpdate(counter_price=True)
        with self.assertRaises(ValidationError):
            CounterUpdate(counter_price="1.00000000000000001")
        self.assertEqual(CounterUpdate(counter_price=0.01).counter_price, 0.01)


if __name__ == "__main__":
    unittest.main()
