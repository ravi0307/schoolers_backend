"""
Parent Portal Communication backend tests.

Runs against an in-memory SQLite database (subset of the shared schema), so it
works anywhere without a live Postgres. Covers announcement audience/tenant
authorization, per-parent notification state, idempotent event generation,
acknowledgements, preferences, summary counts and the combined feed.
"""
import asyncio
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from common.dependencies import CurrentUser
from common.exceptions import ForbiddenError, NotFoundError
from common.models import (
    Base,
    AcademicEvent,
    AnnouncementAcknowledgement,
    Broadcast,
    BroadcastAttachment,
    Holiday,
    Parent,
    ParentNotification,
    ParentNotificationDelivery,
    ParentNotificationPreference,
    ParentStudent,
    Route,
    RouteStudent,
    School,
    SchoolClass,
    Student,
    User,
)
from common.parent_notifications import (
    channel_enabled,
    create_parent_notification,
    notify_parents_for_student,
    parents_for_student,
)
import common.parent_notifications as parent_notifications
import services.communication_service.repository as repo
from services.communication_service.schemas import PreferenceUpdate

TABLES = [
    "schools", "users", "parents", "students", "parent_student",
    "classes", "routes", "route_students", "broadcasts",
    "broadcast_attachments", "announcement_acknowledgements",
    "parent_notifications", "parent_notification_deliveries",
    "parent_notification_preferences", "academic_events", "holidays",
]

NOW = datetime(2026, 11, 20, 10, 0, 0)
SCHOOL_A = 1
SCHOOL_B = 2


class ParentCommunicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The async drain runs DB work in worker threads; share one in-memory DB.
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
        # SMTP is unset by default in CI; make email availability explicit for
        # every assertion in this file. Individual tests override it.
        email_patch = patch.object(
            parent_notifications, "is_email_configured", return_value=True
        )
        email_patch.start()
        self.addCleanup(email_patch.stop)
        self.db: Session = self.Session()
        for name in TABLES:
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self._seed()
        self.parent_user = CurrentUser(
            user_id=10, role="parent", school_id=SCHOOL_A, linked_person_id=100
        )

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    # ------------------------------------------------------------------
    # Fixtures
    # ------------------------------------------------------------------
    def _seed(self):
        db = self.db
        db.add_all([
            School(
                school_id=SCHOOL_A, name="School A", address="A", pincode="1",
                city="City", state="State", primary_contact="111",
                primary_email="a@example.com", status="Active",
            ),
            School(
                school_id=SCHOOL_B, name="School B", address="B", pincode="2",
                city="City", state="State", primary_contact="222",
                primary_email="b@example.com", status="Active",
            ),
        ])
        db.add_all([
            SchoolClass(class_id=1, school_id=SCHOOL_A, name="Class 1"),
            SchoolClass(class_id=2, school_id=SCHOOL_A, name="Class 2"),
            SchoolClass(class_id=3, school_id=SCHOOL_B, name="Class 3"),
        ])
        db.add_all([
            Student(student_id=7, school_id=SCHOOL_A, class_id=1,
                    admission_no="A7", name="Aarav Sharma"),
            Student(student_id=8, school_id=SCHOOL_A, class_id=2,
                    admission_no="A8", name="Diya Sharma"),
            Student(student_id=9, school_id=SCHOOL_B, class_id=3,
                    admission_no="B9", name="Riya Verma"),
        ])
        db.add_all([
            Parent(parent_id=100, school_id=SCHOOL_A, name="Parent A",
                   phone="900", email="parenta@example.com"),
            Parent(parent_id=101, school_id=SCHOOL_A, name="Parent B",
                   phone="901", email="parentb@example.com"),
            Parent(parent_id=102, school_id=SCHOOL_B, name="Parent C",
                   phone="902", email="parentc@example.com"),
        ])
        db.add_all([
            ParentStudent(parent_id=100, student_id=7),
            ParentStudent(parent_id=100, student_id=8),
            ParentStudent(parent_id=101, student_id=8),
            ParentStudent(parent_id=102, student_id=9),
        ])
        db.add_all([
            User(user_id=10, school_id=SCHOOL_A, role="parent",
                 username="parenta", password_hash="x", linked_person_id=100),
            User(user_id=11, school_id=SCHOOL_A, role="parent",
                 username="parentb", password_hash="x", linked_person_id=101),
            User(user_id=12, school_id=SCHOOL_B, role="parent",
                 username="parentc", password_hash="x", linked_person_id=102),
            User(user_id=99, school_id=SCHOOL_A, role="admin",
                 username="admina", password_hash="x", linked_person_id=None),
        ])
        db.add_all([
            Route(route_id=1, school_id=SCHOOL_A, name="Route 1", vehicle="Bus A"),
            Route(route_id=2, school_id=SCHOOL_B, name="Route 2", vehicle="Bus B"),
        ])
        db.add_all([
            RouteStudent(route_id=1, student_id=7, status="pending"),
            RouteStudent(route_id=2, student_id=9, status="pending"),
        ])
        db.add_all([
            self._broadcast(1, SCHOOL_A, "school", "General notice", "normal"),
            self._broadcast(2, SCHOOL_A, "class", "Class 1 note", "normal", class_id=1),
            self._broadcast(3, SCHOOL_A, "class", "Class 2 note", "important", class_id=2),
            self._broadcast(4, SCHOOL_A, "route", "Route 1 delay", "normal", route_id=1),
            self._broadcast(5, SCHOOL_B, "school", "Other school notice", "urgent"),
            self._broadcast(6, SCHOOL_A, "school", "Draft notice", "urgent",
                            status="draft"),
            self._broadcast(7, SCHOOL_A, "school", "Expired notice", "urgent",
                            expires_at=NOW - timedelta(days=1)),
            self._broadcast(8, SCHOOL_A, "school", "Acknowledge me", "urgent",
                            ack=True),
        ])
        db.add_all([
            AcademicEvent(event_id=1, school_id=SCHOOL_A, event_type="exam_period",
                          title="Midterm Week", start_date=date.today() + timedelta(days=2),
                          end_date=date.today() + timedelta(days=4),
                          applicable_class_ids=[1]),
            AcademicEvent(event_id=2, school_id=SCHOOL_A, event_type="result_date",
                          title="Result Day", start_date=date.today() + timedelta(days=1),
                          end_date=date.today() + timedelta(days=1),
                          applicable_class_ids=[2]),
            Holiday(holiday_id=1, school_id=SCHOOL_A, occasion="Diwali",
                    holiday_date=date.today() + timedelta(days=5)),
        ])
        db.commit()

    @staticmethod
    def _broadcast(broadcast_id, school_id, scope, message, priority,
                   class_id=None, route_id=None, status="published",
                   expires_at=None, ack=False):
        return Broadcast(
            broadcast_id=broadcast_id, school_id=school_id, scope=scope,
            class_id=class_id, route_id=route_id, role_name="Admin",
            sender_name="V. Joshi", message=message, title=message,
            description=message, category="general", priority=priority,
            publication_status=status, published_at=NOW, expires_at=expires_at,
            acknowledgement_required=ack, created_at=NOW,
        )

    def _make_notification(self, notification_id, *, student_id=7, priority="normal",
                           read_at=None, source_type="attendance", key=None,
                           expires_at=None):
        notification = ParentNotification(
            notification_id=notification_id,
            school_id=SCHOOL_A,
            recipient_user_id=10,
            parent_id=100,
            student_id=student_id,
            category="attendance" if source_type == "attendance" else "announcement",
            title=f"Notification {notification_id}",
            message="Test message",
            priority=priority,
            source_module="attendance",
            source_type=source_type,
            source_event_key=key or f"event:{notification_id}",
            deep_link="/parent/attendance",
            created_at=NOW + timedelta(minutes=notification_id),
            read_at=read_at,
            expires_at=expires_at,
        )
        self.db.add(notification)
        self.db.commit()
        return notification

    # ------------------------------------------------------------------
    # Announcement visibility and authorization
    # ------------------------------------------------------------------
    def test_parent_sees_only_published_applicable_announcements(self):
        result = repo.list_parent_announcements(
            self.db, SCHOOL_A, self.parent_user, page=1, page_size=50
        )
        titles = {item["title"] for item in result["items"]}
        self.assertEqual(
            titles,
            {"General notice", "Class 1 note", "Class 2 note",
             "Route 1 delay", "Acknowledge me"},
        )
        self.assertNotIn("Draft notice", titles)
        self.assertNotIn("Expired notice", titles)
        self.assertNotIn("Other school notice", titles)

    def test_child_scope_narrows_announcements(self):
        result = repo.list_parent_announcements(
            self.db, SCHOOL_A, self.parent_user, student_id=7,
            page=1, page_size=50,
        )
        titles = {item["title"] for item in result["items"]}
        self.assertIn("Class 1 note", titles)
        self.assertIn("Route 1 delay", titles)
        self.assertNotIn("Class 2 note", titles)

    def test_cross_school_child_is_forbidden(self):
        # A child outside the caller's school is reported as not found rather
        # than forbidden, so student ids cannot be enumerated across tenants.
        with self.assertRaises(NotFoundError):
            repo.list_parent_announcements(
                self.db, SCHOOL_A, self.parent_user, student_id=9
            )

    def test_unlinked_child_is_forbidden(self):
        # A student in the same school but not linked to this parent.
        self.db.add(Student(student_id=10, school_id=SCHOOL_A, class_id=1,
                            admission_no="A10", name="Unlinked"))
        self.db.commit()
        with self.assertRaises(ForbiddenError):
            repo.get_parent_announcement(self.db, SCHOOL_A, 1, self.parent_user,
                                         student_id=10)

    def test_admin_cannot_use_parent_endpoints(self):
        admin = CurrentUser(user_id=99, role="admin", school_id=SCHOOL_A,
                            linked_person_id=None)
        with self.assertRaises(ForbiddenError):
            repo.unread_notification_count(self.db, SCHOOL_A, admin)
        with self.assertRaises(ForbiddenError):
            repo.list_parent_announcements(self.db, SCHOOL_A, admin)

    def test_parent_without_school_or_link_is_forbidden(self):
        bad = CurrentUser(user_id=10, role="parent", school_id=None,
                          linked_person_id=100)
        with self.assertRaises(ForbiddenError):
            repo.unread_notification_count(self.db, SCHOOL_A, bad)

    def test_announcement_detail_is_scoped(self):
        detail = repo.get_parent_announcement(self.db, SCHOOL_A, 2, self.parent_user)
        self.assertEqual(detail["broadcast_id"], 2)
        self.assertEqual(detail["publisher"], "Admin V. Joshi")
        with self.assertRaises(NotFoundError):
            repo.get_parent_announcement(self.db, SCHOOL_A, 5, self.parent_user)
        with self.assertRaises(NotFoundError):
            repo.get_parent_announcement(self.db, SCHOOL_A, 6, self.parent_user)

    # ------------------------------------------------------------------
    # Notification generation, dedupe and read/unread
    # ------------------------------------------------------------------
    def test_event_notification_is_idempotent(self):
        first = notify_parents_for_student(
            self.db, 7,
            category="attendance", title="Absent", message="Absent today",
            source_module="attendance", source_type="attendance",
            source_event_key="attendance:7:2026-11-20:Absent",
        )
        second = notify_parents_for_student(
            self.db, 7,
            category="attendance", title="Absent", message="Absent today",
            source_module="attendance", source_type="attendance",
            source_event_key="attendance:7:2026-11-20:Absent",
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(
            self.db.query(ParentNotification).count(), 1
        )
        # In-app is delivered immediately; email is queued, never blocking.
        channels = {
            row.channel: row.status
            for row in self.db.query(ParentNotificationDelivery).all()
        }
        self.assertEqual(channels["in_app"], "delivered")
        self.assertEqual(channels["email"], "queued")

    def test_email_channel_disabled_when_smtp_is_not_configured(self):
        with patch.object(parent_notifications, "is_email_configured", return_value=False):
            created = notify_parents_for_student(
                self.db, 7,
                category="attendance", title="Absent", message="No SMTP",
                source_module="attendance", source_type="attendance",
                source_event_key="attendance:7:2026-11-23:Absent",
            )
        self.assertEqual(len(created), 1)
        channels = {
            row.channel
            for row in self.db.query(ParentNotificationDelivery)
            .filter(ParentNotificationDelivery.notification_id == created[0].notification_id)
            .all()
        }
        self.assertEqual(channels, {"in_app"})

    def test_draft_broadcast_never_notifies_parents(self):
        draft = self._broadcast(
            20, SCHOOL_A, "school", "Draft urgent notice", "urgent", status="draft"
        )
        self.db.add(draft)
        self.db.commit()
        self.assertEqual([], repo.notify_announcement_published(self.db, draft))
        self.assertEqual([], repo.notify_announcement_updated(self.db, draft))
        self.assertEqual(
            0,
            self.db.query(ParentNotification)
            .filter(
                ParentNotification.source_event_key == "broadcast:20:published"
            )
            .count(),
        )

    def test_expired_broadcast_never_notifies_parents(self):
        expired = self._broadcast(
            23, SCHOOL_A, "school", "Expired urgent", "urgent",
            expires_at=datetime.now() - timedelta(minutes=1),
        )
        self.db.add(expired)
        self.db.commit()
        self.assertEqual([], repo.notify_announcement_published(self.db, expired))
        self.assertEqual([], repo.notify_announcement_updated(self.db, expired))
        self.assertEqual(
            0,
            self.db.query(ParentNotification)
            .filter(
                ParentNotification.source_event_key.in_(
                    [
                        "broadcast:23:published",
                        "broadcast:23:updated:urgent:published",
                    ]
                )
            )
            .count(),
        )

    def test_update_notification_marks_announcement_read(self):
        # A read update notification uses a key with priority/status suffixes;
        # it must count as read just like the publish notification does.
        self._make_notification(
            30, source_type="broadcast",
            key="broadcast:1:updated:important:published", read_at=NOW,
        )
        # An unread update for a different announcement must not mark it read.
        self._make_notification(
            31, source_type="broadcast",
            key="broadcast:2:updated:important:published",
        )
        read = repo.list_parent_announcements(
            self.db, SCHOOL_A, self.parent_user, read_status="read", page_size=50
        )
        read_ids = {item["broadcast_id"] for item in read["items"]}
        self.assertIn(1, read_ids)
        self.assertNotIn(2, read_ids)
        unread = repo.list_parent_announcements(
            self.db, SCHOOL_A, self.parent_user,
            read_status="unread", page_size=50,
        )
        self.assertNotIn(1, {item["broadcast_id"] for item in unread["items"]})

    def test_route_broadcast_notifies_only_parents_on_that_route(self):
        broadcast = self._broadcast(
            21, SCHOOL_A, "route", "Route one urgent", "important", route_id=1
        )
        self.db.add(broadcast)
        self.db.commit()
        created = repo.notify_announcement_published(self.db, broadcast)
        self.assertEqual({item.parent_id for item in created}, {100})

    def test_pilot_broadcast_never_notifies_parents(self):
        broadcast = self._broadcast(
            22, SCHOOL_A, "pilot", "Pilot urgent", "urgent", route_id=1
        )
        self.db.add(broadcast)
        self.db.commit()
        self.assertEqual([], repo.notify_announcement_published(self.db, broadcast))

    def test_notification_reaches_all_linked_parents_once(self):
        created = notify_parents_for_student(
            self.db, 8,
            category="attendance", title="Present", message="Present today",
            source_module="attendance", source_type="attendance",
            source_event_key="attendance:8:2026-11-21:Present",
        )
        self.assertEqual(len(created), 2)
        self.assertEqual(
            {row.recipient_user_id for row in created}, {10, 11}
        )

    def test_notification_is_school_scoped_to_student(self):
        created = notify_parents_for_student(
            self.db, 9,
            category="attendance", title="Present", message="Present today",
            source_module="attendance", source_type="attendance",
            source_event_key="attendance:9:2026-11-21:Present",
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].school_id, SCHOOL_B)
        self.assertEqual(created[0].recipient_user_id, 12)

    def test_read_unread_and_mark_all(self):
        self._make_notification(1)
        self._make_notification(2)
        self.assertEqual(
            repo.unread_notification_count(self.db, SCHOOL_A, self.parent_user), 2
        )
        repo.set_notification_read(self.db, SCHOOL_A, 1, self.parent_user, read=True)
        self.assertEqual(
            repo.unread_notification_count(self.db, SCHOOL_A, self.parent_user), 1
        )
        record = repo.get_parent_notification(self.db, SCHOOL_A, 1, self.parent_user)
        self.assertIsNotNone(record["read_at"])
        repo.set_notification_read(self.db, SCHOOL_A, 1, self.parent_user, read=False)
        self.assertEqual(
            repo.unread_notification_count(self.db, SCHOOL_A, self.parent_user), 2
        )
        repo.mark_all_notifications_read(self.db, SCHOOL_A, self.parent_user)
        self.assertEqual(
            repo.unread_notification_count(self.db, SCHOOL_A, self.parent_user), 0
        )

    def test_cannot_read_another_parents_notification(self):
        self._make_notification(1)
        other = CurrentUser(user_id=11, role="parent", school_id=SCHOOL_A,
                            linked_person_id=101)
        with self.assertRaises(NotFoundError):
            repo.get_parent_notification(self.db, SCHOOL_A, 1, other)
        with self.assertRaises(NotFoundError):
            repo.set_notification_read(self.db, SCHOOL_A, 1, other, read=True)

    def test_notification_filters_and_pagination(self):
        self._make_notification(1, priority="normal")
        self._make_notification(2, priority="urgent")
        self._make_notification(3, priority="normal", read_at=NOW)
        unread = repo.list_parent_notifications(
            self.db, SCHOOL_A, self.parent_user, read_status="unread"
        )
        self.assertEqual(unread["total"], 2)
        self.assertEqual(unread["total_pages"], 1)
        paged = repo.list_parent_notifications(
            self.db, SCHOOL_A, self.parent_user, page=2, page_size=2
        )
        self.assertEqual(paged["total"], 3)
        self.assertEqual(len(paged["items"]), 1)
        urgent = repo.list_parent_notifications(
            self.db, SCHOOL_A, self.parent_user, priority="urgent"
        )
        self.assertEqual([item["notification_id"] for item in urgent["items"]], [2])

    def test_delivery_state_is_independent_of_read_state(self):
        notification = self._make_notification(1)
        repo.set_notification_read(self.db, SCHOOL_A, 1, self.parent_user, read=True)
        email = (
            self.db.query(ParentNotificationDelivery)
            .filter(
                ParentNotificationDelivery.notification_id == notification.notification_id,
                ParentNotificationDelivery.channel == "email",
            )
            .first()
        )
        self.assertIsNone(email)  # No email row exists without a notification helper.
        created = notify_parents_for_student(
            self.db, 7,
            category="attendance", title="Absent", message="Absent today",
            source_module="attendance", source_type="attendance",
            source_event_key="attendance:7:2026-11-22:Absent",
        )
        self.assertEqual(len(created), 1)
        repo.set_notification_read(
            self.db, SCHOOL_A, created[0].notification_id, self.parent_user, read=True
        )
        self.assertIsNotNone(
            repo.get_parent_notification(
                self.db, SCHOOL_A, created[0].notification_id, self.parent_user
            )["read_at"]
        )
        delivery = (
            self.db.query(ParentNotificationDelivery)
            .filter(
                ParentNotificationDelivery.notification_id == created[0].notification_id,
                ParentNotificationDelivery.channel == "email",
            )
            .first()
        )
        self.assertEqual(delivery.status, "queued")
        self.assertEqual(delivery.attempts, 0)

    def test_email_delivery_retry_is_bounded_and_respects_retry_age(self):
        self._make_notification(1)
        self._make_notification(2)
        self.db.add_all([
            ParentNotificationDelivery(
                notification_id=1, school_id=SCHOOL_A, channel="email",
                status="failed", attempts=1,
                last_attempt_at=NOW - timedelta(minutes=10),
            ),
            ParentNotificationDelivery(
                notification_id=2, school_id=SCHOOL_A, channel="email",
                status="failed", attempts=1,
                last_attempt_at=NOW - timedelta(seconds=10),
            ),
        ])
        self.db.commit()
        with patch.object(parent_notifications, "_now", return_value=NOW), \
             patch.object(parent_notifications, "SessionLocal", side_effect=self.Session), \
             patch.object(
                 parent_notifications, "send_parent_notification_email", return_value=True
             ) as send:
            processed = parent_notifications.process_queued_deliveries([1, 2])
        self.assertEqual(processed, 1)
        self.assertEqual(send.call_count, 1)
        rows = (
            self.db.query(ParentNotificationDelivery)
            .filter(ParentNotificationDelivery.channel == "email")
            .all()
        )
        self.assertEqual(sorted(row.status for row in rows), ["failed", "sent"])
        retried = next(row for row in rows if row.status == "sent")
        self.assertEqual(retried.attempts, 2)
        self.assertIsNone(retried.failure_reason)
        self.assertIsNotNone(retried.delivered_at)

    def _seed_email_deliveries(self, count, *, status="queued", attempts=0):
        created = []
        for index in range(count):
            notification = ParentNotification(
                school_id=SCHOOL_A,
                recipient_user_id=10,
                parent_id=100,
                student_id=7,
                category="attendance",
                title=f"Drain {index}",
                message="Drain test",
                priority="normal",
                source_module="attendance",
                source_type="attendance",
                source_event_key=f"drain:{index}",
                created_at=NOW,
            )
            self.db.add(notification)
            self.db.flush()
            self.db.add(
                ParentNotificationDelivery(
                    notification_id=notification.notification_id,
                    school_id=SCHOOL_A,
                    channel="email",
                    status=status,
                    attempts=attempts,
                    last_attempt_at=NOW if status == "failed" else None,
                )
            )
            created.append(notification)
        self.db.commit()
        return created

    def test_async_drain_processes_every_batch(self):
        self._seed_email_deliveries(60)
        with patch.object(parent_notifications, "_now", return_value=NOW), \
             patch.object(parent_notifications, "SessionLocal", side_effect=self.Session), \
             patch.object(
                 parent_notifications, "send_parent_notification_email", return_value=True
             ) as send:
            processed = asyncio.run(
                parent_notifications.drain_parent_email_deliveries(batch_size=50)
            )
        self.assertEqual(processed, 60)
        self.assertEqual(send.call_count, 60)
        self.assertEqual(
            self.db.query(ParentNotificationDelivery)
            .filter(ParentNotificationDelivery.status == "sent")
            .count(),
            60,
        )

    def test_async_drain_retries_failure_with_delivery_identity(self):
        self._seed_email_deliveries(1, status="failed", attempts=1)
        delivery = self.db.query(ParentNotificationDelivery).one()
        with patch.object(parent_notifications, "_now", return_value=NOW), \
             patch.object(parent_notifications, "RETRY_MIN_AGE", timedelta(0)), \
             patch.object(parent_notifications, "SessionLocal", side_effect=self.Session), \
             patch.object(
                 parent_notifications,
                 "send_parent_notification_email",
                 side_effect=[False, True],
             ) as send:
            processed = asyncio.run(parent_notifications.drain_parent_email_deliveries())
        self.assertEqual(processed, 2)
        self.assertEqual(send.call_count, 2)
        for call in send.call_args_list:
            self.assertEqual(call.kwargs["delivery_id"], delivery.delivery_id)
        self.db.refresh(delivery)
        self.assertEqual(delivery.status, "sent")
        self.assertEqual(delivery.attempts, 3)

    # ------------------------------------------------------------------
    # Acknowledgements
    # ------------------------------------------------------------------
    def test_acknowledgement_is_idempotent_and_scoped(self):
        first = repo.acknowledge_announcement(
            self.db, SCHOOL_A, 8, self.parent_user
        )
        self.assertFalse(first["already_acknowledged"])
        second = repo.acknowledge_announcement(
            self.db, SCHOOL_A, 8, self.parent_user
        )
        self.assertTrue(second["already_acknowledged"])
        self.assertEqual(
            self.db.query(AnnouncementAcknowledgement).count(), 1
        )
        with self.assertRaises(ForbiddenError):
            repo.acknowledge_announcement(self.db, SCHOOL_A, 1, self.parent_user)
        with self.assertRaises(NotFoundError):
            repo.acknowledge_announcement(self.db, SCHOOL_A, 5, self.parent_user)

    def test_acknowledged_flag_reflected_in_announcement(self):
        repo.acknowledge_announcement(self.db, SCHOOL_A, 8, self.parent_user)
        detail = repo.get_parent_announcement(self.db, SCHOOL_A, 8, self.parent_user)
        self.assertTrue(detail["acknowledgement_required"])
        self.assertIsNotNone(detail["acknowledged_at"])

    # ------------------------------------------------------------------
    # Preferences
    # ------------------------------------------------------------------
    def test_preferences_persist_and_unavailable_channels_stay_off(self):
        result = repo.update_notification_preferences(
            self.db, SCHOOL_A, self.parent_user,
            [
                {"category": "attendance", "channel": "email", "enabled": False},
                {"category": "transport", "channel": "email", "enabled": True},
                {"category": "gallery", "channel": "email", "enabled": True},
                {"category": "attendance", "channel": "sms", "enabled": True},
                {"category": "attendance", "channel": "in_app", "enabled": False},
            ],
        )
        by_key = {
            (item["category"], item["channel"]): item for item in result["preferences"]
        }
        self.assertFalse(by_key[("attendance", "email")]["enabled"])
        self.assertTrue(by_key[("transport", "email")]["enabled"])
        self.assertTrue(by_key[("gallery", "email")]["enabled"])
        self.assertFalse(by_key[("attendance", "sms")]["enabled"])
        self.assertTrue(by_key[("attendance", "sms")]["mandatory"] is False)
        self.assertTrue(by_key[("attendance", "in_app")]["mandatory"])
        self.assertTrue(by_key[("attendance", "in_app")]["enabled"])
        self.assertEqual(
            self.db.query(ParentNotificationPreference).count(), 3
        )
        # Reload from the database through the public API.
        reloaded = repo.get_notification_preferences(
            self.db, SCHOOL_A, self.parent_user
        )
        reloaded_key = {
            (item["category"], item["channel"]): item
            for item in reloaded["preferences"]
        }
        self.assertFalse(reloaded_key[("attendance", "email")]["enabled"])

    def test_urgent_notification_ignores_email_opt_out(self):
        repo.update_notification_preferences(
            self.db, SCHOOL_A, self.parent_user,
            [{"category": "attendance", "channel": "email", "enabled": False}],
        )
        self.assertFalse(
            channel_enabled(self.db, SCHOOL_A, 100, "attendance", "email", "normal")
        )
        self.assertTrue(
            channel_enabled(self.db, SCHOOL_A, 100, "attendance", "email", "urgent")
        )
        self.assertTrue(
            channel_enabled(self.db, SCHOOL_A, 100, "attendance", "in_app")
        )

    def test_direct_notification_helper_respects_preference(self):
        parent = self.db.query(Parent).filter(Parent.parent_id == 100).first()
        user = self.db.query(User).filter(User.user_id == 10).first()
        preference = ParentNotificationPreference(
            school_id=SCHOOL_A, parent_id=100, user_id=10,
            category="transport", channel="email", enabled=False,
        )
        self.db.add(preference)
        self.db.commit()
        created = create_parent_notification(
            self.db, school_id=SCHOOL_A, parent=parent, user=user,
            student_id=7, category="transport", title="Bus delayed",
            message="Route 1 is delayed", source_module="transport",
            source_type="transport_pickdrop", source_event_key="defer:1",
        )
        self.assertIsNotNone(created)
        channels = {
            row.channel
            for row in self.db.query(ParentNotificationDelivery)
            .filter(ParentNotificationDelivery.notification_id == created.notification_id)
            .all()
        }
        self.assertEqual(channels, {"in_app"})

    # ------------------------------------------------------------------
    # Summary, feed and events
    # ------------------------------------------------------------------
    def test_summary_counts_come_from_database(self):
        self._make_notification(1, priority="urgent")
        self._make_notification(2, priority="normal")
        summary = repo.communication_summary(
            self.db, SCHOOL_A, self.parent_user
        )
        self.assertEqual(summary["total_announcements"], 5)
        self.assertEqual(summary["unread_notifications"], 2)
        self.assertEqual(summary["important_updates"], 3)  # 2 announcements + 1 urgent
        self.assertEqual(summary["upcoming_events"], 3)

    def test_combined_feed_merges_announcements_and_notifications(self):
        self._make_notification(1)
        feed = repo.communication_feed(
            self.db, SCHOOL_A, self.parent_user, page=1, page_size=50
        )
        types = {item["type"] for item in feed["items"]}
        self.assertEqual(types, {"announcement", "notification"})
        self.assertEqual(feed["total"], 6)
        only_notifications = repo.communication_feed(
            self.db, SCHOOL_A, self.parent_user, item_type="notification"
        )
        self.assertEqual(only_notifications["total"], 1)

    def test_combined_feed_important_tab_filters_at_query_level(self):
        self._make_notification(1, priority="urgent")
        self._make_notification(2, priority="normal")
        important = repo.communication_feed(
            self.db, SCHOOL_A, self.parent_user, important_only=True,
            page=1, page_size=50,
        )
        self.assertEqual(important["total"], 3)
        self.assertTrue(
            all(item["priority"] in ("important", "urgent") for item in important["items"])
        )
        announcements_only = repo.communication_feed(
            self.db, SCHOOL_A, self.parent_user, item_type="announcement",
            important_only=True, page=1, page_size=50,
        )
        self.assertEqual(announcements_only["total"], 2)
        self.assertTrue(all(item["type"] == "announcement" for item in announcements_only["items"]))

    def test_combined_feed_counts_all_matches_and_pages_past_source_cap(self):
        for index in range(101):
            self.db.add(self._broadcast(
                1000 + index, SCHOOL_A, "school", f"Urgent {index}", "urgent"
            ))
        self.db.commit()
        feed = repo.communication_feed(
            self.db, SCHOOL_A, self.parent_user,
            item_type="announcement", important_only=True,
            page=11, page_size=10,
        )
        # 101 new + broadcast 3 + broadcast 8; the 100-row source cap must not
        # truncate the total or leave the last page empty.
        self.assertEqual(feed["total"], 103)
        self.assertEqual(feed["total_pages"], 11)
        # The old 100-row source cap left this page empty; 3 records remain.
        self.assertEqual(len(feed["items"]), 3)

    def test_upcoming_events_respect_child_class(self):
        events = repo.upcoming_events(
            self.db, SCHOOL_A, self.parent_user, student_id=8
        )
        titles = {item["title"] for item in events}
        self.assertIn("Result Day", titles)
        self.assertNotIn("Midterm Week", titles)
        self.assertIn("Diwali", titles)

    def test_attachment_is_scoped_to_visible_announcement(self):
        attachment = BroadcastAttachment(
            broadcast_id=1, school_id=SCHOOL_A, original_name="note.pdf",
            storage_key="doc_test.pdf", content_type="application/pdf",
            size_bytes=10,
        )
        self.db.add(attachment)
        self.db.commit()
        with self.assertRaises(NotFoundError):
            repo.parent_attachment_path(self.db, SCHOOL_A, 5, attachment.attachment_id,
                                        self.parent_user)
        with self.assertRaises(NotFoundError):
            repo.parent_attachment_path(self.db, SCHOOL_A, 1, 999, self.parent_user)

    def test_child_scope_keeps_schoolwide_notifications(self):
        self._make_notification(1, student_id=7)
        self._make_notification(2, student_id=None, source_type="announcement")
        self._make_notification(3, student_id=8)

        for student_id, expected in ((7, 2), (8, 2)):
            self.assertEqual(
                repo.unread_notification_count(
                    self.db, SCHOOL_A, self.parent_user, student_id=student_id
                ),
                expected,
            )
            listed = repo.list_parent_notifications(
                self.db, SCHOOL_A, self.parent_user, student_id=student_id
            )
            self.assertEqual(listed["total"], expected)
            self.assertTrue(any(row["student_id"] is None for row in listed["items"]))
            summary = repo.communication_summary(
                self.db, SCHOOL_A, self.parent_user, student_id=student_id
            )
            self.assertEqual(summary["unread_notifications"], expected)

        updated = repo.mark_all_notifications_read(
            self.db, SCHOOL_A, self.parent_user, student_id=7
        )
        self.assertEqual(updated["updated"], 2)
        self.assertEqual(
            repo.unread_notification_count(
                self.db, SCHOOL_A, self.parent_user, student_id=8
            ),
            1,
        )

    def test_expired_notification_is_hidden_from_inbox(self):
        expired = self._make_notification(
            4, expires_at=NOW - timedelta(minutes=1)
        )
        self.assertEqual(
            repo.unread_notification_count(self.db, SCHOOL_A, self.parent_user), 0
        )
        self.assertEqual(
            repo.list_parent_notifications(self.db, SCHOOL_A, self.parent_user)["total"], 0
        )
        with self.assertRaises(NotFoundError):
            repo.get_parent_notification(
                self.db, SCHOOL_A, expired.notification_id, self.parent_user
            )

    def test_read_mutation_returns_child_name(self):
        self._make_notification(1, student_id=7)
        result = repo.set_notification_read(
            self.db, SCHOOL_A, 1, self.parent_user, read=True
        )
        self.assertEqual(result["child_name"], "Aarav Sharma")

    def test_feed_read_state_matches_notification_read_state(self):
        self._make_notification(
            1, source_type="broadcast", key="broadcast:1:published"
        )
        repo.set_notification_read(self.db, SCHOOL_A, 1, self.parent_user, read=True)
        feed = repo.communication_feed(
            self.db, SCHOOL_A, self.parent_user,
            item_type="announcement", page=1, page_size=50,
        )
        by_id = {row["id"]: row for row in feed["items"]}
        self.assertTrue(by_id[1]["read"])
        self.assertFalse(by_id[2]["read"])

    def test_events_preference_category_round_trips(self):
        update = PreferenceUpdate(category="events", channel="email", enabled=False)
        result = repo.update_notification_preferences(
            self.db, SCHOOL_A, self.parent_user, [update.model_dump()]
        )
        by_key = {
            (item["category"], item["channel"]): item for item in result["preferences"]
        }
        self.assertFalse(by_key[("events", "email")]["enabled"])
        self.assertTrue(by_key[("events", "email")]["available"])

    def test_zero_student_id_is_rejected_instead_of_widening_scope(self):
        self._make_notification(1, student_id=7)
        self._make_notification(2, student_id=8)
        for call in (
            lambda: repo.list_parent_notifications(
                self.db, SCHOOL_A, self.parent_user, student_id=0
            ),
            lambda: repo.unread_notification_count(
                self.db, SCHOOL_A, self.parent_user, student_id=0
            ),
            lambda: repo.get_parent_notification(
                self.db, SCHOOL_A, 1, self.parent_user, student_id=0
            ),
            lambda: repo.mark_all_notifications_read(
                self.db, SCHOOL_A, self.parent_user, student_id=0
            ),
        ):
            with self.assertRaises(NotFoundError):
                call()
        self.assertEqual(
            repo.unread_notification_count(self.db, SCHOOL_A, self.parent_user), 2
        )

    def test_events_category_satisfies_model_check_constraint(self):
        notification = self._make_notification(3, source_type="academic_event")
        notification.category = "events"
        self.db.commit()
        stored = self.db.query(ParentNotification).filter_by(notification_id=3).one()
        self.assertEqual(stored.category, "events")


if __name__ == "__main__":
    unittest.main()
