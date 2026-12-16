"""
Tests for vehicle updates in transport_service, including soft removal.

The admin UI removes a vehicle by PATCHing ``{is_active: false}``. This
pins the schema + repository behaviour so that request actually deactivates
the vehicle and hides it from the school-scoped vehicle listing.
"""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from common.models import Base, School, Vehicle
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
