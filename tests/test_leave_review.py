"""Admin leave review records a remark together with the decision.

Runs against an in-memory SQLite database following the same convention as
the transport pick/drop tests.
"""
import ast
import unittest
from datetime import date
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.audit import set_current_actor
from common.dependencies import CurrentUser
from common.exceptions import ConflictError, NotFoundError
from common.models import Base, LeaveRequest, School, Staff, User
from services.leave_service.schemas import LeaveRequestReview

ROOT = Path(__file__).resolve().parent.parent
_ENGINES = []

LEAVE_TABLES = [
    t
    for t in Base.metadata.sorted_tables
    if t.name in ("schools", "leave_requests", "users", "staff", "parents")
]


def seed(db):
    db.add(
        School(
            school_id=1,
            name="School One",
            address="1 Main Rd",
            pincode="560001",
            city="Bengaluru",
            state="KA",
            country="India",
            primary_contact="+9199",
            primary_email="one@example.com",
        )
    )
    db.commit()


def add_school(db, school_id: int):
    db.add(
        School(
            school_id=school_id,
            name=f"School {school_id}",
            address=f"{school_id} Main Rd",
            pincode="560001",
            city="Bengaluru",
            state="KA",
            country="India",
            primary_contact="+9199",
            primary_email=f"school{school_id}@example.com",
        )
    )
    db.commit()


def make_request(db, **overrides):
    values = {
        "school_id": 1,
        "requester_type": "Teacher",
        "requester_name": "Ms. Rao",
        "from_date": date(2026, 10, 20),
        "to_date": date(2026, 10, 22),
        "reason": "Family function",
    }
    values.update(overrides)
    row = LeaveRequest(**values)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


class LeaveReviewRepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        _ENGINES.append(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    def setUp(self):
        Base.metadata.drop_all(self.engine, tables=LEAVE_TABLES)
        Base.metadata.create_all(self.engine, tables=LEAVE_TABLES)
        self.session = self.Session()
        seed(self.session)

    def tearDown(self):
        self.session.close()

    def _repo(self):
        from services.leave_service import repository as repo

        return repo

    def _router(self):
        import importlib
        import sys

        service_dir = str(ROOT / "services" / "leave_service")
        if service_dir not in sys.path:
            sys.path.insert(0, service_dir)
        return importlib.import_module("router")

    def _admin(self, school_id: int) -> CurrentUser:
        return CurrentUser(user_id=10, role="admin", school_id=school_id)

    def test_approve_saves_remark_with_decision(self):
        repo = self._repo()
        row = make_request(self.session)
        out = repo.set_status(self.session, row, "Approved", remark="Cover arranged")
        self.assertEqual(out.status, "Approved")
        self.assertEqual(out.review_remark, "Cover arranged")

    def test_reject_saves_remark_with_decision(self):
        repo = self._repo()
        row = make_request(self.session)
        out = repo.set_status(self.session, row, "Rejected", remark="Exams week")
        self.assertEqual(out.status, "Rejected")
        self.assertEqual(out.review_remark, "Exams week")

    def test_own_school_approve_route_saves_remark(self):
        row = make_request(self.session)
        out = self._router().approve(
            row.leave_id,
            payload=LeaveRequestReview(remark="Cover arranged"),
            db=self.session,
            school_id=1,
            current_user=self._admin(1),
        )
        self.assertEqual((out.status, out.review_remark), ("Approved", "Cover arranged"))

    def test_own_school_reject_route_saves_remark(self):
        row = make_request(self.session)
        out = self._router().reject(
            row.leave_id,
            payload=LeaveRequestReview(remark="Exams week"),
            db=self.session,
            school_id=1,
            current_user=self._admin(1),
        )
        self.assertEqual((out.status, out.review_remark), ("Rejected", "Exams week"))

    def test_review_without_remark_leaves_existing_remark_alone(self):
        repo = self._repo()
        row = make_request(self.session)
        row.review_remark = "First note"
        self.session.commit()
        out = repo.set_status(self.session, row, "Approved")
        self.assertEqual(out.status, "Approved")
        self.assertEqual(out.review_remark, "First note")

    def test_cross_school_approve_is_not_found_and_leaves_row_unchanged(self):
        add_school(self.session, 2)
        row = make_request(self.session, school_id=2)

        with self.assertRaises(NotFoundError) as error:
            self._router().approve(
                row.leave_id,
                db=self.session,
                school_id=1,
                current_user=self._admin(1),
            )

        self.assertEqual(error.exception.message, "Leave request not found")
        self.session.refresh(row)
        self.assertEqual((row.status, row.review_remark), ("Pending", None))

    def test_cross_school_reject_is_not_found_and_leaves_row_unchanged(self):
        add_school(self.session, 2)
        row = make_request(self.session, school_id=2)

        with self.assertRaises(NotFoundError):
            self._router().reject(
                row.leave_id,
                payload=LeaveRequestReview(remark="Not ours"),
                db=self.session,
                school_id=1,
                current_user=self._admin(1),
            )

        self.session.refresh(row)
        self.assertEqual((row.status, row.review_remark), ("Pending", None))

    def test_repeated_decision_is_conflict_and_preserves_status_and_remark(self):
        repo = self._repo()
        row = make_request(self.session)
        repo.set_status(self.session, row, "Approved", remark="Cover arranged")

        with self.assertRaises(ConflictError):
            repo.set_status(self.session, row, "Rejected", remark="Changed mind")

        self.session.refresh(row)
        self.assertEqual((row.status, row.review_remark), ("Approved", "Cover arranged"))

    def test_stale_pending_review_cannot_overwrite_a_newer_decision(self):
        repo = self._repo()
        row = make_request(self.session)
        other_session = self.Session()
        try:
            stale = other_session.get(LeaveRequest, row.leave_id)
            repo.set_status(self.session, row, "Approved", remark="First decision")

            with self.assertRaises(ConflictError):
                repo.set_status(other_session, stale, "Rejected", remark="Stale decision")

            self.session.refresh(row)
            self.assertEqual((row.status, row.review_remark), ("Approved", "First decision"))
        finally:
            other_session.close()

    def test_review_updates_audit_columns(self):
        repo = self._repo()
        row = make_request(self.session)
        set_current_actor(42)
        try:
            out = repo.set_status(self.session, row, "Approved")
        finally:
            set_current_actor(None)

        self.assertEqual(out.modified_by, 42)
        self.assertIsNotNone(out.modified_at)

    def test_missing_decision_id_has_same_not_found_boundary(self):
        with self.assertRaises(NotFoundError) as error:
            self._router().approve(
                9999,
                db=self.session,
                school_id=1,
                current_user=self._admin(1),
            )
        self.assertEqual(error.exception.message, "Leave request not found")

    def test_history_lists_expose_saved_remarks(self):
        repo = self._repo()
        row = make_request(self.session)
        repo.set_status(self.session, row, "Approved", remark="Cover arranged")
        rows = {r.leave_id: r for r in repo.list_for_school(self.session, 1)}
        self.assertEqual(rows[row.leave_id].review_remark, "Cover arranged")

    def test_review_exposes_actual_reviewer_name_and_timestamp(self):
        repo = self._repo()
        self.session.add(
            Staff(
                staff_id=501,
                school_id=1,
                name="Meera Nair",
                role="Admin",
                person_type="admin",
            )
        )
        self.session.add(
            User(
                user_id=901,
                school_id=1,
                role="admin",
                username="meera.nair",
                password_hash="x",
                linked_person_id=501,
            )
        )
        self.session.commit()
        row = make_request(self.session)
        set_current_actor(901)
        try:
            out = repo.set_status(self.session, row, "Approved", remark="Cover arranged")
        finally:
            set_current_actor(None)

        self.assertEqual(out.reviewed_by, "Meera Nair")
        self.assertIsNotNone(out.reviewed_at)

        listed = {r.leave_id: r for r in repo.list_for_school(self.session, 1)}
        self.assertEqual(listed[row.leave_id].reviewed_by, "Meera Nair")
        self.assertEqual(listed[row.leave_id].reviewed_at, out.reviewed_at)

    def test_admin_account_without_linked_person_is_labelled_by_role(self):
        repo = self._repo()
        self.session.add(
            User(
                user_id=902,
                school_id=1,
                role="admin",
                username="blue.horizon",
                password_hash="x",
                linked_person_id=None,
            )
        )
        self.session.commit()
        row = make_request(self.session)
        set_current_actor(902)
        try:
            out = repo.set_status(self.session, row, "Rejected", remark="Exams week")
        finally:
            set_current_actor(None)

        # The school admin login has no person row; its username is not a
        # useful approver label, so the drawer shows the role instead.
        self.assertEqual(out.reviewed_by, "School Admin")

    def test_rows_without_an_audit_actor_keep_reviewer_blank(self):
        repo = self._repo()
        row = make_request(self.session, status="Approved", review_remark="Seeded")
        listed = {r.leave_id: r for r in repo.list_for_school(self.session, 1)}
        self.assertIsNone(listed[row.leave_id].reviewed_by)
        self.assertIsNone(listed[row.leave_id].reviewed_at)


class LeaveReviewContractTests(unittest.TestCase):
    def test_review_body_and_remark_field_line_up(self):
        schema = (ROOT / "services" / "leave_service" / "schemas.py").read_text(encoding="utf-8")
        router = (ROOT / "services" / "leave_service" / "router.py").read_text(encoding="utf-8")
        model = (ROOT / "common" / "models.py").read_text(encoding="utf-8")
        migrations = (ROOT / "db-migrations.sql").read_text(encoding="utf-8")
        self.assertIn("class LeaveRequestReview", schema)
        self.assertIn("review_remark", schema)
        self.assertIn("payload: LeaveRequestReview | None = None", router)
        self.assertIn("review_remark = Column(String(500))", model)
        self.assertIn("ADD COLUMN IF NOT EXISTS review_remark VARCHAR(500)", migrations)


class LeaveReviewGuardTests(unittest.TestCase):
    """Decision endpoints stay admin-only with an optional remark body."""

    def _route_by(self, method, path):
        tree = ast.parse((ROOT / "services" / "leave_service" / "router.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and getattr(dec.func.value, "id", None) == "router"
                    ):
                        p = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else None
                        if dec.func.attr == method and p == path:
                            return node
        self.fail(f"route {method} {path} not found")

    def _roles_of(self, func):
        roles = set()
        for node in ast.walk(func):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Depends":
                arg = node.args[0] if node.args else None
                if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name) and arg.func.id == "require_role":
                    roles.add(tuple(a.value for a in arg.args if isinstance(a, ast.Constant)))
        return roles

    def test_approve_and_reject_remain_admin_only(self):
        for path in ("/{leave_id}/approve", "/{leave_id}/reject"):
            with self.subTest(path=path):
                self.assertEqual(self._roles_of(self._route_by("patch", path)), {("admin",)})

    def test_decisions_accept_an_optional_remark_body(self):
        src = (ROOT / "services" / "leave_service" / "router.py").read_text(encoding="utf-8")
        self.assertIn("payload: LeaveRequestReview | None = None", src)
        self.assertIn("remark=payload.remark if payload else None", src)

    def test_decisions_require_school_scope(self):
        router_path = ROOT / "services" / "leave_service" / "router.py"
        src = router_path.read_text(encoding="utf-8")
        # create, admin list, parent/staff own history, upload attachment, approve, reject
        self.assertEqual(src.count("school_id: int = Depends(require_school_scope)"), 6)


def tearDownModule():
    for engine in _ENGINES:
        engine.dispose()
