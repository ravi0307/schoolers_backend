import importlib.util
import sys
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event, inspect as sqlalchemy_inspect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

import common.email as billing_helpers
from common.dependencies import CurrentUser, get_current_user
from common.exceptions import AppError, ConflictError, NotFoundError
from common.database import get_db
from common.exception_handlers import register_exception_handlers
from common.models import (
    Base, BillingAuditLog, BillingInvoice, BillingInvoiceSequence, BillingPayment, EmailDelivery,
    BillingSupplierConfig, School, SchoolBillingConfig, Student, User,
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
    PreviewRequest = _loaded["schemas"].PreviewRequest
    SupplierConfigWrite = _loaded["schemas"].SupplierConfigWrite
finally:
    sys.path.remove(str(SERVICE_DIR))
    for _name in _LOAD_ORDER:
        sys.modules.pop(_name, None)
        if _saved_service_modules[_name] is not None:
            sys.modules[_name] = _saved_service_modules[_name]


TABLES = ["users", "schools", "students", "school_billing_configs", "billing_supplier_config",
          "billing_invoice_sequences", "billing_invoices", "billing_payments", "billing_audit_logs",
          "email_deliveries"]


class BillingServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # StaticPool keeps the in-memory database on one connection so requests
        # served on the TestClient's worker thread see the same tables.
        cls.engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                                   poolclass=StaticPool)
        Base.metadata.create_all(cls.engine, tables=[Base.metadata.tables[name] for name in TABLES])
        cls.Session = sessionmaker(bind=cls.engine, autoflush=False, future=True)

    def setUp(self):
        self.db = self.Session()
        for name in reversed(TABLES):
            self.db.execute(Base.metadata.tables[name].delete())
        self.db.commit()
        self.master = CurrentUser(user_id=7, role="master", school_id=None)
        self.submaster = CurrentUser(user_id=8, role="submaster", school_id=None)
        self.db.add_all([
            User(user_id=7, role="master", username="master", password_hash="x", is_active=True),
            User(user_id=8, role="submaster", username="submaster", password_hash="x", is_active=True),
            User(user_id=9, role="submaster", username="other.submaster", password_hash="x", is_active=True),
        ])
        self.school = School(school_id=1, name="Blue Horizon", address="12 School Road", pincode="560001",
            city="Bengaluru", state="Karnataka", country="India", primary_contact="9999999999",
            primary_email="school@example.test", status="Active", is_active=True,
            created_by_user_id=8, billing_owner_user_id=8)
        self.other_school = School(school_id=2, name="Other School", address="Other Road", pincode="110001",
            city="Delhi", state="Delhi", country="India", primary_contact="8888888888",
            primary_email="other@example.test", status="Active", is_active=True,
            created_by_user_id=9, billing_owner_user_id=9)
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

    def add_config(self, school_id, effective_from, rate, cycle="monthly", months=1, enabled=True):
        row = SchoolBillingConfig(
            school_id=school_id, effective_from=effective_from,
            billing_cycle=cycle, billing_months=months,
            per_student_monthly_rate=Decimal(rate),
            minimum_monthly_charge=Decimal("1000.00"), gst_rate=None, is_enabled=enabled,
        )
        self.db.add(row)
        self.db.commit()
        return row

    def seed_invoices(self, count=40):
        """Insert invoices directly so filtering/paging can be tested at scale.

        Every fourth invoice is fully paid, every fourth is past due with no
        payment, and the rest are unpaid with a future due date. Cycles rotate
        independently of the payment bucket so both filters can be checked.
        """
        cycle_months = {"monthly": 1, "quarterly": 3, "yearly": 12}
        invoices = []
        for index in range(count):
            period = billing.add_months(date(2026, 1, 1), index)
            cycle = ("monthly", "quarterly", "yearly")[index % 3]
            months = cycle_months[cycle]
            bucket = index % 4
            total = Decimal("1000.00") + index
            invoice = BillingInvoice(
                invoice_number=f"SCH/2026-27/{index + 1:06d}", school_id=1,
                invoice_date=period,
                due_date=date(2020, 1, 1) if bucket == 1 else date(2099, 12, 31),
                period_start=period,
                period_end=billing.add_months(period, months) - timedelta(days=1),
                billing_cycle=cycle, billing_months=months,
                student_count_snapshot=0, per_student_rate_snapshot=Decimal("10.00"),
                student_charge_snapshot=Decimal("0.00"),
                minimum_monthly_charge_snapshot=Decimal("1000.00"),
                monthly_charge_snapshot=Decimal("1000.00"),
                taxable_amount=total, gst_rate_snapshot=Decimal("0.00"), gst_type="intra",
                total_gst=Decimal("0.00"), total_amount=total,
                school_snapshot={"name": "Blue Horizon", "gstin": "29ABCDE1234F1Z5"},
                supplier_snapshot={"name": "Schoolers Pvt Ltd"},
            )
            invoices.append((invoice, bucket))
        self.db.add_all([invoice for invoice, _ in invoices])
        self.db.commit()
        self.db.add_all([
            BillingPayment(invoice_id=invoice.invoice_id, amount=invoice.total_amount,
                           payment_date=invoice.invoice_date,
                           payment_reference=f"TX-{invoice.invoice_id}")
            for invoice, bucket in invoices if bucket == 0
        ])
        self.db.commit()
        return [invoice for invoice, _ in invoices]

    def client_for(self, user):
        app = FastAPI()
        register_exception_handlers(app)
        app.include_router(billing_router, prefix="/api/v1")

        def current_user():
            return user

        def session():
            yield self.db

        app.dependency_overrides[get_current_user] = current_user
        app.dependency_overrides[get_db] = session
        return TestClient(app)

    def privileged_client(self):
        return self.client_for(self.master)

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

    def test_school_billing_list_includes_active_student_and_monthly_estimate(self):
        self.add_students(100)
        self.add_students(3, active=False)
        self.add_config(1, billing.today().replace(day=1), "15.00")

        school = next(row for row in billing.list_schools(self.db, self.master)
                      if row["school_id"] == 1)

        self.assertEqual(school["student_count"], 100)
        self.assertEqual(school["per_student_monthly_rate"], Decimal("15.00"))
        self.assertEqual(school["estimated_monthly_charge"], Decimal("1500.00"))
        self.assertEqual(school["minimum_monthly_charge"], Decimal("1000.00"))
        default_school = next(row for row in billing.list_schools(self.db, self.master)
                             if row["school_id"] == 2)
        self.assertEqual(default_school["student_count"], 0)
        self.assertEqual(default_school["per_student_monthly_rate"], Decimal("10.00"))
        self.assertEqual(default_school["estimated_monthly_charge"], Decimal("1000.00"))
        self.assertIsNone(school["estimate_unavailable_reason"])

    def test_school_estimate_uses_invoice_floor_not_legacy_configured_minimum(self):
        self.add_students(1)
        config = self.add_config(1, billing.today().replace(day=1), "10.00")
        config.minimum_monthly_charge = Decimal("5000.00")
        self.db.commit()

        school = next(row for row in billing.list_schools(self.db, self.master)
                      if row["school_id"] == 1)
        preview = billing._calculation(
            self.db, self.school, billing.today().replace(day=1), require_effective=False
        )

        self.assertEqual(school["minimum_monthly_charge"], preview["minimum"])
        self.assertEqual(school["estimated_monthly_charge"], preview["monthly_charge"])

    def test_school_estimate_is_unavailable_when_amount_exceeds_invoice_snapshot_limit(self):
        self.add_students(2)
        self.add_config(1, billing.today().replace(day=1), "9999999999.99")

        school = next(row for row in billing.list_schools(self.db, self.master)
                      if row["school_id"] == 1)

        self.assertIsNone(school["estimated_monthly_charge"])
        self.assertIn("supported invoice amount range", school["estimate_unavailable_reason"])

    def test_student_school_index_exists_for_correlated_billing_counts(self):
        index_names = {index["name"] for index in sqlalchemy_inspect(self.engine).get_indexes("students")}

        self.assertIn("idx_students_school", index_names)

    def test_school_payment_history_is_scoped_to_the_authorized_school(self):
        invoices = self.seed_invoices(count=5)

        client = self.client_for(self.submaster)
        response = client.get("/api/v1/billing/schools/1/payments?page=1&page_size=1")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["school_id"], 1)
        self.assertEqual(len(response.json()["items"]), 1)
        self.assertEqual(response.json()["total"], 2)
        self.assertEqual(response.json()["page"], 1)
        self.assertEqual(response.json()["page_size"], 1)
        # The newest receipt is from the latest paid invoice; the next page
        # returns the remaining receipt in deterministic reverse chronology.
        self.assertEqual(response.json()["items"][0]["invoice_id"], invoices[4].invoice_id)
        self.assertEqual(response.json()["items"][0]["invoice_number"], invoices[4].invoice_number)
        page_two = client.get("/api/v1/billing/schools/1/payments?page=2&page_size=1")
        self.assertEqual(page_two.status_code, 200)
        self.assertEqual(page_two.json()["items"][0]["invoice_id"], invoices[0].invoice_id)
        self.assertEqual(client.get("/api/v1/billing/schools/1/payments?page=0").status_code, 422)
        self.assertEqual(client.get("/api/v1/billing/schools/1/payments?page_size=101").status_code, 422)
        self.assertEqual(client.get("/api/v1/billing/schools/2/payments").status_code, 404)

        ordinary_out_of_range = client.get("/api/v1/billing/schools/1/payments?page=3&page_size=1")
        self.assertEqual(ordinary_out_of_range.status_code, 200)
        self.assertEqual(ordinary_out_of_range.json()["items"], [])
        self.assertEqual(ordinary_out_of_range.json()["total"], 2)

        empty_ledger = client.get("/api/v1/billing/schools/1/payments?page=999999999999999999999&page_size=100")
        self.assertEqual(empty_ledger.status_code, 200)
        self.assertEqual(empty_ledger.json()["items"], [])
        self.assertEqual(empty_ledger.json()["total"], 2)
        self.assertEqual(empty_ledger.json()["page"], 999999999999999999999)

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

    def test_invoice_generation_dispatches_email_to_school_primary_contact(self):
        period = billing.today().replace(day=1)
        with patch("common.email.send_email") as send_email:
            invoice = billing.generate_invoice(self.db, self.master, InvoiceCreate(
                school_id=1, period_start=period, due_date=period + timedelta(days=20)))

        send_email.assert_not_called()
        delivery = self.db.query(EmailDelivery).filter_by(
            idempotency_key=f"billing-invoice:{invoice['invoice_id']}"
        ).one()
        self.assertEqual(delivery.state, "Pending")
        self.assertEqual(delivery.recipients, "school@example.test")
        self.assertIn(invoice["invoice_number"], delivery.body_text)
        self.assertIn(str(invoice["total_amount"]), delivery.body_text)
        self.assertIn("contact your Schoolers billing administrator", delivery.body_text)

    def test_failed_worker_delivery_keeps_invoice_and_retryable_outbox_row(self):
        period = billing.today().replace(day=1)
        invoice = billing.generate_invoice(self.db, self.master, InvoiceCreate(
            school_id=1, period_start=period, due_date=period + timedelta(days=20)))

        with patch("common.email.send_email", side_effect=RuntimeError("SMTP unavailable")):
            self.assertTrue(billing_helpers.deliver_one_billing_email(self.db))

        self.assertIsNotNone(self.db.query(BillingInvoice).filter_by(
            invoice_id=invoice["invoice_id"]).one_or_none())
        delivery = self.db.query(EmailDelivery).filter_by(
            idempotency_key=f"billing-invoice:{invoice['invoice_id']}"
        ).one()
        self.assertEqual(delivery.state, "Failed")
        self.assertEqual(delivery.attempts, 1)

        # The independent sender can recover the same failed row after its
        # retry delay without generating a second invoice or queue entry.
        delivery.updated_at = datetime(2026, 12, 15, 8, 0, 0)
        self.db.commit()
        with patch("common.email.send_email") as recovered_send:
            self.assertTrue(billing_helpers.deliver_one_billing_email(
                self.db, now=datetime(2026, 12, 15, 12, 0, 0)))
        recovered_send.assert_called_once()
        self.assertEqual(delivery.state, "Sent")
        self.assertEqual(self.db.query(EmailDelivery).count(), 1)

    def test_invoice_email_claim_is_exclusive_across_worker_sessions(self):
        period = billing.today().replace(day=1)
        invoice = billing.generate_invoice(self.db, self.master, InvoiceCreate(
            school_id=1, period_start=period, due_date=period + timedelta(days=20)))
        delivery_key = f"billing-invoice:{invoice['invoice_id']}"
        second_db = self.Session()
        try:
            first_claim = billing_helpers.claim_next_billing_email(self.db)
            second_claim = billing_helpers.claim_next_billing_email(second_db)
        finally:
            second_db.close()

        self.assertEqual(first_claim["delivery_id"],
                         self.db.query(EmailDelivery).filter_by(idempotency_key=delivery_key).one().delivery_id)
        self.assertIsNone(second_claim)
        delivery = self.db.query(EmailDelivery).filter_by(idempotency_key=delivery_key).one()
        self.assertEqual(delivery.state, "Sending")
        self.assertEqual(delivery.attempts, 1)

    def test_invoice_and_email_intent_roll_back_together_if_enqueue_fails(self):
        period = billing.today().replace(day=1)
        with patch.object(billing, "enqueue_billing_invoice_email",
                          side_effect=RuntimeError("outbox unavailable")):
            with self.assertRaisesRegex(RuntimeError, "outbox unavailable"):
                billing.generate_invoice(self.db, self.master, InvoiceCreate(
                    school_id=1, period_start=period,
                    due_date=period + timedelta(days=20)))
        self.db.rollback()

        self.assertEqual(self.db.query(BillingInvoice).count(), 0)
        self.assertEqual(self.db.query(EmailDelivery).count(), 0)

    def test_billing_rollout_migration_installs_the_invoice_email_outbox(self):
        migration = Path(__file__).resolve().parents[1] / "db-migration-billing.sql"
        sql = migration.read_text().lower()

        self.assertIn("create table if not exists schoolers.email_deliveries", sql)
        self.assertIn("email_deliveries_state_check", sql)
        self.assertIn("'sending'", sql)
        self.assertIn("email_deliveries_state_updated_idx", sql)

    def test_invoice_email_is_skipped_without_school_primary_email(self):
        self.school.primary_email = ""
        self.db.commit()
        period = billing.today().replace(day=1)

        invoice = billing.generate_invoice(self.db, self.master, InvoiceCreate(
            school_id=1, period_start=period, due_date=period + timedelta(days=20)))

        self.assertIsNotNone(invoice["invoice_id"])
        self.assertEqual(self.db.query(EmailDelivery).count(), 0)

    def test_config_enforces_fixed_floor_and_invalid_cycle_pair(self):
        with self.assertRaises(Exception):
            BillingConfigWrite(billing_cycle="monthly", billing_months=3, per_student_monthly_rate="9.99")

    def test_config_change_is_scheduled_and_keeps_the_current_rate(self):
        current = billing.today().replace(day=1)
        next_month = date(current.year + (current.month == 12), current.month % 12 + 1, 1)
        self.add_config(1, current, "10.00")
        self.add_students(100)

        first = billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="monthly", billing_months=1, per_student_monthly_rate="20.00"))
        self.assertEqual(first["per_student_monthly_rate"], Decimal("20.00"))
        # Saving again in the same month updates the scheduled version instead of
        # adding a second row for the same effective date.
        second = billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="monthly", billing_months=1, per_student_monthly_rate="25.00"))
        self.assertEqual(second["per_student_monthly_rate"], Decimal("25.00"))

        versions = (self.db.query(SchoolBillingConfig).filter_by(school_id=1)
                    .order_by(SchoolBillingConfig.effective_from).all())
        self.assertEqual([row.effective_from for row in versions], [current, next_month])
        self.assertEqual([row.per_student_monthly_rate for row in versions],
                         [Decimal("10.00"), Decimal("25.00")])
        self.assertEqual(
            billing.config_version_for(self.db, 1, current).per_student_monthly_rate,
            Decimal("10.00"))

        # Billing the current period still uses the rate that was in force, while
        # the scheduled period uses the new one.
        self.assertEqual(
            billing._calculation(self.db, self.school, current, require_effective=False)["rate"],
            Decimal("10.00"))
        self.assertEqual(
            billing._calculation(self.db, self.school, next_month, require_effective=True)["rate"],
            Decimal("25.00"))
        # A period that predates every stored version uses the documented
        # defaults rather than leaking a later version's terms backwards.
        historical = billing._calculation(self.db, self.school, billing.add_months(current, -2),
                                          require_effective=True)
        self.assertEqual(historical["rate"], billing.DEFAULT_RATE)
        self.assertEqual(historical["billing_cycle"], "monthly")
        self.assertEqual(historical["billing_months"], 1)

    def test_config_change_preserves_gstin_unless_it_is_explicitly_cleared(self):
        self.school.gstin = "29ABCDE1234F1Z5"
        self.db.commit()

        billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="monthly", billing_months=1, per_student_monthly_rate="15.00"))
        self.db.refresh(self.school)
        self.assertEqual(self.school.gstin, "29ABCDE1234F1Z5")

        # A supplied value is normalised to upper case.
        billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="monthly", billing_months=1, per_student_monthly_rate="15.00",
            school_gstin="27zzzzz9999z1z9"))
        self.db.refresh(self.school)
        self.assertEqual(self.school.gstin, "27ZZZZZ9999Z1Z9")

        # An explicit null clears it, and omitting the field afterwards keeps it clear.
        billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="monthly", billing_months=1, per_student_monthly_rate="15.00",
            school_gstin=None))
        self.db.refresh(self.school)
        self.assertIsNone(self.school.gstin)
        billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="monthly", billing_months=1, per_student_monthly_rate="15.00"))
        self.db.refresh(self.school)
        self.assertIsNone(self.school.gstin)

    def test_deactivated_school_keeps_historical_billing_reachable(self):
        self.add_students(100)
        period = billing.today().replace(day=1)
        invoice = billing.generate_invoice(self.db, self.master, InvoiceCreate(
            school_id=1, period_start=period, due_date=period + timedelta(days=20)))

        self.school.is_active = False
        self.db.commit()

        # Historical operations keep working for the retained school.
        stored = billing.get_invoice(self.db, self.master, invoice["invoice_id"])
        read = billing.invoice_read(self.db, self.master, stored)
        self.assertEqual(read["invoice_number"], invoice["invoice_number"])
        self.assertIn(invoice["invoice_number"],
                      billing.invoice_print_html(self.db, self.master, stored))
        listing = billing.list_invoices(self.db, self.master, InvoiceQuery(school_id=1))
        self.assertEqual(listing["total"], 1)
        totals = billing.dashboard(self.db, self.master)
        self.assertEqual(totals["total_invoices"], 1)
        self.assertEqual(totals["total_billed"], Decimal(invoice["total_amount"]))
        self.assertEqual(totals["total_schools"], 1)  # only the active school is counted
        payments = billing.add_payment(self.db, self.master, invoice["invoice_id"], PaymentCreate(
            amount="500.00", payment_date=billing.today(), payment_reference="TX-DEACTIVATED"))
        self.assertEqual(payments["items"][0]["amount"], Decimal("500.00"))
        self.assertEqual(billing.dashboard(self.db, self.master)["amount_collected"], Decimal("500.00"))
        self.assertEqual([s["school_id"] for s in billing.list_schools(self.db, self.master)], [2])

        # Configuration, previews and new invoices require an active school.
        with self.assertRaises(NotFoundError):
            billing.config_for(self.db, self.master, 1)
        with self.assertRaises(NotFoundError):
            billing.preview(self.db, self.master, 1, billing.add_months(period, 1))
        with self.assertRaises(NotFoundError):
            billing.generate_invoice(self.db, self.master, InvoiceCreate(
                school_id=1, period_start=billing.add_months(period, 1),
                due_date=billing.add_months(period, 1) + timedelta(days=20)))

    def test_invoice_list_filters_and_paginates_in_sql(self):
        self.seed_invoices(40)
        self.assertEqual(
            billing.list_invoices(self.db, self.master, InvoiceQuery())["total"], 40)

        def total(**filters):
            return billing.list_invoices(self.db, self.master, InvoiceQuery(**filters))["total"]

        self.assertEqual(total(cycle="monthly"), 14)
        self.assertEqual(total(cycle="quarterly"), 13)
        self.assertEqual(total(cycle="yearly"), 13)
        self.assertEqual(total(status="paid"), 10)
        self.assertEqual(total(status="overdue"), 10)
        self.assertEqual(total(status="unpaid"), 20)
        self.assertEqual(total(overdue=True), 10)
        self.assertEqual(total(invoice_from=date(2026, 6, 1)), 35)
        self.assertEqual(total(invoice_to=date(2026, 2, 1)), 2)
        # Period filters match any overlap, so longer cycles that started before
        # June are still returned.
        self.assertEqual(total(period_from=date(2026, 6, 1)), 37)
        self.assertEqual(total(period_to=date(2026, 2, 28)), 2)
        self.assertEqual(total(due_to=date(2020, 12, 31)), 10)
        self.assertEqual(total(search="000003"), 1)
        self.assertEqual(total(search="Blue Horizon"), 40)
        self.assertEqual(total(school_id=2), 0)
        with self.assertRaises(NotFoundError):
            total(school_id=999)

        first = billing.list_invoices(self.db, self.master, InvoiceQuery(page=1, page_size=10))
        self.assertEqual(len(first["items"]), 10)
        self.assertEqual(first["items"][0]["invoice_number"], "SCH/2026-27/000040")
        last = billing.list_invoices(self.db, self.master, InvoiceQuery(page=4, page_size=10))
        self.assertEqual([item["invoice_number"] for item in last["items"]][-1], "SCH/2026-27/000001")
        beyond = billing.list_invoices(self.db, self.master, InvoiceQuery(page=5, page_size=10))
        self.assertEqual(beyond["items"], [])
        self.assertEqual(beyond["total"], 40)
        paid_page = billing.list_invoices(self.db, self.master,
                                          InvoiceQuery(status="paid", page=1, page_size=3))
        self.assertEqual(paid_page["total"], 10)
        self.assertEqual(len(paid_page["items"]), 3)
        self.assertTrue(all(item["payment_status"] == "paid" for item in paid_page["items"]))

        # The page is built without a query per invoice or per payment.
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        self.db.expire_all()
        event.listen(self.engine, "before_cursor_execute", record)
        try:
            billing.list_invoices(self.db, self.master, InvoiceQuery(page=2, page_size=20))
        finally:
            event.remove(self.engine, "before_cursor_execute", record)
        self.assertLess(len(statements), 15, statements)

    def test_router_rejects_invalid_invoice_filters_with_422(self):
        client = self.privileged_client()
        for path in (
            "/api/v1/billing/invoices?cycle=weekly",
            "/api/v1/billing/invoices?status=pending",
            "/api/v1/billing/invoices?invoice_from=not-a-date",
            "/api/v1/billing/invoices?due_to=2026-13-01",
            "/api/v1/billing/invoices?page=0",
            "/api/v1/billing/invoices?page_size=1000",
            "/api/v1/billing/invoices?school_id=0",
        ):
            self.assertEqual(client.get(path).status_code, 422, path)
        self.assertEqual(client.get("/api/v1/billing/invoices?cycle=monthly").status_code, 200)

    def test_preview_requires_a_cycle_when_months_are_supplied(self):
        with self.assertRaises(ValidationError):
            PreviewRequest(period_start=date(2027, 1, 1), billing_months=3)
        with self.assertRaises(ValidationError):
            PreviewRequest(period_start=date(2027, 1, 1), billing_cycle="monthly", billing_months=3)
        self.assertEqual(
            PreviewRequest(period_start=date(2027, 1, 1), billing_cycle="quarterly").billing_months, 3)

        client = self.privileged_client()
        response = client.post("/api/v1/billing/schools/1/preview",
                               json={"period_start": "2027-01-01", "billing_months": 3})
        self.assertEqual(response.status_code, 422)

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
        self.assertEqual(TestClient(app).get("/api/v1/billing/schools/1/payments").status_code, 403)

    def test_first_scheduled_config_leaves_the_current_period_alone(self):
        self.add_students(100)
        current = billing.today().replace(day=1)
        next_month = date(current.year + (current.month == 12), current.month % 12 + 1, 1)

        # No configuration is in force yet, so both schools count as enabled.
        self.assertEqual(billing.dashboard(self.db, self.master)["billing_enabled_schools"], 2)
        self.assertTrue(all(row["billing_enabled"] for row in
                            billing.list_schools(self.db, self.master)))

        # A school's FIRST configuration is scheduled for next month.
        billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="quarterly", billing_months=3,
            per_student_monthly_rate="50.00", is_enabled=False))
        self.assertIsNone(billing.config_version_for(self.db, 1, current))

        # This month still uses the defaults and stays billable.
        preview = billing.preview(self.db, self.master, 1, current)
        self.assertEqual(preview["rate"], billing.DEFAULT_RATE)
        self.assertEqual(preview["billing_cycle"], "monthly")
        invoice = billing.generate_invoice(self.db, self.master, InvoiceCreate(
            school_id=1, period_start=current, due_date=current + timedelta(days=20)))
        self.assertEqual(invoice["billing_cycle"], "monthly")

        # The scheduled disable does not change today's enabled count either.
        self.assertEqual(billing.dashboard(self.db, self.master)["billing_enabled_schools"], 2)
        listed = {row["school_id"]: row for row in billing.list_schools(self.db, self.master)}
        self.assertTrue(listed[1]["billing_enabled"])
        self.assertEqual(listed[1]["billing_cycle"], "monthly")

        # From the scheduled month on, the new terms (including the disable) apply.
        self.assertEqual(
            billing.config_version_for(self.db, 1, next_month).billing_cycle, "quarterly")
        with self.assertRaises(ConflictError):
            billing.generate_invoice(self.db, self.master, InvoiceCreate(
                school_id=1, period_start=next_month,
                due_date=next_month + timedelta(days=20)))
        # The dashboard counts what is enabled now, so it still reads 2.
        self.assertEqual(billing.dashboard(self.db, self.master)["billing_enabled_schools"], 2)

    def test_config_save_only_writes_supplied_fields_and_audits_the_write(self):
        self.add_students(10)
        billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="monthly", billing_months=1, per_student_monthly_rate="15.00",
            gst_rate="12.00", is_enabled=False))

        # gst_rate and is_enabled are omitted here; they must keep their stored
        # values instead of being reset to None/True.
        billing.save_config(self.db, self.master, 1, BillingConfigWrite(
            billing_cycle="monthly", billing_months=1, per_student_monthly_rate="20.00"))

        row = (self.db.query(SchoolBillingConfig).filter_by(school_id=1).one())
        self.assertEqual(row.per_student_monthly_rate, Decimal("20.00"))
        self.assertEqual(row.gst_rate, Decimal("12.00"))
        self.assertFalse(row.is_enabled)

        # The audit entry describes what was actually written.
        entry = (self.db.query(BillingAuditLog)
                 .filter_by(action="school_config_updated")
                 .order_by(BillingAuditLog.audit_id.desc()).first())
        self.assertEqual(entry.new_value["per_student_monthly_rate"], "20.00")
        self.assertEqual(Decimal(entry.new_value["gst_rate"]), Decimal("12.00"))
        self.assertIs(entry.new_value["is_enabled"], False)
        self.assertEqual(Decimal(entry.new_value["minimum_monthly_charge"]), Decimal("1000.00"))

    def test_non_string_gstin_is_rejected_on_both_write_models(self):
        with self.assertRaises(ValidationError):
            BillingConfigWrite(billing_cycle="monthly", billing_months=1,
                               per_student_monthly_rate="15.00", school_gstin=123)
        with self.assertRaises(ValidationError):
            SupplierConfigWrite(
                supplier_name="Schoolers", supplier_address="Office",
                supplier_state="Karnataka", default_gst_rate="18.00",
                supplier_gstin=123)

    def test_page_far_beyond_the_result_set_does_not_overflow(self):
        self.seed_invoices(3)
        result = billing.list_invoices(self.db, self.master,
                                       InvoiceQuery(page=10**15, page_size=100))
        self.assertEqual(result["items"], [])
        self.assertEqual(result["total"], 3)

    def test_supplier_config_is_master_only(self):
        submaster = self.client_for(self.submaster)
        self.assertEqual(submaster.get("/api/v1/billing/supplier").status_code, 403)
        self.assertEqual(submaster.put("/api/v1/billing/supplier", json={
            "supplier_name": "Hijack", "supplier_address": "Anywhere",
            "supplier_state": "Delhi", "default_gst_rate": "18.00",
        }).status_code, 403)
        self.assertEqual(self.privileged_client().get("/api/v1/billing/supplier").status_code, 200)

    def test_deactivated_account_token_cannot_bill(self):
        User_ = User
        user = self.db.query(User).filter_by(user_id=7).one()
        user.is_active = False
        self.db.commit()
        client = self.client_for(self.master)
        self.assertEqual(client.get("/api/v1/billing/schools").status_code, 401)
        self.assertEqual(client.put("/api/v1/billing/supplier", json={
            "supplier_name": "Schoolers", "supplier_address": "Office",
            "supplier_state": "Karnataka", "default_gst_rate": "18.00",
        }).status_code, 401)

    def test_equal_unreferenced_cash_payments_are_both_recorded(self):
        current = billing.today().replace(day=1)
        invoice = billing.generate_invoice(self.db, self.master, InvoiceCreate(
            school_id=1, period_start=current, due_date=current + timedelta(days=20)))
        for _ in range(2):
            billing.add_payment(self.db, self.master, invoice["invoice_id"], PaymentCreate(
                amount="100.00", payment_date=billing.today()))
        history = billing.payment_history(self.db, self.master, invoice["invoice_id"])
        self.assertEqual(len(history["items"]), 2)
        # A reference still identifies a retry, so a repeated one is rejected.
        billing.add_payment(self.db, self.master, invoice["invoice_id"], PaymentCreate(
            amount="100.00", payment_date=billing.today(), payment_reference="UPI-1"))
        with self.assertRaises(ConflictError):
            billing.add_payment(self.db, self.master, invoice["invoice_id"], PaymentCreate(
                amount="100.00", payment_date=billing.today(), payment_reference="UPI-1"))

    def test_supplier_gstin_prefix_decides_the_tax_split(self):
        supplier = self.db.query(BillingSupplierConfig).filter_by(config_id=1).one()
        supplier.supplier_state_code = None
        supplier.supplier_gstin = "29ABCDE1234F1Z5"
        self.school.state = "Delhi"
        self.school.gstin = "29ABCDE1234F1Z5"
        self.db.commit()
        intra = billing._calculation(self.db, self.school, date(2027, 1, 1), False)
        self.assertEqual(intra["gst_type"], "intra")
        self.school.gstin = "07ABCDE1234F1Z5"
        self.db.commit()
        inter = billing._calculation(self.db, self.school, date(2027, 1, 1), False)
        self.assertEqual(inter["gst_type"], "inter")

    def test_calculated_amount_beyond_column_range_is_rejected(self):
        self.add_students(2)
        with self.assertRaises(AppError):
            billing._calculation(self.db, self.school, date(2027, 1, 1), False,
                                 {"per_student_monthly_rate": Decimal("9999999999.99")})

    def test_far_future_period_is_rejected_instead_of_crashing(self):
        self.add_students(1)
        with self.assertRaises(AppError):
            billing._calculation(self.db, self.school, date(9999, 12, 1), False)
        with self.assertRaises(AppError):
            billing._calculation(self.db, self.school, date(9999, 12, 1), False,
                                 {"billing_cycle": "yearly", "billing_months": 12})

    def test_invoice_with_gstin_and_detail_endpoint_work_after_loader_restore(self):
        self.add_students(100)
        self.school.gstin = "29ABCDE1234F1Z5"
        self.db.commit()
        current = billing.today().replace(day=1)
        invoice = billing.generate_invoice(self.db, self.master, InvoiceCreate(
            school_id=1, period_start=current, due_date=current + timedelta(days=20)))
        self.assertEqual(invoice["gst_type"], "intra")
        self.assertEqual(invoice["total_gst"], Decimal("180.00"))
        response = self.privileged_client().get(
            f"/api/v1/billing/invoices/{invoice['invoice_id']}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["invoice_number"], invoice["invoice_number"])


if __name__ == "__main__":
    unittest.main()
