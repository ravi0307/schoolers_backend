import importlib.util
import sys
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from fastapi import FastAPI
from fastapi.testclient import TestClient

from common.dependencies import CurrentUser, get_current_user
from common.exceptions import ConflictError
from common.database import get_db
from common.exception_handlers import register_exception_handlers
from common.models import (
    Base, BillingAuditLog, BillingInvoice, BillingInvoiceSequence, BillingPayment,
    BillingSupplierConfig, School, SchoolBillingConfig, Student,
)

SERVICE_DIR = Path(__file__).resolve().parents[1] / "services" / "billing_service"

# Sibling modules inside the service import each other by bare name
# (`schemas`, `repository`, `router`), which collide with other services'
# modules of the same name during a full test run. Load this service's
# modules under unique test-only names with the service directory temporarily
# on sys.path, then restore global import state so test discovery cannot leak
# them into another service's tests.
_LOAD_ORDER = ("schemas", "repository", "router")
_saved_service_modules = {name: sys.modules.pop(name, None) for name in _LOAD_ORDER}
sys.path.insert(0, str(SERVICE_DIR))
try:
    _loaded = {}
    for _name in _LOAD_ORDER:
        _spec = importlib.util.spec_from_file_location(
            f"billing_service_test_{_name}", SERVICE_DIR / f"{_name}.py"
        )
        _module = importlib.util.module_from_spec(_spec)
        sys.modules[f"billing_service_test_{_name}"] = _module
        # Siblings import each other by bare name while this service loads.
        sys.modules[_name] = _module
        _spec.loader.exec_module(_module)
        _loaded[_name] = _module
    billing = _loaded["repository"]
    billing_router = _loaded["router"].router
    BillingConfigWrite = _loaded["schemas"].BillingConfigWrite
    InvoiceCreate = _loaded["schemas"].InvoiceCreate
    InvoiceQuery = _loaded["schemas"].InvoiceQuery
    PaymentCreate = _loaded["schemas"].PaymentCreate
finally:
    sys.path.remove(str(SERVICE_DIR))
    for _name in _LOAD_ORDER:
        sys.modules.pop(_name, None)
        if _saved_service_modules[_name] is not None:
            sys.modules[_name] = _saved_service_modules[_name]


TABLES = ["schools", "students", "school_billing_configs", "billing_supplier_config",
          "billing_invoice_sequences", "billing_invoices", "billing_payments", "billing_audit_logs"]


class BillingServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        Base.metadata.create_all(cls.engine, tables=[Base.metadata.tables[name] for name in TABLES])
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    def setUp(self):
        self.db = self.Session()
        for name in reversed(TABLES):
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self.master = CurrentUser(user_id=7, role="master", school_id=None)
        self.submaster = CurrentUser(user_id=8, role="submaster", school_id=None)
        self.school = School(school_id=1, name="Blue Horizon", address="12 School Road", pincode="560001",
            city="Bengaluru", state="Karnataka", country="India", primary_contact="9999999999",
            primary_email="school@example.test", status="Active", is_active=True, created_by_user_id=8)
        self.other_school = School(school_id=2, name="Other School", address="Other Road", pincode="110001",
            city="Delhi", state="Delhi", country="India", primary_contact="8888888888",
            primary_email="other@example.test", status="Active", is_active=True, created_by_user_id=9)
        self.db.add_all([self.school, self.other_school])
        self.db.add(BillingSupplierConfig(config_id=1, supplier_name="Schoolers Pvt Ltd", supplier_address="Registered Office",
            supplier_state="Karnataka", supplier_state_code="29", default_gst_rate=Decimal("18.00")))
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def add_students(self, count, active=True):
        offset = self.db.query(Student).count()
        self.db.add_all([Student(school_id=1, class_id=1, admission_no=f"S{n + offset}", name=f"Student {n + offset}", is_active=active)
                         for n in range(count)])
        self.db.commit()

    def test_student_charge_minimum_and_rates(self):
        zero = billing._calculation(self.db, self.school, date(2027, 1, 1), require_effective=False)
        self.assertEqual(zero["student_count"], 0)
        self.assertEqual(zero["monthly_charge"], Decimal("1000.00"))
        self.add_students(50)
        values = billing._calculation(self.db, self.school, date(2027, 1, 1), require_effective=False)
        self.assertEqual(values["student_charge"], Decimal("500.00"))
        self.assertEqual(values["monthly_charge"], Decimal("1000.00"))
        self.add_students(50)
        values = billing._calculation(self.db, self.school, date(2027, 1, 1), require_effective=False,
            overrides={"per_student_monthly_rate": Decimal("15.00")})
        self.assertEqual(values["student_count"], 100)
        self.assertEqual(values["monthly_charge"], Decimal("1500.00"))

    def test_quarter_and_year_calculations_with_tax_split(self):
        self.add_students(200)
        quarter = billing._calculation(self.db, self.school, date(2027, 1, 1), False,
            {"billing_cycle": "quarterly", "billing_months": 3, "per_student_monthly_rate": Decimal("20.00")})
        self.assertEqual(quarter["taxable"], Decimal("12000.00"))
        self.assertEqual(quarter["cgst_amount"] + quarter["sgst_amount"], Decimal("2160.00"))
        self.assertEqual(quarter["gst_type"], "intra")
        self.school.state = "Delhi"
        annual = billing._calculation(self.db, self.school, date(2027, 1, 1), False,
            {"billing_cycle": "yearly", "billing_months": 12, "per_student_monthly_rate": Decimal("20.00")})
        self.assertEqual(annual["taxable"], Decimal("48000.00"))
        self.assertEqual(annual["igst_amount"], Decimal("8640.00"))
        self.assertEqual(annual["total_amount"], Decimal("56640.00"))

    def test_submaster_cannot_read_unassigned_school(self):
        self.assertEqual([s["school_id"] for s in billing.list_schools(self.db, self.submaster)], [1])
        with self.assertRaises(Exception):
            billing.config_for(self.db, self.submaster, 2)

    def test_invoice_snapshots_numbering_duplicate_period_and_payments(self):
        self.add_students(100)
        billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="monthly", billing_months=1, per_student_monthly_rate="15.00", gst_rate=None))
        period = billing.today().replace(day=1)
        # Saved configuration becomes effective next month.
        period = date(period.year + (period.month == 12), period.month % 12 + 1, 1)
        due = period + timedelta(days=20)
        invoice = billing.generate_invoice(self.db, self.master,
            InvoiceCreate(school_id=1, period_start=period, due_date=due))
        self.assertEqual(invoice["invoice_number"], f"SCH/{billing.fy_for(period)}/000001")
        self.assertEqual(invoice["total_amount"], Decimal("1770.00"))
        search = billing.list_invoices(self.db, self.master, InvoiceQuery(search="Blue Horizon"))
        self.assertEqual(search["total"], 1)
        pdf = billing.invoice_pdf(self.db, self.master, billing.get_invoice(self.db, self.master, invoice["invoice_id"]))
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.school.name = "Renamed School"
        self.db.commit()
        stored = billing.get_invoice(self.db, self.master, invoice["invoice_id"])
        self.assertEqual(billing.invoice_read(self.db, self.master, stored)["school_name"], "Blue Horizon")
        with self.assertRaises(ConflictError):
            billing.generate_invoice(self.db, self.master,
                InvoiceCreate(school_id=1, period_start=period, due_date=due))
        billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="quarterly", billing_months=3, per_student_monthly_rate="15.00", gst_rate=None))
        with self.assertRaises(ConflictError):
            billing.generate_invoice(self.db, self.master,
                InvoiceCreate(school_id=1, period_start=period, due_date=due))
        half = billing.add_payment(self.db, self.master, invoice["invoice_id"], PaymentCreate(
            amount="500.00", payment_date=billing.today(), payment_reference="TX-1"))
        self.assertEqual(half["items"][0]["amount"], Decimal("500.00"))
        with self.assertRaises(ConflictError):
            billing.add_payment(self.db, self.master, invoice["invoice_id"], PaymentCreate(
                amount="500.00", payment_date=billing.today(), payment_reference="TX-1"))
        full = billing.add_payment(self.db, self.master, invoice["invoice_id"], PaymentCreate(
            amount="1270.00", payment_date=billing.today(), payment_reference="TX-2"))
        self.assertEqual(len(full["items"]), 2)
        self.assertEqual(billing.invoice_read(self.db, self.master, stored)["payment_status"], "paid")

    def test_config_enforces_fixed_floor_and_invalid_cycle_pair(self):
        with self.assertRaises(Exception):
            BillingConfigWrite(billing_cycle="monthly", billing_months=3, per_student_monthly_rate="9.99")

    def test_non_privileged_direct_api_request_is_forbidden(self):
        app = FastAPI()
        register_exception_handlers(app)
        app.include_router(billing_router, prefix="/api/v1")

        def current_user():
            return CurrentUser(user_id=11, role="teacher", school_id=1)

        def session():
            yield self.db

        app.dependency_overrides[get_current_user] = current_user
        app.dependency_overrides[get_db] = session
        response = TestClient(app).get("/api/v1/billing/schools")
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
