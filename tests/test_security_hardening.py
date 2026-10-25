"""
Regression tests for the security fixes raised on the PR review:

- bcrypt's 72-byte limit is enforced for multibyte passwords everywhere a
  password can be set (so a Unicode password can't reach `hash_password`).
- Password reset requires a one-time token, not just a known identifier, and
  unknown identifiers are indistinguishable from known ones at the service.
- Broadcast senders are server-derived (no impersonation) and each role can
  only address its allowed audiences.
- A parent without a linked person record only sees school-wide broadcasts.
- Class-scoped reads/writes are bound to the caller's school.
"""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from common.dependencies import CurrentUser
from common.exceptions import ForbiddenError, NotFoundError, UnauthorizedError
from common.models import (
    Base,
    Broadcast,
    Mark,
    Parent,
    ParentStudent,
    Pilot,
    School,
    SchoolClass,
    Staff,
    Student,
    Subject,
    TeacherClassSubject,
    User,
)
from common.security import hash_password, validate_password_byte_length, verify_password
from services.auth_service.schemas import ForgotPasswordResetRequest
from services.transport_service.schemas import PilotCreate, PilotUpdate
import services.auth_service.service as auth_service
import services.communication_service.repository as comm_repo
import services.marks_service.repository as marks_repo
import services.attendance_service.repository as attendance_repo

EMOJI = "\U0001F600"  # 4 UTF-8 bytes each


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


_ENGINES = []


def make_session(tables):
    engine = create_engine("sqlite://")
    _ENGINES.append(engine)
    Base.metadata.create_all(engine, tables=[Base.metadata.tables[name] for name in tables])
    return sessionmaker(bind=engine, autoflush=False, future=True)


def tearDownModule():
    for engine in _ENGINES:
        engine.dispose()


class PasswordByteLengthTests(unittest.TestCase):
    def test_ascii_password_at_limit_is_accepted(self):
        validate_password_byte_length("a" * 72)

    def test_multibyte_password_over_limit_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_password_byte_length(EMOJI * 19)  # 76 bytes
        with self.assertRaises(ValueError):
            validate_password_byte_length("é" * 37)  # 74 bytes

    def test_hash_password_handles_multibyte_within_limit(self):
        plain = EMOJI * 18  # exactly 72 bytes
        hashed = hash_password(plain)
        self.assertTrue(verify_password(plain, hashed))

    def test_hash_password_rejects_multibyte_over_limit(self):
        with self.assertRaises(ValueError):
            hash_password(EMOJI * 40)

    def test_reset_schema_rejects_over_limit_multibyte_password(self):
        with self.assertRaises(ValidationError):
            ForgotPasswordResetRequest(identifier="a", otp="123456", new_password=EMOJI * 19)

    def test_reset_schema_accepts_valid_otp(self):
        payload = ForgotPasswordResetRequest(
            identifier="a", otp="123456", new_password="supersecret"
        )
        self.assertEqual(payload.new_password, "supersecret")
        self.assertEqual(payload.otp, "123456")

    def test_reset_schema_requires_six_digit_numeric_otp(self):
        for bad in ("12345", "1234567", "abcdef", "12 456", ""):
            with self.subTest(otp=bad):
                with self.assertRaises(ValidationError):
                    ForgotPasswordResetRequest(identifier="a", otp=bad, new_password="supersecret")
        with self.assertRaises(ValidationError):
            ForgotPasswordResetRequest(identifier="a", new_password="supersecret")

    def test_pilot_schemas_reject_over_limit_multibyte_password(self):
        with self.assertRaises(ValidationError):
            PilotCreate(username="p", password=EMOJI * 19, full_name="P", phone="1")
        with self.assertRaises(ValidationError):
            PilotUpdate(password=EMOJI * 19)

    def test_pilot_update_allows_omitted_password(self):
        self.assertIsNone(PilotUpdate(password=None).password)


class PasswordResetTokenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.Session = make_session(["users", "schools", "staff", "parents", "pilots"])

    def setUp(self):
        self.db: Session = self.Session()
        for model in (User, Staff, Parent, School):
            self.db.query(model).delete()
        self.db.commit()
        self.user = User(
            user_id=1, role="admin", username="admin1",
            password_hash=hash_password("oldpassword"),
        )
        self.db.add(self.user)
        self.db.commit()

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_unknown_identifier_returns_no_token(self):
        self.assertEqual(auth_service.forgot_password_request(self.db, "nobody"), (None, None))

    def test_known_identifier_issues_six_digit_otp(self):
        raw, expires_at = auth_service.forgot_password_request(self.db, "admin1")
        self.assertRegex(raw, r"^\d{6}$")
        self.assertGreater(expires_at, utcnow_naive())

    def test_reset_without_valid_otp_is_rejected(self):
        raw, _ = auth_service.forgot_password_request(self.db, "admin1")
        wrong_otp = "000000" if raw != "000000" else "000001"
        with self.assertRaises(UnauthorizedError):
            auth_service.forgot_password_reset(self.db, "admin1", wrong_otp, "newpassword")

    def test_reset_with_unknown_identifier_is_rejected(self):
        with self.assertRaises(UnauthorizedError):
            auth_service.forgot_password_reset(self.db, "nobody", "000000", "newpassword")

    def test_reset_with_valid_otp_changes_password_and_consumes_token(self):
        raw, _ = auth_service.forgot_password_request(self.db, "admin1")
        auth_service.forgot_password_reset(self.db, "admin1", raw, "newpassword")
        self.user = self.db.query(User).filter(User.user_id == 1).one()
        self.assertTrue(verify_password("newpassword", self.user.password_hash))
        self.assertIsNone(self.user.password_reset_token)
        # A consumed OTP cannot be replayed.
        with self.assertRaises(UnauthorizedError):
            auth_service.forgot_password_reset(self.db, "admin1", raw, "anotherpassword")

    def test_expired_otp_is_rejected(self):
        raw, _ = auth_service.forgot_password_request(self.db, "admin1")
        self.user = self.db.query(User).filter(User.user_id == 1).one()
        self.user.password_reset_token_expires_at = utcnow_naive() - timedelta(minutes=1)
        self.db.commit()
        with self.assertRaises(UnauthorizedError):
            auth_service.forgot_password_reset(self.db, "admin1", raw, "newpassword")

    def test_admin_linked_staff_email_resolves_reset(self):
        # An admin account links straight to a staff record (role "admin"),
        # not a `staff`-role user, so the email lookup must match too.
        self.db.add(Staff(staff_id=11, school_id=1, name="Admin Two", role="Admin", email="boss@school.org"))
        self.db.add(User(
            user_id=2, role="admin", username="admin2",
            password_hash=hash_password("x"), linked_person_id=11,
        ))
        self.db.commit()
        raw, expires_at = auth_service.forgot_password_request(self.db, "boss@school.org")
        self.assertTrue(raw)
        self.assertGreater(expires_at, utcnow_naive())

    def test_admin_email_reset_does_not_cross_person_tables(self):
        # Person ids only mean something within their own table: an admin whose
        # linked_person_id collides with a *parent* row (not a staff row) must
        # not be reset via that parent's email — the admin's staff lookup
        # simply won't match it.
        self.db.add(Parent(parent_id=7, school_id=1, name="Par Seven", phone="1", email="seven@school.org"))
        self.db.add(User(
            user_id=4, role="admin", username="admin4",
            password_hash=hash_password("x"), linked_person_id=7,
        ))
        self.db.commit()
        self.assertEqual(auth_service.forgot_password_request(self.db, "seven@school.org"), (None, None))

    def test_token_issued_for_known_account_is_emailed_out_of_band(self):
        self.db.add(School(
            school_id=9, name="Sunrise High", address="1 Main Rd", pincode="110001",
            city="New Delhi", state="Delhi", primary_contact="9999999999",
            primary_email="office@sunrise.edu",
        ))
        self.db.add(Staff(staff_id=21, school_id=9, name="Admin Five", role="Admin", email="boss@sunrise.edu"))
        self.db.add(User(
            user_id=5, school_id=9, role="admin", username="admin5",
            password_hash=hash_password("x"), linked_person_id=21,
        ))
        self.db.commit()
        with mock.patch("common.email.send_email") as mock_send:
            raw, expires_at = auth_service.forgot_password_request(self.db, "boss@sunrise.edu")
            self.assertTrue(raw)
            self.assertGreater(expires_at, utcnow_naive())
            mock_send.assert_called_once()
            to_addrs, subject, body = mock_send.call_args[0]
            self.assertEqual(to_addrs, ["office@sunrise.edu"])
            self.assertIn("reset", subject.lower())
            self.assertIn(raw, body)

    def test_reset_email_prefers_account_email_over_linked_person_email(self):
        """Recovery must use the address the account actually signs in with.

        Seeded staff rows can retain placeholder/demo addresses while the
        corresponding user row has the real delivery address. Using the
        linked-person email here makes the OTP appear to be sent while it can
        never reach the account owner.
        """
        self.db.add(Staff(
            staff_id=22,
            school_id=1,
            name="Pilot Six",
            role="Pilot",
            email="pilot-six@bh.edu.demo",
        ))
        self.db.add(User(
            user_id=6,
            school_id=1,
            role="pilot",
            username="pilot6",
            email="account-owner@example.com",
            password_hash=hash_password("x"),
            linked_person_id=22,
        ))
        self.db.commit()

        with mock.patch("common.email.send_email") as mock_send:
            raw, _ = auth_service.forgot_password_request(
                self.db, "account-owner@example.com"
            )

        self.assertRegex(raw, r"^\d{6}$")
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], ["account-owner@example.com"])
        auth_service.forgot_password_reset(
            self.db, "account-owner@example.com", raw, "newpassword"
        )
        self.assertTrue(
            verify_password(
                "newpassword",
                self.db.query(User).filter(User.user_id == 6).one().password_hash,
            )
        )

    def test_subadmin_linked_staff_email_resolves_reset(self):
        self.db.add(Staff(
            staff_id=23,
            school_id=1,
            name="Sub-Admin Seven",
            role="Sub-Admin",
            email="subadmin-seven@school.org",
        ))
        self.db.add(User(
            user_id=7,
            school_id=1,
            role="subadmin",
            username="subadmin7",
            password_hash=hash_password("x"),
            linked_person_id=23,
        ))
        self.db.commit()

        with mock.patch("common.email.send_email") as mock_send:
            raw, _ = auth_service.forgot_password_request(
                self.db, "subadmin-seven@school.org"
            )

        self.assertRegex(raw, r"^\d{6}$")
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], ["subadmin-seven@school.org"])
        auth_service.forgot_password_reset(
            self.db, "subadmin-seven@school.org", raw, "newpassword"
        )
        self.assertTrue(
            verify_password(
                "newpassword",
                self.db.query(User).filter(User.user_id == 7).one().password_hash,
            )
        )

    def test_ambiguous_account_email_does_not_issue_or_send_reset(self):
        self.db.add_all([
            User(
                user_id=8,
                role="pilot",
                username="pilot8",
                email="shared@example.com",
                password_hash=hash_password("x"),
            ),
            User(
                user_id=9,
                role="pilot",
                username="pilot9",
                email="shared@example.com",
                password_hash=hash_password("x"),
            ),
        ])
        self.db.commit()

        with mock.patch("common.email.send_email") as mock_send:
            self.assertEqual(
                auth_service.forgot_password_request(self.db, "shared@example.com"),
                (None, None),
            )

        mock_send.assert_not_called()

    def test_ambiguous_linked_person_email_does_not_issue_or_send_reset(self):
        self.db.add_all([
            Staff(
                staff_id=24,
                school_id=1,
                name="Staff Eight",
                role="Staff",
                email="shared-linked@example.com",
            ),
            Staff(
                staff_id=25,
                school_id=1,
                name="Staff Nine",
                role="Staff",
                email="shared-linked@example.com",
            ),
            User(
                user_id=10,
                school_id=1,
                role="staff",
                username="staff8",
                password_hash=hash_password("x"),
                linked_person_id=24,
            ),
            User(
                user_id=11,
                school_id=1,
                role="staff",
                username="staff9",
                password_hash=hash_password("x"),
                linked_person_id=25,
            ),
        ])
        self.db.commit()

        with mock.patch("common.email.send_email") as mock_send:
            self.assertEqual(
                auth_service.forgot_password_request(
                    self.db, "shared-linked@example.com"
                ),
                (None, None),
            )

        mock_send.assert_not_called()

    def test_subadmin_auth_requires_an_active_linked_staff_record(self):
        self.db.add(User(
            user_id=12,
            school_id=1,
            role="subadmin",
            username="subadmin12",
            password_hash=hash_password("x"),
            linked_person_id=999,
        ))
        self.db.commit()

        with self.assertRaises(UnauthorizedError):
            auth_service.authenticate(self.db, "subadmin12", "x")


class BroadcastAuthorizationTests(unittest.TestCase):
    POLICY = comm_repo.ALLOWED_BROADCAST_SCOPES

    def test_scope_policy_restricts_roles(self):
        self.assertEqual(self.POLICY["teacher"], {"school", "class"})
        self.assertEqual(self.POLICY["pilot"], {"school", "route"})
        self.assertEqual(self.POLICY["admin"], {"school", "class", "route", "pilot"})
        # Staff run the front desk and transport desk, so they address every
        # audience an admin can -- but only admins and staff get the full set.
        self.assertEqual(self.POLICY["staff"], {"school", "class", "route", "pilot"})
        self.assertNotIn("pilot", self.POLICY["teacher"])
        self.assertNotIn("class", self.POLICY["pilot"])
        self.assertNotIn("route", self.POLICY["teacher"])

    def test_unlinked_parent_sees_only_school_broadcasts(self):
        Session = make_session(["broadcasts"])
        db: Session = Session()
        now = datetime(2026, 9, 1, 9, 0, 0)
        db.add_all([
            Broadcast(school_id=1, scope="school", role_name="Admin", sender_name="A", message="school", created_at=now),
            Broadcast(school_id=1, class_id=1, scope="class", role_name="Teacher", sender_name="T", message="class", created_at=now),
            Broadcast(school_id=1, route_id=1, scope="route", role_name="Pilot", sender_name="P", message="route", created_at=now),
            Broadcast(school_id=1, scope="pilot", role_name="Admin", sender_name="A", message="pilot", created_at=now),
        ])
        db.commit()
        parent = CurrentUser(user_id=3, role="parent", school_id=1, linked_person_id=None)
        seen = {b.message for b in comm_repo.list_broadcasts(db, 1, parent)}
        self.assertEqual(seen, {"school"})
        db.close()


class BroadcastSenderIdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.Session = make_session(["staff", "pilots"])

    def setUp(self):
        self.db: Session = self.Session()
        for name in ("staff", "pilots"):
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self.db.add_all([
            Staff(staff_id=5, school_id=1, name="V. Joshi", role="Admin"),
            Staff(staff_id=3, school_id=1, name="T. Eacher", role="Teacher",
                   person_type="teacher", phone="1"),
            Staff(staff_id=7, school_id=1, name="P. One", role="Pilot", person_type="pilot", phone="1"),
            Staff(staff_id=8, school_id=1, name="F. Desk", role="Staff", person_type="staff", phone="1"),
            Pilot(pilot_id=1, staff_id=7),
        ])
        self.db.commit()

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_teacher_identity_is_derived(self):
        user = CurrentUser(user_id=2, role="teacher", school_id=1, linked_person_id=3)
        self.assertEqual(comm_repo.resolve_sender_identity(self.db, user), ("Teacher", "T. Eacher"))

    def test_unlinked_teacher_is_rejected(self):
        user = CurrentUser(user_id=2, role="teacher", school_id=1, linked_person_id=None)
        with self.assertRaises(ForbiddenError):
            comm_repo.resolve_sender_identity(self.db, user)

    def test_pilot_identity_is_derived(self):
        user = CurrentUser(user_id=7, role="pilot", school_id=1, linked_person_id=7)
        self.assertEqual(comm_repo.resolve_sender_identity(self.db, user), ("Pilot", "P. One"))

    def test_staff_identity_is_derived(self):
        user = CurrentUser(user_id=8, role="staff", school_id=1, linked_person_id=8)
        self.assertEqual(comm_repo.resolve_sender_identity(self.db, user), ("Staff", "F. Desk"))

    def test_unlinked_staff_is_rejected(self):
        user = CurrentUser(user_id=8, role="staff", school_id=1, linked_person_id=None)
        with self.assertRaises(ForbiddenError):
            comm_repo.resolve_sender_identity(self.db, user)

    def test_admin_identity_uses_staff_record_or_falls_back(self):
        linked = CurrentUser(user_id=9, role="admin", school_id=1, linked_person_id=5)
        self.assertEqual(comm_repo.resolve_sender_identity(self.db, linked), ("Admin", "V. Joshi"))
        unlinked = CurrentUser(user_id=9, role="admin", school_id=1, linked_person_id=None)
        self.assertEqual(comm_repo.resolve_sender_identity(self.db, unlinked), ("Admin", "Admin"))


class ClassSchoolScopingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.Session = make_session(["classes"])

    def setUp(self):
        self.db: Session = self.Session()
        self.db.execute(Base.metadata.tables["classes"].delete())
        self.db.commit()
        self.db.add(SchoolClass(class_id=1, school_id=1, name="Class 1"))
        self.db.add(SchoolClass(class_id=2, school_id=2, name="Class 2"))
        self.db.commit()

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_marks_class_scope_helper(self):
        self.assertTrue(marks_repo.class_in_school(self.db, 1, 1))
        self.assertFalse(marks_repo.class_in_school(self.db, 1, 2))
        self.assertFalse(marks_repo.class_in_school(self.db, 999, 1))

    def test_attendance_class_scope_helper(self):
        self.assertTrue(attendance_repo.class_in_school(self.db, 1, 1))
        self.assertFalse(attendance_repo.class_in_school(self.db, 1, 2))
        self.assertFalse(attendance_repo.class_in_school(self.db, 999, 1))


class ResetThrottlingTests(unittest.TestCase):
    """The anonymous reset endpoints are rate-limited and tokens are never
    re-issued back-to-back for the same identifier, so a caller can't flood
    delivery or keep invalidating a user's legitimate token."""

    @classmethod
    def setUpClass(cls):
        # The router imports its sibling via a bare `import service` /
        # `from schemas import ...`, which collides with the top-level names
        # left behind by other services' routers in this same test run. Save
        # and evict those names so a fresh, auth-only import happens here.
        sys.path.insert(0, "services/auth_service")
        cls._saved = {name: sys.modules.pop(name, None) for name in ("schemas", "service", "router")}
        try:
            import router as auth_router
            cls.router = auth_router
        except Exception:
            for name, mod in cls._saved.items():
                if mod is not None:
                    sys.modules[name] = mod
            raise

    @classmethod
    def tearDownClass(cls):
        for name, mod in cls._saved.items():
            if mod is not None:
                sys.modules[name] = mod
        sys.path.pop(0)

    def setUp(self):
        self.router._attempts.clear()
        self.router._last_issue.clear()

    def test_rate_limiter_allows_limit_then_blocks(self):
        router = self.router
        key = "victim@example.com"
        for _ in range(router._RESET_ATTEMPT_LIMIT):
            self.assertFalse(router._rate_limited(key))
        self.assertTrue(router._rate_limited(key))
        # A different identifier is unaffected.
        self.assertFalse(router._rate_limited("other@example.com"))

    def test_cooldown_blocks_immediate_reissue(self):
        router = self.router
        router._record_issue("cool@example.com")
        self.assertTrue(router._cooldown_active("cool@example.com"))
        self.assertFalse(router._cooldown_active("fresh@example.com"))


class ResetResponseUniformityTests(unittest.TestCase):
    """Forgot-password responses never carry the reset code — it is delivered
    by email out of band — and known vs unknown identifiers get byte-identical
    bodies so the endpoint cannot be used to enumerate accounts."""

    @classmethod
    def setUpClass(cls):
        cls.Session = make_session(["users", "schools", "staff", "parents", "pilots"])
        sys.path.insert(0, "services/auth_service")
        cls._saved = {name: sys.modules.pop(name, None) for name in ("schemas", "service", "router")}
        try:
            import router as auth_router
            cls.router = auth_router
        except Exception:
            for name, mod in cls._saved.items():
                if mod is not None:
                    sys.modules[name] = mod
            raise

    @classmethod
    def tearDownClass(cls):
        for name, mod in cls._saved.items():
            if mod is not None:
                sys.modules[name] = mod
        sys.path.pop(0)

    def setUp(self):
        self.db: Session = self.Session()
        self.db.query(User).delete()
        self.db.query(Staff).delete()
        self.db.query(School).delete()
        self.db.add(School(
            school_id=1, name="Sunrise High", address="1 Main Rd", pincode="110001",
            city="New Delhi", state="Delhi", primary_contact="9999999999",
            primary_email="boss@school.org",
        ))
        self.db.add(User(
            user_id=1, school_id=1, role="admin", username="admin1",
            password_hash=hash_password("x"),
        ))
        self.db.commit()
        self.router._attempts.clear()
        self.router._last_issue.clear()

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    @mock.patch("common.email.send_email")
    def test_known_identifier_emails_token_out_of_band(self, mock_send):
        payload = self.router.ForgotPasswordRequest(identifier="admin1")
        response = self.router.forgot_password(payload, db=self.db)
        self.assertIsNone(response["reset_token"])
        self.assertIsNone(response["reset_expires_at"])
        self.assertIsNone(response["email"])
        self.assertIsNone(response["identifier"])
        mock_send.assert_called_once()
        to_addrs, subject, body = mock_send.call_args[0]
        self.assertEqual(to_addrs, ["boss@school.org"])
        self.assertIn("reset", subject.lower())
        self.assertIn("code", body.lower())

    @mock.patch("common.email.send_email")
    def test_known_and_unknown_responses_are_identical(self, mock_send):
        known_response = self.router.forgot_password(
            self.router.ForgotPasswordRequest(identifier="admin1"), db=self.db,
        )
        self.assertEqual(mock_send.call_count, 1)
        mock_send.reset_mock()
        unknown_response = self.router.forgot_password(
            self.router.ForgotPasswordRequest(identifier="nobody@nowhere.org"), db=self.db,
        )
        self.assertEqual(known_response, unknown_response)
        mock_send.assert_not_called()

    @mock.patch("common.email.send_email")
    def test_response_model_keeps_token_fields_null(self, mock_send):
        response = self.router.forgot_password(
            self.router.ForgotPasswordRequest(identifier="admin1"), db=self.db,
        )
        validated = self.router.ForgotPasswordResponse(**response)
        self.assertIsNone(validated.reset_token)
        self.assertIsNone(validated.reset_expires_at)


class MarksOracleAndMasterTests(unittest.TestCase):
    """Phase 0: uniform unknown-vs-out-of-school responses + master read-only.

    Regression: the marks router used to probe `student_exists` before the
    school/role checks, so unknown ids (404) were distinguishable from
    another school's ids (403). Unknown and out-of-school must now share one
    response per role, and master reads must name their school explicitly.
    """

    TABLES = [
        "classes", "subjects", "students", "parents", "parent_student",
        "teacher_class_subjects", "marks",
    ]

    @classmethod
    def setUpClass(cls):
        cls.Session = make_session(cls.TABLES)
        # Isolated router import: `import repository` inside the router
        # resolves via sys.path, which other service-router tests also use,
        # so evict the shared top-level names around the import and again
        # afterwards to avoid cross-test module poisoning.
        sys.path.insert(0, "services/marks_service")
        try:
            for mod in ("repository", "schemas"):
                sys.modules.pop(mod, None)
            from services.marks_service import router as marks_router
            cls.router = marks_router
        finally:
            sys.path.pop(0)
            for mod in ("repository", "schemas"):
                sys.modules.pop(mod, None)

    def setUp(self):
        self.db: Session = self.Session()
        for name in self.TABLES:
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self.db.add_all([
            SchoolClass(class_id=1, school_id=1, name="8-A"),
            SchoolClass(class_id=9, school_id=2, name="8-A"),
            Subject(subject_id=3, school_id=1, name="Maths"),
            Student(student_id=1, school_id=1, class_id=1, admission_no="A1", name="Riya"),
            Student(student_id=3, school_id=1, class_id=2, admission_no="A3", name="Dev"),
            Student(student_id=9, school_id=2, class_id=9, admission_no="B1", name="Zara"),
            Parent(parent_id=225, school_id=1, name="Mrs Sinha", phone="9000000001"),
            ParentStudent(parent_id=225, student_id=1),
            TeacherClassSubject(staff_id=7, class_id=1, subject_id=3),
            Mark(student_id=1, subject_id=3, term="Term 1", score=80, max_marks=100, result_format="marks",
                             workflow_status="published", assessment_status="present",
                             is_withheld=False),
            Mark(student_id=1, subject_id=3, term="Term 2", score=85, max_marks=100, result_format="marks",
                             workflow_status="published", assessment_status="present",
                             is_withheld=False),
        ])
        self.db.commit()
        self.admin1 = CurrentUser(user_id=11, role="admin", school_id=1, linked_person_id=None)
        self.master = CurrentUser(user_id=1, role="master", school_id=None, linked_person_id=None)
        self.parent225 = CurrentUser(user_id=21, role="parent", school_id=1, linked_person_id=225)
        self.teacher7 = CurrentUser(user_id=31, role="teacher", school_id=1, linked_person_id=7)

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_admin_cannot_distinguish_unknown_from_out_of_school_student(self):
        # Unknown id and another school's id share one response: no oracle.
        for probe in (4242, 9):
            with self.assertRaises(NotFoundError) as ctx:
                self.router.get_student_marks(probe, None, self.db, self.admin1)
            self.assertEqual(str(ctx.exception), "Student not found")

    def test_parent_cannot_distinguish_unknown_from_other_family(self):
        for probe in (4242, 3):
            with self.assertRaises(ForbiddenError) as ctx:
                self.router.get_student_marks(probe, None, self.db, self.parent225)
            self.assertEqual(str(ctx.exception), "You can only view marks for your own children")

    def test_teacher_cannot_distinguish_unknown_from_untaught(self):
        # Student 3 is real and in-school but taught by nobody in this seed.
        for probe in (4242, 3):
            with self.assertRaises(ForbiddenError) as ctx:
                self.router.get_student_marks(probe, None, self.db, self.teacher7)
            self.assertEqual(str(ctx.exception), "You can only view marks for students you teach")

    def test_teacher_upsert_unknown_student_is_forbidden_not_notfound(self):
        from types import SimpleNamespace
        payload = SimpleNamespace(term="Term 1", score=50)
        with self.assertRaises(ForbiddenError):
            self.router.upsert_mark(4242, 3, payload, self.db, self.teacher7)

    def test_admin_upsert_unknown_vs_out_of_school_uniform_notfound(self):
        from types import SimpleNamespace
        payload = SimpleNamespace(term="Term 1", score=50)
        for probe in (4242, 9):
            with self.assertRaises(NotFoundError) as ctx:
                self.router.upsert_mark(probe, 3, payload, self.db, self.admin1)
            self.assertEqual(str(ctx.exception), "Student not found")

    def test_admin_upsert_success_unaffected(self):
        from types import SimpleNamespace
        row = self.router.upsert_mark(
            1, 3, SimpleNamespace(term="Term 1", score=90), self.db, self.admin1
        )
        self.assertEqual(row.score, 90)

    def test_master_student_read_requires_explicit_school(self):
        with self.assertRaises(ForbiddenError) as ctx:
            self.router.get_student_marks(1, None, self.db, self.master)
        self.assertEqual(str(ctx.exception), "Master access requires an explicit school_id")
        rows = self.router.get_student_marks(1, 1, self.db, self.master)
        self.assertEqual(len(rows), 2)
        # Other-school and unknown ids share the uniform 404.
        for probe in (9, 4242):
            with self.assertRaises(NotFoundError):
                self.router.get_student_marks(probe, 1, self.db, self.master)

    def test_master_class_read_requires_explicit_school(self):
        with self.assertRaises(ForbiddenError):
            self.router.get_class_marks(1, None, None, self.db, self.master)
        rows = self.router.get_class_marks(1, None, 1, self.db, self.master)
        self.assertEqual(len(rows), 2)
        with self.assertRaises(NotFoundError):
            self.router.get_class_marks(9, None, 1, self.db, self.master)

    def test_class_term_filter_applies(self):
        t1 = self.router.get_class_marks(1, "Term 1", None, self.db, self.admin1)
        self.assertEqual([m.term for m in t1], ["Term 1"])
        t2 = self.router.get_class_marks(1, "Term 2", None, self.db, self.admin1)
        self.assertEqual([m.term for m in t2], ["Term 2"])
        both = self.router.get_class_marks(1, None, None, self.db, self.admin1)
        self.assertEqual(len(both), 2)


if __name__ == "__main__":
    unittest.main()
