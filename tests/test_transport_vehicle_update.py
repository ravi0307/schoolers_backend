"""
Tests for vehicle updates in transport_service, including soft removal.

The admin UI removes a vehicle by PATCHing ``{is_active: false}``. This
pins the schema + repository behaviour so that request actually deactivates
the vehicle and hides it from the school-scoped vehicle listing.

Also pins the review fixes:
- a vehicle assigned to an active route cannot be deactivated
- an inactive vehicle can be reactivated through the same PATCH endpoint
- creating a vehicle with the number of a removed one revives that record
"""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.exceptions import ConflictError
from common.models import Base, Route, School, Vehicle
from services.transport_service import repository as repo
from services.transport_service.schemas import VehicleUpdate

_ENGINES = []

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
            Vehicle(
                vehicle_id=1,
                school_id=1,
                vehicle_number="BUS-01",
                vehicle_type="Bus",
                registration_number="KA-01-AB-1001",
            ),
            Vehicle(
                vehicle_id=2,
                school_id=1,
                vehicle_number="VAN-01",
                vehicle_type="Van",
                registration_number="KA-01-CD-2001",
            ),
            Vehicle(
                vehicle_id=3,
                school_id=2,
                vehicle_number="BUS-09",
                vehicle_type="Bus",
                registration_number="KA-02-AB-9009",
            ),
        ]
    )
    db.commit()


def tearDownModule():
    for engine in _ENGINES:
        engine.dispose()


class VehicleDeactivateTests(unittest.TestCase):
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

    def test_vehicle_update_accepts_is_active(self):
        payload = VehicleUpdate(is_active=False)
        self.assertEqual(payload.model_dump(exclude_unset=True), {"is_active": False})

    def test_patch_is_active_false_deactivates_vehicle(self):
        vehicle = repo.get_vehicle(self.session, 1, 1)
        updated = repo.update_vehicle(self.session, vehicle, {"is_active": False})
        self.assertFalse(updated.is_active)
        self.assertEqual([v.vehicle_id for v in repo.list_vehicles(self.session, 1)], [2])
        self.assertIsNone(repo.get_vehicle(self.session, 1, 1))

    def test_removing_vehicle_does_not_touch_other_schools(self):
        vehicle = repo.get_vehicle(self.session, 1, 1)
        repo.update_vehicle(self.session, vehicle, {"is_active": False})
        self.assertEqual([v.vehicle_id for v in repo.list_vehicles(self.session, 2)], [3])

    def test_field_update_preserves_active_flag(self):
        vehicle = repo.get_vehicle(self.session, 1, 2)
        updated = repo.update_vehicle(self.session, vehicle, {"vehicle_number": "VAN-02"})
        self.assertEqual(updated.vehicle_number, "VAN-02")
        self.assertTrue(updated.is_active)

    # ------------------------------------------------------------------
    # Review-fix regression tests
    # ------------------------------------------------------------------

    def test_deactivating_vehicle_assigned_to_active_route_is_refused(self):
        """Qodo finding 1: deactivation must not strand an active route."""
        self.session.add(Route(
            route_id=1, school_id=1, name="Route A", vehicle="BUS-01",
            status="Scheduled",
        ))
        self.session.commit()
        vehicle = repo.get_vehicle(self.session, 1, 1)
        with self.assertRaises(ConflictError):
            repo.update_vehicle(self.session, vehicle, {"is_active": False})
        # The vehicle stays active and listed.
        self.assertTrue(self.session.refresh(vehicle) or vehicle.is_active)
        self.assertEqual(
            [v.vehicle_id for v in repo.list_vehicles(self.session, 1)], [1, 2]
        )

    def test_deactivating_unassigned_vehicle_still_works(self):
        """No route references VAN-01, so removal must succeed."""
        vehicle = repo.get_vehicle(self.session, 1, 2)
        updated = repo.update_vehicle(self.session, vehicle, {"is_active": False})
        self.assertFalse(updated.is_active)

    def test_reactivating_removed_vehicle_via_endpoint_path(self):
        """Qodo finding 2: PATCH {is_active: true} must revive the row."""
        vehicle = repo.get_vehicle(self.session, 1, 1)
        repo.update_vehicle(self.session, vehicle, {"is_active": False})
        self.assertIsNone(repo.get_vehicle(self.session, 1, 1))

        revived = repo.get_vehicle_for_update(self.session, 1, 1)
        self.assertIsNotNone(revived)
        updated = repo.update_vehicle(self.session, revived, {"is_active": True})
        self.assertTrue(updated.is_active)
        self.assertEqual(
            [v.vehicle_id for v in repo.list_vehicles(self.session, 1)], [1, 2]
        )

    def test_reactivating_does_not_touch_other_schools(self):
        """School isolation holds for the inactive-row lookup too."""
        vehicle = repo.get_vehicle(self.session, 1, 1)
        repo.update_vehicle(self.session, vehicle, {"is_active": False})
        self.assertIsNone(repo.get_vehicle_for_update(self.session, 2, 1))

    def test_creating_vehicle_with_removed_number_revives_record(self):
        """Qodo finding 3: reuse of a removed vehicle's number must not hit
        the unique constraint with an uncaught database error."""
        vehicle = repo.get_vehicle(self.session, 1, 1)
        repo.update_vehicle(self.session, vehicle, {"is_active": False})

        revived = repo.create_vehicle(self.session, 1, {
            "vehicle_number": "BUS-01",
            "vehicle_type": "Bus",
            "registration_number": "KA-01-AB-1001",
        })
        self.assertEqual(revived.vehicle_id, 1)
        self.assertTrue(revived.is_active)
        self.assertEqual(
            [v.vehicle_id for v in repo.list_vehicles(self.session, 1)], [1, 2]
        )

    def test_creating_vehicle_with_active_number_still_conflicts(self):
        """The revival path must not silently merge two active vehicles."""
        with self.assertRaises(Exception):
            repo.create_vehicle(self.session, 1, {
                "vehicle_number": "BUS-01",
                "vehicle_type": "Bus",
                "registration_number": "KA-01-AB-9999",
            })
