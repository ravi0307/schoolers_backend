"""
Tests for the parent-facing pick/drop status endpoint in transport_service.

Runs against an in-memory SQLite database, executes the router handler
end-to-end (same bare-import convention as the other service tests) and
pins the parent-only role guard via AST.
"""
import ast
import sys
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.dependencies import CurrentUser
from common.exceptions import AppError
from common.models import (
    Base,
    Parent,
    ParentStudent,
    Pilot,
    Route,
    RouteStop,
    RouteStudent,
    School,
    SchoolClass,
    Staff,
    Student,
)

_ENGINES = []

ROOT = Path(__file__).resolve().parent.parent
ROUTER_SOURCE = ROOT / "services" / "transport_service" / "router.py"

TRANSPORT_TABLES = [
    t
    for t in Base.metadata.sorted_tables
    if not any(col.type.__class__.__name__ == "JSONB" for col in t.columns)
]


def seed(db):
    db.add_all(
        [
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
            ),
            School(
                school_id=2,
                name="School Two",
                address="2 Main Rd",
                pincode="560001",
                city="Bengaluru",
                state="KA",
                country="India",
                primary_contact="+9198",
                primary_email="two@example.com",
            ),
            SchoolClass(class_id=5, school_id=1, name="Grade 5"),
            SchoolClass(class_id=6, school_id=2, name="Grade 6"),
            Parent(parent_id=10, school_id=1, name="Mrs. Rao", phone="1"),
            Parent(parent_id=11, school_id=1, name="Mr. Nair", phone="2"),
            Parent(parent_id=20, school_id=2, name="Ms. Cross", phone="3"),
            Student(student_id=101, school_id=1, class_id=5, admission_no="ADM101", name="Aarav Rao"),
            Student(student_id=102, school_id=1, class_id=5, admission_no="ADM102", name="Anika Rao"),
            Student(student_id=103, school_id=1, class_id=5, admission_no="ADM103", name="Rohit Rao", is_active=True),
            Student(student_id=104, school_id=1, class_id=5, admission_no="ADM104", name="Dormant", is_active=False),
            Student(student_id=105, school_id=2, class_id=6, admission_no="ADM105", name="Neha Cross"),
            ParentStudent(parent_id=10, student_id=101, relationship_="Mother"),
            ParentStudent(parent_id=10, student_id=102, relationship_="Mother"),
            ParentStudent(parent_id=10, student_id=103, relationship_="Mother"),
            ParentStudent(parent_id=10, student_id=104, relationship_="Mother"),
            # Cross-school child linked to the same parent.
            ParentStudent(parent_id=10, student_id=105, relationship_="Mother"),
            Staff(staff_id=1, school_id=1, name="Ramesh", role="Driver", person_type="pilot"),
            Staff(staff_id=2, school_id=1, name="Suresh", role="Driver", person_type="pilot"),
            Staff(staff_id=3, school_id=2, name="Dinesh", role="Driver", person_type="pilot"),
            Pilot(pilot_id=1, staff_id=1, route_id=1),
            Pilot(pilot_id=2, staff_id=2, route_id=2),
            Pilot(pilot_id=3, staff_id=3, route_id=3),
            Route(route_id=1, school_id=1, name="Route A", vehicle="KA-01-AB-1234", status="Scheduled"),
            Route(route_id=2, school_id=1, name="Route B", vehicle="KA-02-BB-9999", status="Cancelled", is_active=False),
            Route(route_id=3, school_id=2, name="Route C", vehicle="KA-03-CC-1111", status="Scheduled"),
            # Route A's schedule, in boarding order.
            RouteStop(stop_id=1, route_id=1, name="Koramangala", stop_time="07:45", stop_type="pickup", stop_order=1),
            RouteStop(stop_id=2, route_id=1, name="Koramangala", stop_time="08:30", stop_type="drop", stop_order=1),
            RouteStop(stop_id=3, route_id=1, name="Indiranagar", stop_time="08:00", stop_type="pickup", stop_order=2),
            RouteStop(stop_id=4, route_id=1, name="Indiranagar", stop_time="08:45", stop_type="drop", stop_order=2),
            # Route B has no stops at all, so a child on it would get [].
            RouteStop(stop_id=5, route_id=3, name="Cross Stop", stop_time="06:30", stop_type="pickup", stop_order=1),
            RouteStudent(route_id=1, student_id=101, status="picked"),
            # Rohit is assigned only to the inactive Route B.
            RouteStudent(route_id=2, student_id=103, status="pending"),
            RouteStudent(route_id=3, student_id=105, status="dropped"),
        ]
    )
    db.commit()


def tearDownModule():
    for engine in _ENGINES:
        engine.dispose()


class ParentPickdropRepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        _ENGINES.append(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    def setUp(self):
        Base.metadata.drop_all(self.engine, tables=TRANSPORT_TABLES)
        Base.metadata.create_all(self.engine, tables=TRANSPORT_TABLES)
        self.session = self.Session()
        seed(self.session)

    def tearDown(self):
        self.session.close()

    def _status(self):
        from services.transport_service import repository as repo

        return repo.list_children_pickdrop(self.session, school_id=1, parent_id=10)

    def test_active_child_on_route_gets_route_and_status(self):
        result = {row["student_id"]: row for row in self._status()}
        aarav = result[101]
        self.assertEqual(aarav["route_id"], 1)
        self.assertEqual(aarav["route_name"], "Route A")
        self.assertEqual(aarav["vehicle"], "KA-01-AB-1234")
        self.assertEqual(aarav["driver_name"], "Ramesh")
        self.assertEqual(aarav["status"], "picked")

    def test_pickdrop_payload_carries_stop_name_and_time(self):
        # Without this a parent only sees "Route A / Picked up" and has no way
        # to tell where the bus stops or when.
        aarav = {row["student_id"]: row for row in self._status()}[101]
        stops = aarav["stops"]
        self.assertEqual([s["stop_name"] for s in stops], ["Koramangala", "Indiranagar"])
        first = stops[0]
        self.assertEqual(first["pickup_time"], "07:45")
        self.assertEqual(first["drop_time"], "08:30")
        self.assertEqual(first["pickup_order"], 1)
        second = stops[1]
        self.assertEqual(second["pickup_time"], "08:00")
        self.assertEqual(second["drop_time"], "08:45")

    def test_stops_are_in_boarding_order(self):
        aarav = {row["student_id"]: row for row in self._status()}[101]
        orders = [s["pickup_order"] for s in aarav["stops"]]
        self.assertEqual(orders, sorted(orders))

    def test_unassigned_child_gets_empty_stops_not_another_routes(self):
        anika = {row["student_id"]: row for row in self._status()}[102]
        self.assertEqual(anika["stops"], [])

    def test_stops_are_scoped_to_the_childs_own_route(self):
        # Cross Stop belongs to Route C in the other school; it must not leak
        # into a school 1 parent's payload.
        aarav = {row["student_id"]: row for row in self._status()}[101]
        self.assertNotIn("Cross Stop", [s["stop_name"] for s in aarav["stops"]])
        for stop in aarav["stops"]:
            self.assertEqual(stop["route_id"], 1)

    def test_unassigned_child_is_reported_not_assigned(self):
        result = {row["student_id"]: row for row in self._status()}
        anika = result[102]
        self.assertIsNone(anika["route_id"])
        self.assertIsNone(anika["route_name"])
        self.assertEqual(anika["status"], "not_assigned")

    def test_inactive_route_does_not_count_as_assignment(self):
        result = {row["student_id"]: row for row in self._status()}
        rohit = result[103]
        self.assertEqual(rohit["status"], "not_assigned")
        self.assertIsNone(rohit["route_id"])

    def test_inactive_student_is_omitted(self):
        result = {row["student_id"] for row in self._status()}
        self.assertNotIn(104, result, "inactive children must not be listed")

    def test_cross_school_child_is_omitted(self):
        result = {row["student_id"] for row in self._status()}
        self.assertNotIn(105, result, "children of another school must not leak")

    def test_parent_with_no_children_returns_empty(self):
        from services.transport_service import repository as repo

        self.assertEqual(repo.list_children_pickdrop(self.session, 1, 11), [])

    def test_unknown_parent_returns_empty(self):
        from services.transport_service import repository as repo

        self.assertEqual(repo.list_children_pickdrop(self.session, 1, 999), [])

    def test_other_school_has_no_matching_children(self):
        from services.transport_service import repository as repo

        self.assertEqual(repo.list_children_pickdrop(self.session, 2, 20), [])

    def test_status_change_tracks_the_pilot_update(self):
        from services.transport_service import repository as repo

        repo.update_student_status(self.session, 1, 101, "dropped")
        snapshot = next(r for r in self._status() if r["student_id"] == 101)
        self.assertEqual(snapshot["status"], "dropped")
        repo.update_student_status(self.session, 1, 101, "pending")
        snapshot = next(r for r in self._status() if r["student_id"] == 101)
        self.assertEqual(snapshot["status"], "pending")

    def test_shared_child_is_visible_to_each_parent(self):
        from services.transport_service import repository as repo

        self.session.add(ParentStudent(parent_id=11, student_id=102, relationship_="Father"))
        self.session.commit()
        for parent_id in (10, 11):
            ids = {r["student_id"] for r in repo.list_children_pickdrop(self.session, 1, parent_id)}
            self.assertIn(102, ids, f"shared child missing for parent {parent_id}")

    def test_result_is_ordered_by_student_name(self):
        names = [r["student_name"] for r in self._status()]
        self.assertEqual(names, sorted(names))

    def test_newly_assigned_child_reads_pending(self):
        from services.transport_service import repository as repo

        self.session.add(RouteStudent(route_id=1, student_id=102))
        self.session.commit()
        snapshot = next(r for r in repo.list_children_pickdrop(self.session, 1, 10) if r["student_id"] == 102)
        self.assertEqual(snapshot["status"], "pending")
        self.assertEqual(snapshot["route_name"], "Route A")

    def test_snapshot_rows_validate_against_the_response_schema(self):
        from services.transport_service.schemas import ParentPickDropRead

        for row in self._status():
            model = ParentPickDropRead(**row)
            if row["student_id"] == 101:
                self.assertEqual(model.status, "picked")
                self.assertEqual(model.route_id, 1)
            if row["student_id"] == 102:
                self.assertIsNone(model.route_id)
                self.assertEqual(model.status, "not_assigned")


class RouteStudentStopAssignmentTests(unittest.TestCase):
    """Assigning a student to a route can record their stop point.

    Student 102 (Anika Rao) starts unassigned, route 1 stops 1/2 belong to
    route 1, and stop 5 belongs to route 3.
    """

    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        _ENGINES.append(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    def setUp(self):
        Base.metadata.drop_all(self.engine, tables=TRANSPORT_TABLES)
        Base.metadata.create_all(self.engine, tables=TRANSPORT_TABLES)
        self.session = self.Session()
        seed(self.session)

    def tearDown(self):
        self.session.close()

    def _repo(self):
        from services.transport_service import repository as repo

        return repo

    def test_assign_with_stop_pair_persists_and_returns_ids(self):
        repo = self._repo()
        row = repo.add_student(self.session, 1, 102, pickup_stop_id=1, drop_stop_id=2)
        self.assertEqual((row["pickup_stop_id"], row["drop_stop_id"]), (1, 2))

    def test_assign_without_stops_stays_backward_compatible(self):
        repo = self._repo()
        row = repo.add_student(self.session, 1, 102)
        self.assertIsNone(row["pickup_stop_id"])
        self.assertIsNone(row["drop_stop_id"])

    def test_assign_with_stop_from_another_route_is_rejected(self):
        repo = self._repo()
        with self.assertRaises(AppError):
            repo.add_student(self.session, 1, 102, pickup_stop_id=5)

    def test_assign_with_unknown_stop_is_rejected(self):
        repo = self._repo()
        with self.assertRaises(AppError):
            repo.add_student(self.session, 1, 102, drop_stop_id=9999)

    def test_reassigning_same_route_updates_stop_point(self):
        repo = self._repo()
        repo.add_student(self.session, 1, 102, pickup_stop_id=1, drop_stop_id=2)
        row = repo.add_student(self.session, 1, 102, pickup_stop_id=3, drop_stop_id=4)
        self.assertEqual((row["pickup_stop_id"], row["drop_stop_id"]), (3, 4))

    def test_list_exposes_assigned_stop_ids(self):
        repo = self._repo()
        repo.add_student(self.session, 1, 102, pickup_stop_id=1, drop_stop_id=2)
        rows = {r["student_id"]: r for r in repo.list_route_students(self.session, 1)}
        self.assertEqual((rows[102]["pickup_stop_id"], rows[102]["drop_stop_id"]), (1, 2))


class RouteStudentDisplayFieldsTests(unittest.TestCase):
    """Route-student rows carry photo, class, parent, and stop names.

    Anika (102) is in Grade 5 with parent Mrs. Rao; route 1 stops 1/2 are
    both named Koramangala.
    """

    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        _ENGINES.append(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    def setUp(self):
        Base.metadata.drop_all(self.engine, tables=TRANSPORT_TABLES)
        Base.metadata.create_all(self.engine, tables=TRANSPORT_TABLES)
        self.session = self.Session()
        seed(self.session)

    def tearDown(self):
        self.session.close()

    def _repo(self):
        from services.transport_service import repository as repo

        return repo

    def test_list_enriches_photo_class_parent_and_stop_names(self):
        repo = self._repo()
        student = self.session.query(Student).filter(Student.student_id == 102).first()
        student.photo_url = "/uploads/photo102.jpg"
        self.session.commit()
        repo.add_student(self.session, 1, 102, pickup_stop_id=1, drop_stop_id=2)
        rows = {r["student_id"]: r for r in repo.list_route_students(self.session, 1)}
        row = rows[102]
        self.assertEqual(row["photo_url"], "/uploads/photo102.jpg")
        self.assertEqual(row["class_name"], "Grade 5")
        self.assertEqual(row["parent_name"], "Mrs. Rao")
        self.assertEqual(row["pickup_stop_name"], "Koramangala")
        self.assertEqual(row["drop_stop_name"], "Koramangala")

    def test_missing_relations_stay_none(self):
        repo = self._repo()
        self.session.add(
            Student(student_id=200, school_id=1, class_id=5, admission_no="ADM200", name="No Parent")
        )
        self.session.commit()
        row = repo.add_student(self.session, 1, 200)
        self.assertIsNone(row["photo_url"])
        self.assertIsNone(row["parent_name"])
        self.assertIsNone(row["pickup_stop_name"])
        self.assertIsNone(row["drop_stop_name"])
        self.assertEqual(row["class_name"], "Grade 5")


class ParentPickdropRouterTests(unittest.TestCase):
    """Execute the /routes/mine handler directly (media-test convention)."""

    _saved = None

    @classmethod
    def setUpClass(cls):
        service_dir = str(ROOT / "services" / "transport_service")
        sys.path.insert(0, service_dir)
        cls._saved = {name: sys.modules.pop(name, None) for name in ("router", "schemas", "repository")}
        try:
            import router  # noqa: F401
            cls.router = router
        except Exception:
            for name, mod in cls._saved.items():
                if mod is not None:
                    sys.modules[name] = mod
            raise
        cls.engine = create_engine("sqlite://")
        _ENGINES.append(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    @classmethod
    def tearDownClass(cls):
        for name, mod in cls._saved.items():
            if mod is not None:
                sys.modules[name] = mod
        sys.path.pop(0)

    def setUp(self):
        Base.metadata.drop_all(self.engine, tables=TRANSPORT_TABLES)
        Base.metadata.create_all(self.engine, tables=TRANSPORT_TABLES)
        self.session = self.Session()
        seed(self.session)

    def tearDown(self):
        self.session.close()

    def test_handler_returns_parent_children_status(self):
        user = CurrentUser(user_id=30, role="parent", school_id=1, linked_person_id=10)
        rows = self.router.my_pickdrop_status(db=self.session, school_id=1, current_user=user)
        self.assertEqual(sorted(r["student_id"] for r in rows), [101, 102, 103])
        picked = next(r for r in rows if r["student_id"] == 101)
        self.assertEqual(picked["route_name"], "Route A")
        self.assertEqual(picked["status"], "picked")

    def test_handler_without_linked_parent_returns_empty(self):
        user = CurrentUser(user_id=31, role="parent", school_id=1, linked_person_id=None)
        self.assertEqual(self.router.my_pickdrop_status(db=self.session, school_id=1, current_user=user), [])

    def test_handler_rows_validate_against_the_response_model(self):
        from schemas import ParentPickDropRead

        user = CurrentUser(user_id=30, role="parent", school_id=1, linked_person_id=10)
        rows = self.router.my_pickdrop_status(db=self.session, school_id=1, current_user=user)
        models = [ParentPickDropRead(**row) for row in rows]
        self.assertEqual(sorted(m.student_id for m in models), [101, 102, 103])
        unassigned = next(m for m in models if m.student_id == 102)
        self.assertIsNone(unassigned.route_id)
        self.assertEqual(unassigned.status, "not_assigned")


class ParentPickdropGuardTests(unittest.TestCase):
    def _route_by(self, method, path):
        tree = ast.parse(ROUTER_SOURCE.read_text(encoding="utf-8"))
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

    def _roles_and_scope(self, func):
        roles, school_scope = set(), False
        for node in ast.walk(func):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Depends":
                arg = node.args[0] if node.args else None
                if isinstance(arg, ast.Name) and arg.id == "require_school_scope":
                    school_scope = True
                elif isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name):
                    if arg.func.id == "require_role":
                        roles.add(tuple(a.value for a in arg.args if isinstance(a, ast.Constant)))
        return roles, school_scope

    def test_mine_endpoint_is_parent_only_with_school_scope(self):
        roles, scope = self._roles_and_scope(self._route_by("get", "/mine"))
        self.assertEqual(roles, {("parent",)})
        self.assertTrue(scope)

    def test_mine_returns_parent_snapshot_schema(self):
        src = ROUTER_SOURCE.read_text(encoding="utf-8")
        self.assertIn('@router.get("/mine", response_model=list[ParentPickDropRead])', src)
        self.assertIn("current_user.linked_person_id", src)

    def test_status_update_is_pilot_only(self):
        roles, _scope = self._roles_and_scope(self._route_by("patch", "/{route_id}/students/{student_id}/status"))
        self.assertEqual(roles, {("pilot",)})
        for method in ("post", "delete"):
            with self.assertRaises(AssertionError):
                self._route_by(method, "/mine")

    def test_mine_endpoint_is_a_read_only_view(self):
        func = self._route_by("get", "/mine")
        decorators = []
        for dec in func.decorator_list:
            if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and getattr(dec.func.value, "id", None) == "router":
                decorators.append(dec.func.attr)
        self.assertEqual(decorators, ["get"], "parent snapshots must only be readable")

    def test_gateway_forwards_routes_segment_to_transport_service(self):
        gateway = (ROOT / "gateway" / "main.py").read_text(encoding="utf-8")
        self.assertIn('"routes": "transport"', gateway)


class RouteStudentAssignGuardTests(unittest.TestCase):
    """POST student assignment stays admin-only with an optional stop body."""

    def _route_by(self, method, path):
        tree = ast.parse(ROUTER_SOURCE.read_text(encoding="utf-8"))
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

    def test_assign_endpoint_remains_admin_only(self):
        func = self._route_by("post", "/{route_id}/students/{student_id}")
        self.assertEqual(self._roles_of(func), {("admin",)})

    def test_assign_endpoint_accepts_optional_stop_body(self):
        func = self._route_by("post", "/{route_id}/students/{student_id}")
        by_name = {a.arg: a for a in func.args.args}
        self.assertIn("payload", by_name)
        payload_index = [a.arg for a in func.args.args].index("payload")
        first_defaulted = len(func.args.args) - len(func.args.defaults)
        payload_default = func.args.defaults[payload_index - first_defaulted]
        self.assertIsInstance(payload_default, ast.Constant)
        self.assertIsNone(payload_default.value)
        src = ROUTER_SOURCE.read_text(encoding="utf-8")
        self.assertIn("RouteStudentAssign", src)
        self.assertIn("repo.add_student(db, route_id, student_id, **data)", src)

    def test_assign_schema_carries_optional_stop_ids(self):
        schemas = (ROOT / "services" / "transport_service" / "schemas.py").read_text(encoding="utf-8")
        self.assertIn("class RouteStudentAssign(BaseModel):", schemas)
        self.assertIn("pickup_stop_id: int | None = None", schemas)
        self.assertIn("drop_stop_id: int | None = None", schemas)

    def test_assign_response_exposes_display_fields(self):
        schemas = (ROOT / "services" / "transport_service" / "schemas.py").read_text(encoding="utf-8")
        for field in ("photo_url", "parent_name", "class_name", "pickup_stop_name", "drop_stop_name"):
            self.assertIn(field, schemas)

class RouteJourneyMigrationTests(unittest.TestCase):
    """Standalone deployments apply the feature migrations, not db-migrations.sql.

    Every route_stops column the transport repository reads has to exist after
    ``db-migration-route-journey.sql`` runs; a missing one turns /routes/mine
    into a 500 instead of a schema error at boot.
    """

    def test_journey_migration_retires_stops_idempotently(self):
        sql = (ROOT / "db-migration-route-journey.sql").read_text(encoding="utf-8")
        self.assertRegex(
            sql,
            r"ALTER TABLE IF EXISTS schoolers\.route_stops\s+"
            r"ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT true;",
        )
