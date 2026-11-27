"""
Parent Portal Barter backend tests.

Runs against in-memory SQLite with the barter tables only, so it needs no live
Postgres. Covers marketplace retrieval and filters, ownership, request state
machine, transactions, favourites, images, inquiries and cross-school isolation
(the marketplace's most important rule).
"""
import unittest
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from common.dependencies import CurrentUser
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError
from common.models import (
    Base, BarterFavourite, BarterImage, BarterInquiry, BarterListing,
    BarterReport, BarterRequest, BarterTransaction, Parent, School, User,
)
import services.barter_service.repository as repo

TABLES = [
    "schools", "users", "parents", "barter_listings", "barter_requests",
    "barter_transactions", "barter_favourites", "barter_images",
    "barter_inquiries", "barter_reports",
]

SCHOOL_A = 1
SCHOOL_B = 2
NOW = datetime(2026, 11, 27, 10, 0, 0)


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

        result = repo.list_listings(self.db, SCHOOL_A, self.parent_a)
        titles = {item["title"] for item in result["items"]}
        self.assertEqual(titles, {"School A book"})
        self.assertEqual(result["total"], 1)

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
            school_id=SCHOOL_A, listing_id=1, requester_user_id=11, owner_user_id=10,
            request_type="purchase", offered_price=150, status="pending",
        ))
        self.db.add(BarterRequest(
            school_id=SCHOOL_B, listing_id=1, requester_user_id=12, owner_user_id=12,
            request_type="purchase", offered_price=150, status="pending",
        ))
        self.db.commit()
        self.assertEqual(repo.list_requests(self.db, SCHOOL_A, self.parent_a, direction="received")["total"], 1)
        self.assertEqual(repo.list_requests(self.db, SCHOOL_A, self.parent_b, direction="sent")["total"], 1)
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
        with self.assertRaises(ForbiddenError):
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
        image = BarterImage(
            school_id=SCHOOL_B, uploader_user_id=12, file_name="image_b.png",
            file_url="/api/v1/barter/images/1", is_active=True,
        )
        self.db.add(image)
        self.db.commit()
        with self.assertRaises(NotFoundError):
            repo.image_path(self.db, SCHOOL_A, image.image_id)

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


if __name__ == "__main__":
    unittest.main()
