"""Parent account reuse across student enrolments.

Covers the bug where a parent received an enrolment welcome email without
login credentials when their first child was enrolled, and the related
account-duplication bug where every enrolment minted a fresh parent
identity + login instead of reusing the household's account.

Scenarios:
- first child: account provisioned, email carries the username, a one-time
  temporary password and the application login URL. Provisioning failure
  never produces a credential email.
- additional child, same school: the existing parent account is reused, the
  username/password are untouched, the email explains the existing account
  and points at Forgot Password — no new credentials anywhere. Duplicate
  parent-student links are never created.
- multiple children: one account, every authorised child reachable from one
  login.
- school isolation: matching is school-scoped; a same-phone parent of
  another school is never reused, and parent_id links are rejected across
  schools.
- retries and races: the temp password is never persisted (not even in the
  email outbox), and concurrent enrolments for one household cannot mint a
  second account.

Email sending is mocked (no real SMTP anywhere).
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
PEOPLE_DIR = str(ROOT / "services" / "people_service")
# The people service imports its local modules bare (`import repository as
# repo`); import them exactly the way the gateway/runtime wiring does it —
# then free the shared bare-name cache entries again, because other service
# test modules importlib.import_module("router") with their own service on
# that key (see test_leave_review).
for _name in ("repository", "schemas", "router", "bulk"):
    sys.modules.pop(_name, None)
sys.path.insert(0, PEOPLE_DIR)
import repository as people_repo  # noqa: E402
import schemas as people_schemas  # noqa: E402
import router as people_router  # noqa: E402
for _name in ("repository", "schemas", "router", "bulk"):
    sys.modules.pop(_name, None)
sys.path.remove(PEOPLE_DIR)
StudentCreate = people_schemas.StudentCreate

from common.database import Base  # noqa: E402
from common.dependencies import CurrentUser  # noqa: E402
from common.email import EmailDelivery  # noqa: E402
from common.exceptions import ConflictError, NotFoundError  # noqa: E402
from common.models import Parent, ParentStudent, School, SchoolClass, Student, User  # noqa: E402
from common.security import hash_password, verify_password  # noqa: E402

FIRST_PARENT = {"name": "Rita Sharma", "phone": "9000000001", "email": "rita@schoolone.edu"}
APP_URL = "http://localhost:5173"


def make_session():
    engine = create_engine("sqlite://", future=True)
    tables = [t for t in Base.metadata.sorted_tables if t.name != "website_builder_sites"]
    Base.metadata.create_all(engine, tables=tables)
    return engine, sessionmaker(bind=engine, autoflush=False, future=True)


class ParentEnrollmentBase(unittest.TestCase):
    def setUp(self):
        self.engine, self.Session = make_session()
        self.db = self.Session()
        self.db.add_all([
            School(school_id=1, name="School One", address="1 Main Rd", pincode="560001",
                   city="Bengaluru", state="KA", country="India",
                   primary_contact="+9199", primary_email="one@example.com"),
            School(school_id=2, name="School Two", address="2 Main Rd", pincode="560002",
                   city="Bengaluru", state="KA", country="India",
                   primary_contact="+9198", primary_email="two@example.com"),
            SchoolClass(class_id=1, school_id=1, name="Grade 1", student_count=0),
            SchoolClass(class_id=2, school_id=2, name="Grade 2", student_count=0),
        ])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    # -- helpers -------------------------------------------------------
    def enroll(self, name, parent_data=None, parent_id=None, school_id=1, class_id=1):
        """Drive the router's create_student handler directly."""
        payload = StudentCreate(
            name=name, class_id=class_id,
            admission_no=f"ADM-{name.replace(' ', '')}"[:20],
            parent_id=parent_id,
            **{"parent_name": (parent_data or {}).get("name"),
               "parent_phone": (parent_data or {}).get("phone"),
               "parent_email": (parent_data or {}).get("email"),
               "parent_address": (parent_data or {}).get("address"),
               "parent_emergency_number": (parent_data or {}).get("emergency_number")},
        )
        return people_router.create_student(
            payload=payload, db=self.db, school_id=school_id,
            current_user=CurrentUser(user_id=1, role="admin", school_id=school_id),
        )

    def patch_parent(self, student_response, parent_data, parent_id=None):
        """Drive the PATCH flow's repo handler directly."""
        student = self.db.get(Student, student_response["student_id"])
        return people_repo.update_student_with_changes(
            self.db, student.school_id, student, {}, parent_id, parent_data)

    def parent_by_phone(self, phone, school_id=1):
        return people_repo.match_parent_by_phone(self.db, school_id, {"phone": phone})

    def parent_users(self, parent_id):
        return (self.db.query(User)
                .filter(User.role == "parent", User.linked_person_id == parent_id)
                .all())

    @staticmethod
    def body(mock_send):
        """(subject, text body) of the most recent email."""
        return mock_send.call_args[0][1], mock_send.call_args[0][2]

    def bodies(self, mock_send):
        return [(call.args[1], call.args[2]) for call in mock_send.call_args_list]

    def assert_no_credentials_persisted(self, mock_send, count=1):
        credentialed = [body for _, body in self.bodies(mock_send)
                        if "Temporary password:" in body]
        self.assertEqual(len(credentialed), count)
        # Credential-free emails may use the outbox, but nothing password
        # -bearing may ever be persisted at rest.
        self.assertEqual(
            [row.id for row in self.db.query(EmailDelivery).all()
             if "Temporary password:" in (row.body_text or "")
             or "Temporary password:" in (row.body_html or "")],
            [],
            "the temporary password must never be persisted in the outbox")


@mock.patch("common.email.send_email")
class FirstChildTests(ParentEnrollmentBase):
    """Scenario A — the first child enrolls; the parent gets a usable login."""

    def test_new_parent_provisioned_and_emailed_credentials(self, mock_send):
        response = self.enroll("Aarav Rao", FIRST_PARENT)
        parent = self.parent_by_phone("9000000001")
        self.assertIsNotNone(parent)
        self.assertEqual(response["parent_id"], parent.parent_id)

        users = self.parent_users(parent.parent_id)
        self.assertEqual(len(users), 1)
        user = users[0]
        self.assertTrue(user.is_active)
        self.assertEqual(user.email, "rita@schoolone.edu")

        subject, body = self.body(mock_send)
        self.assertEqual(subject, "School One | Student Enrolled: Aarav Rao")
        self.assertIn(f"Username: {user.username}", body)
        temp_password = body.split("Temporary password: ")[1].splitlines()[0].strip()
        self.assertTrue(verify_password(temp_password, user.password_hash))
        self.assertIn(APP_URL, body, "the email must contain the login URL")
        self.assertNotIn("already have a parent account", body)
        self.assert_no_credentials_persisted(mock_send)

    def test_provisioning_failure_does_not_send_credential_email(self, mock_send):
        # Simulate the concurrent-enrolment race: while this request is
        # matching by phone, the twin request commits the household parent —
        #so this request sees "no match", then loses the unique-index
        # tie-break at insert time.
        def racing_match(db, school_id, data):
            twin = Parent(school_id=school_id, name=data["name"],
                          phone=data["phone"], email=data.get("email"))
            db.add(twin)
            db.commit()
            return None

        with mock.patch.object(people_repo, "match_parent_by_phone", side_effect=racing_match):
            with self.assertRaises(ConflictError):
                self.enroll("Aarav Rao", FIRST_PARENT)
        # Exactly ONE account exists (the twin's); no login was provisioned
        # for a failed creation, and — crucially — no email carrying
        # credentials for an account that failed to be created.
        mock_send.assert_not_called()
        self.assertEqual(self.db.query(User).filter(User.role == "parent").count(), 0)
        self.assertEqual(self.db.query(Parent).count(), 1,
                         "the twin's account wins; no duplicate identity lingers")

    def test_cross_school_parent_id_is_rejected(self, mock_send):
        other = Parent(school_id=2, name="Other Parent", phone="9000000001",
                       email="other@schooltwo.edu")
        self.db.add(other)
        self.db.commit()
        with self.assertRaises(NotFoundError):
            self.enroll("Kid One", parent_id=other.parent_id, school_id=1, class_id=1)
        mock_send.assert_not_called()
        self.assertEqual(self.db.query(ParentStudent).count(), 0)


@mock.patch("common.email.send_email")
class ExistingAccountTests(ParentEnrollmentBase):
    """Scenario B — another child of the same parent, same school."""

    def test_second_child_reuses_account_without_touching_credentials(self, mock_send):
        self.enroll("Aarav Rao", FIRST_PARENT)
        parent, users = None, []
        parent = self.parent_by_phone(FIRST_PARENT["phone"])
        users = self.parent_users(parent.parent_id)
        username, password_hash = users[0].username, users[0].password_hash

        self.enroll("Anika Rao",
                    dict(FIRST_PARENT, email="rita2@schoolone.edu"))

        self.assertEqual(
            self.db.query(Parent).filter(Parent.phone == FIRST_PARENT["phone"]).count(), 1,
            "no duplicate parent identity")
        users_after = self.parent_users(parent.parent_id)
        self.assertEqual(len(users_after), 1, "no second login minted")
        self.assertEqual(users_after[0].username, username, "username unchanged")
        self.assertEqual(users_after[0].password_hash, password_hash, "password untouched")

        subject, body = self.body(mock_send)
        self.assertEqual(subject, "School One | Student Enrolled: Anika Rao")
        self.assertIn("already have a parent account", body)
        self.assertIn("existing username and password", body)
        self.assertIn("Forgot Password", body)
        self.assertIn(APP_URL, body)
        self.assertNotIn("Temporary password", body, "no second set of credentials")
        self.assertNotIn(f"Username: {username}", body)
        self.assertNotIn("Aarav Rao", body, "another child is never disclosed")
        self.assert_no_credentials_persisted(mock_send, count=1)

    def test_email_matching_alone_never_reuses_an_account(self, mock_send):
        # Same email, DIFFERENT phone: identity is the phone the admin
        # verifies at enrolment time — an email-only match would allow
        # someone else's account to be taken over by entering their address.
        self.enroll("Aarav Rao", FIRST_PARENT)
        self.enroll("New Kid", dict(FIRST_PARENT, phone="8000000002"))
        self.assertEqual(self.db.query(Parent).count(), 2)

    def test_phone_formatting_does_not_create_a_second_account(self, mock_send):
        self.enroll("Aarav Rao", FIRST_PARENT)
        self.enroll("Anika Rao", dict(FIRST_PARENT, phone="+91 90000 00001"))
        self.assertEqual(self.db.query(Parent).count(), 1)

    def test_third_child_after_password_change_leaves_password_alone(self, mock_send):
        self.enroll("Aarav Rao", FIRST_PARENT)
        parent = self.parent_by_phone(FIRST_PARENT["phone"])
        self.parent_users(parent.parent_id)[0].password_hash = hash_password("Changed!Password9")
        self.db.commit()

        self.enroll("Rohan Rao", FIRST_PARENT)

        users_after = self.parent_users(parent.parent_id)
        self.assertEqual(len(users_after), 1)
        self.assertTrue(verify_password("Changed!Password9", users_after[0].password_hash))
        _, body = self.body(mock_send)
        self.assertNotIn("Temporary password", body)

    def test_expired_linkage_retry_is_idempotent(self, mock_send):
        self.enroll("Aarav Rao", FIRST_PARENT)
        parent = self.parent_by_phone(FIRST_PARENT["phone"])
        student = (self.db.query(Student)
                   .filter(Student.admission_no == "ADM-AaravRao").one())
        # A retried/repeated linkage request must not duplicate the row.
        people_repo.link_parent_student(self.db, parent.parent_id, student.student_id)
        people_repo.link_parent_student(self.db, parent.parent_id, student.student_id)
        self.assertEqual(
            self.db.query(ParentStudent)
            .filter(ParentStudent.parent_id == parent.parent_id,
                    ParentStudent.student_id == student.student_id)
            .count(), 1)


@mock.patch("common.email.send_email")
class ParentIdLinkTests(ParentEnrollmentBase):
    """Explicit parent_id enrolments — an existing account, never a new one."""

    def test_parent_id_enrolment_sends_existing_account_email(self, mock_send):
        self.enroll("Aarav Rao", FIRST_PARENT)
        parent = self.parent_by_phone(FIRST_PARENT["phone"])

        self.enroll("Anika Rao", parent_id=parent.parent_id)

        subject, body = self.body(mock_send)
        self.assertEqual(subject, "School One | Student Enrolled: Anika Rao")
        self.assertIn("already have a parent account", body)
        self.assertNotIn("Temporary password", body)
        self.assertEqual(len(self.parent_users(parent.parent_id)), 1,
                         "linked enrolments never mint accounts")

    def test_three_children_share_one_account_one_login(self, mock_send):
        self.enroll("Aarav Rao", FIRST_PARENT)
        self.enroll("Anika Rao", FIRST_PARENT)
        self.enroll("Rohan Rao", FIRST_PARENT)

        self.assertEqual(self.db.query(Parent).count(), 1)
        parent = self.parent_by_phone(FIRST_PARENT["phone"])
        self.assertEqual(len(self.parent_users(parent.parent_id)), 1)
        self.assertEqual(len(people_repo.children_of_parent(self.db, parent.parent_id)), 3)


@mock.patch("common.email.send_email")
class PatchEnrollmentTests(ParentEnrollmentBase):
    """The PATCH student flow: adding a parent to a student that had none."""

    def test_first_parent_via_patch_now_emails_credentials(self, mock_send):
        # Regression test for the reported bug: adding the first child's
        # parent (or re-enrolling an existing student) through the
        # student-update flow used to drop the freshly provisioned
        # credentials and send a credential-less record-update mail.
        student = people_repo.create_student(self.db, 1, {
            "name": "Aarav Rao", "class_id": 1, "admission_no": "ADM-A1"})
        self.patch_parent({"student_id": student.student_id}, dict(FIRST_PARENT))

        parent = self.parent_by_phone(FIRST_PARENT["phone"])
        users = self.parent_users(parent.parent_id)
        self.assertEqual(len(users), 1)
        subject, body = self.body(mock_send)
        self.assertEqual(subject, "School One | Student Enrolled: Aarav Rao")
        self.assertIn(f"Username: {users[0].username}", body)
        temp = body.split("Temporary password: ")[1].splitlines()[0].strip()
        self.assertTrue(verify_password(temp, users[0].password_hash))
        self.assertIn(APP_URL, body)
        self.assert_no_credentials_persisted(mock_send)

    def test_patch_reuses_matched_parent_and_never_resets_the_password(self, mock_send):
        # The parent account (with its password) already exists because a
        # sibling is enrolled; a PATCH adding a new child must reuse it.
        sibling = people_repo.create_student(self.db, 1, {
            "name": "Aarav Rao", "class_id": 1, "admission_no": "ADM-S1"})
        existing_parent = Parent(school_id=1, name="Rita Sharma", phone="9000000001",
                                 email="rita@schoolone.edu")
        self.db.add(existing_parent)
        self.db.flush()
        self.db.add(ParentStudent(parent_id=existing_parent.parent_id,
                                  student_id=sibling.student_id))
        self.db.add(User(school_id=1, role="parent", username="rita.sharma",
                         password_hash=hash_password("Existing!Pass1"),
                         email="rita@schoolone.edu",
                         linked_person_id=existing_parent.parent_id))
        self.db.commit()

        student = people_repo.create_student(self.db, 1, {
            "name": "Rohan Rao", "class_id": 1, "admission_no": "ADM-R1"})
        self.patch_parent({"student_id": student.student_id}, dict(FIRST_PARENT))

        parent = self.parent_by_phone(FIRST_PARENT["phone"])
        self.assertEqual(parent.parent_id, existing_parent.parent_id, "account reused")
        users = self.parent_users(parent.parent_id)
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0].username, "rita.sharma")
        self.assertTrue(verify_password("Existing!Pass1", users[0].password_hash))
        _, body = self.body(mock_send)
        self.assertIn("already have a parent account", body)
        self.assertNotIn("Temporary password", body)

    def test_patch_on_already_linked_student_keeps_record_update_email(self, mock_send):
        student_response = self.enroll("Aarav Rao", FIRST_PARENT)
        self.patch_parent(student_response, dict(FIRST_PARENT, name="Rita S. Sharma"))

        subject, body = self.body(mock_send)
        self.assertIn("record updated", subject.lower())
        self.assertNotIn("Temporary password", body)
        self.assertNotIn("already have a parent account", body)


@mock.patch("common.email.send_email")
class SchoolIsolationTests(ParentEnrollmentBase):
    """Identity is (parent, school) — never global."""

    def test_same_phone_in_another_school_gets_its_own_account(self, mock_send):
        self.enroll("Aarav Rao", FIRST_PARENT, school_id=1, class_id=1)
        self.enroll("Rhea Nair", FIRST_PARENT, school_id=2, class_id=2)

        one = self.parent_by_phone(FIRST_PARENT["phone"], school_id=1)
        two = self.parent_by_phone(FIRST_PARENT["phone"], school_id=2)
        self.assertIsNotNone(one)
        self.assertIsNotNone(two)
        self.assertNotEqual(one.parent_id, two.parent_id)
        self.assertEqual(len(self.parent_users(one.parent_id)), 1)
        self.assertEqual(len(self.parent_users(two.parent_id)), 1)
        subject, _ = self.body(mock_send)
        self.assertEqual(subject, "School Two | Student Enrolled: Rhea Nair")


if __name__ == "__main__":
    unittest.main()
