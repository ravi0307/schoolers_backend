from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from html import escape
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from common.authz import is_master_like
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError
from common.models import (
    BillingAuditLog, BillingInvoice, BillingInvoiceSequence, BillingPayment,
    BillingSupplierConfig, School, SchoolBillingConfig, Student,
)
from schemas import BillingConfigWrite, InvoiceCreate, InvoiceQuery, PaymentCreate, SupplierConfigWrite

MONEY = Decimal("0.01")
HUNDRED = Decimal("100")
MINIMUM_MONTHLY = Decimal("1000.00")
DEFAULT_RATE = Decimal("10.00")
DEFAULT_GST = Decimal("18.00")


def today() -> date:
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def money(value: Decimal) -> Decimal:
    return value.quantize(MONEY, rounding=ROUND_HALF_UP)


def add_months(start: date, months: int) -> date:
    target = start.month - 1 + months
    year = start.year + target // 12
    month = target % 12 + 1
    return date(year, month, min(start.day, monthrange(year, month)[1]))


def fy_for(value: date) -> str:
    start_year = value.year if value.month >= 4 else value.year - 1
    return f"{start_year}-{str(start_year + 1)[-2:]}"


def school_for(db: Session, actor, school_id: int, lock: bool = False) -> School:
    query = db.query(School).filter(School.school_id == school_id, School.is_active.is_(True))
    if is_master_like(actor.role):
        if actor.role == "submaster":
            query = query.filter(School.created_by_user_id == actor.user_id)
    elif actor.school_id == school_id:
        # Non-privileged roles are denied by the router before reaching here.
        raise ForbiddenError("Billing is restricted to Master and Submaster users")
    else:
        raise ForbiddenError("Billing is restricted to Master and Submaster users")
    if lock:
        query = query.with_for_update()
    school = query.first()
    if school is None:
        # Use a 404 for inaccessible schools to avoid disclosing their existence.
        raise NotFoundError("School not found")
    return school


def scoped_school_ids(db: Session, actor) -> list[int]:
    query = db.query(School.school_id).filter(School.is_active.is_(True))
    if actor.role == "submaster":
        query = query.filter(School.created_by_user_id == actor.user_id)
    return [row[0] for row in query.all()]


def list_schools(db: Session, actor) -> list[dict]:
    query = db.query(School).filter(School.is_active.is_(True))
    if actor.role == "submaster":
        query = query.filter(School.created_by_user_id == actor.user_id)
    rows = query.order_by(School.name, School.school_id).all()
    configs = {c.school_id: c for c in db.query(SchoolBillingConfig).filter(SchoolBillingConfig.school_id.in_([s.school_id for s in rows])).all()} if rows else {}
    return [{"school_id": s.school_id, "name": s.name, "city": s.city, "state": s.state,
             "status": s.status, "billing_enabled": configs[s.school_id].is_enabled if s.school_id in configs else True,
             "billing_cycle": configs[s.school_id].billing_cycle if s.school_id in configs else "monthly"} for s in rows]


def config_for(db: Session, actor, school_id: int) -> dict:
    school = school_for(db, actor, school_id)
    config = db.query(SchoolBillingConfig).filter_by(school_id=school_id).first()
    supplier = db.query(BillingSupplierConfig).filter_by(config_id=1).first()
    return {
        "school_id": school_id,
        "billing_cycle": config.billing_cycle if config else "monthly",
        "billing_months": config.billing_months if config else 1,
        "per_student_monthly_rate": config.per_student_monthly_rate if config else DEFAULT_RATE,
        "minimum_monthly_charge": config.minimum_monthly_charge if config else MINIMUM_MONTHLY,
        "gst_rate": config.gst_rate if config and config.gst_rate is not None else (supplier.default_gst_rate if supplier else DEFAULT_GST),
        "gst_rate_override": config.gst_rate if config else None,
        "is_enabled": config.is_enabled if config else True,
        "effective_from": config.effective_from if config else today(),
        "school_gstin": school.gstin,
    }


def audit(db: Session, actor, action: str, school_id: int | None = None,
          invoice_id: int | None = None, old=None, new=None):
    def json_safe(value):
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        if isinstance(value, dict):
            return {str(key): json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [json_safe(item) for item in value]
        return value
    db.add(BillingAuditLog(
        school_id=school_id, invoice_id=invoice_id, action=action,
        old_value=json_safe(old), new_value=json_safe(new), performed_by=actor.user_id,
        performed_role=actor.role,
    ))


def save_config(db: Session, actor, school_id: int, payload: BillingConfigWrite) -> dict:
    school = school_for(db, actor, school_id, lock=True)
    config = db.query(SchoolBillingConfig).filter_by(school_id=school_id).with_for_update().first()
    old = config_for(db, actor, school_id)
    if config is None:
        config = SchoolBillingConfig(school_id=school_id, created_by=actor.user_id)
        db.add(config)
    config.billing_cycle = payload.billing_cycle
    config.billing_months = payload.billing_months
    config.per_student_monthly_rate = payload.per_student_monthly_rate
    config.minimum_monthly_charge = MINIMUM_MONTHLY
    config.gst_rate = payload.gst_rate
    config.is_enabled = payload.is_enabled
    now = today()
    config.effective_from = date(now.year + (now.month == 12), now.month % 12 + 1, 1)
    config.updated_by = actor.user_id
    school.gstin = payload.school_gstin
    audit(db, actor, "school_config_updated", school_id, old=old, new={
        **payload.model_dump(mode="json"), "minimum_monthly_charge": str(MINIMUM_MONTHLY),
    })
    db.commit()
    db.refresh(config)
    return config_for(db, actor, school_id)


def supplier_data(db: Session) -> dict:
    row = db.query(BillingSupplierConfig).filter_by(config_id=1).first()
    return {
        "supplier_name": row.supplier_name if row else "",
        "supplier_address": row.supplier_address if row else "",
        "supplier_state": row.supplier_state if row else "",
        "supplier_state_code": row.supplier_state_code if row else None,
        "supplier_gstin": row.supplier_gstin if row else None,
        "default_gst_rate": row.default_gst_rate if row else DEFAULT_GST,
        "configured": bool(row and row.supplier_name and row.supplier_address and row.supplier_state),
    }


def save_supplier(db: Session, actor, payload: SupplierConfigWrite) -> dict:
    row = db.query(BillingSupplierConfig).filter_by(config_id=1).with_for_update().first()
    old = supplier_data(db)
    data = payload.model_dump()
    if row is None:
        row = BillingSupplierConfig(config_id=1, **data, updated_by=actor.user_id)
        db.add(row)
    else:
        for key, value in data.items():
            setattr(row, key, value)
        row.updated_by = actor.user_id
    audit(db, actor, "supplier_config_updated", old=old, new={k: (str(v) if isinstance(v, Decimal) else v) for k, v in data.items()})
    db.commit()
    return supplier_data(db)


def _configuration(db: Session, school: School, allow_disabled=False):
    config = db.query(SchoolBillingConfig).filter_by(school_id=school.school_id).first()
    supplier = db.query(BillingSupplierConfig).filter_by(config_id=1).first()
    cycle = config.billing_cycle if config else "monthly"
    months = config.billing_months if config else 1
    rate = Decimal(config.per_student_monthly_rate) if config else DEFAULT_RATE
    minimum = MINIMUM_MONTHLY
    gst_rate = Decimal(config.gst_rate) if config and config.gst_rate is not None else Decimal(supplier.default_gst_rate if supplier else DEFAULT_GST)
    if config and not config.is_enabled and not allow_disabled:
        raise ConflictError("Billing is disabled for this school")
    if not supplier or not supplier.supplier_name.strip() or not supplier.supplier_address.strip() or not supplier.supplier_state.strip():
        raise AppError("Configure supplier name, registered address, and state before generating invoices")
    if not school.state or not school.state.strip():
        raise AppError("The school registered state is required to determine GST")
    return config, supplier, cycle, months, rate, minimum, gst_rate


def _calculation(db: Session, school: School, start: date, require_effective=True, overrides=None) -> dict:
    config, supplier, cycle, months, rate, minimum, gst_rate = _configuration(
        db, school, allow_disabled=not require_effective
    )
    overrides = overrides or {}
    cycle = overrides.get("billing_cycle") or cycle
    months = overrides.get("billing_months") or {"monthly": 1, "quarterly": 3, "yearly": 12}[cycle]
    rate = Decimal(str(overrides.get("per_student_monthly_rate", rate)))
    gst_rate = Decimal(str(overrides.get("gst_rate", gst_rate)))
    if start.day != 1:
        raise AppError("Billing periods must start on the first day of a month")
    if require_effective and config and start < config.effective_from.replace(day=1):
        raise ConflictError("A configuration change only applies to future billing periods")
    end = add_months(start, months) - timedelta(days=1)
    student_count = db.query(func.count(Student.student_id)).filter(
        Student.school_id == school.school_id, Student.is_active.is_(True)
    ).scalar() or 0
    student_charge = money(Decimal(student_count) * rate)
    monthly_charge = max(minimum, student_charge)
    taxable = money(monthly_charge * months)
    total_gst = money(taxable * gst_rate / HUNDRED)
    same_state = school.state.strip().casefold() == supplier.supplier_state.strip().casefold()
    if school.gstin and supplier.supplier_state_code:
        same_state = school.gstin[:2] == supplier.supplier_state_code
    if same_state:
        half_rate = gst_rate / 2
        cgst = money(total_gst / 2)
        sgst = total_gst - cgst
        igst = Decimal("0.00")
        cgst_rate, sgst_rate, igst_rate = half_rate, half_rate, Decimal("0")
        gst_type = "intra"
    else:
        cgst = sgst = Decimal("0.00")
        igst = total_gst
        cgst_rate = sgst_rate = Decimal("0")
        igst_rate = gst_rate
        gst_type = "inter"
    return {
        "school": school, "supplier": supplier, "period_start": start, "period_end": end,
        "billing_cycle": cycle, "billing_months": months, "student_count": student_count,
        "rate": rate, "student_charge": student_charge, "minimum": minimum,
        "monthly_charge": monthly_charge, "taxable": taxable, "gst_rate": gst_rate,
        "gst_type": gst_type, "cgst_rate": cgst_rate, "cgst_amount": cgst,
        "sgst_rate": sgst_rate, "sgst_amount": sgst, "igst_rate": igst_rate,
        "igst_amount": igst, "total_gst": total_gst, "total_amount": taxable + total_gst,
    }


def preview(db: Session, actor, school_id: int, start: date, overrides=None) -> dict:
    school = school_for(db, actor, school_id)
    values = _calculation(db, school, start, require_effective=False, overrides=overrides)
    return {"school_name": school.name, **{k: v for k, v in values.items() if k not in ("school", "supplier")}}


def _next_invoice_number(db: Session, period_start: date) -> str:
    fy = fy_for(period_start)
    dialect = db.bind.dialect.name
    table = BillingInvoiceSequence.__table__
    if dialect == "postgresql":
        statement = pg_insert(table).values(financial_year=fy, last_number=1).on_conflict_do_update(
            index_elements=[table.c.financial_year], set_={"last_number": table.c.last_number + 1}
        ).returning(table.c.last_number)
        sequence = db.execute(statement).scalar_one()
    elif dialect == "sqlite":
        statement = sqlite_insert(table).values(financial_year=fy, last_number=1).on_conflict_do_update(
            index_elements=[table.c.financial_year], set_={"last_number": table.c.last_number + 1}
        ).returning(table.c.last_number)
        sequence = db.execute(statement).scalar_one()
    else:
        row = db.query(BillingInvoiceSequence).filter_by(financial_year=fy).with_for_update().first()
        if row is None:
            row = BillingInvoiceSequence(financial_year=fy, last_number=1)
            db.add(row)
            db.flush()
        else:
            row.last_number += 1
        sequence = row.last_number
    return f"SCH/{fy}/{sequence:06d}"


def generate_invoice(db: Session, actor, payload: InvoiceCreate) -> dict:
    school = school_for(db, actor, payload.school_id, lock=True)
    values = _calculation(db, school, payload.period_start)
    if payload.due_date < payload.period_start:
        raise AppError("Due date must be on or after the billing period start")
    duplicate = db.query(BillingInvoice.invoice_id).filter(
        BillingInvoice.school_id == school.school_id,
        BillingInvoice.period_start <= values["period_end"],
        BillingInvoice.period_end >= values["period_start"],
    ).first()
    if duplicate:
        raise ConflictError("An invoice already covers part or all of this billing period")
    if school.gstin and not _valid_gstin(school.gstin):
        raise AppError("The school's GSTIN is invalid; update its billing configuration before invoicing")
    if values["supplier"].supplier_gstin and not _valid_gstin(values["supplier"].supplier_gstin):
        raise AppError("The supplier GSTIN is invalid; update supplier settings before invoicing")
    number = _next_invoice_number(db, payload.period_start)
    school_snapshot = {
        "name": school.name, "address": school.address, "city": school.city,
        "state": school.state, "pincode": school.pincode, "country": school.country,
        "gstin": school.gstin, "contact": school.primary_contact, "email": school.primary_email,
    }
    supplier_snapshot = {
        "name": values["supplier"].supplier_name, "address": values["supplier"].supplier_address,
        "state": values["supplier"].supplier_state, "state_code": values["supplier"].supplier_state_code,
        "gstin": values["supplier"].supplier_gstin,
    }
    invoice = BillingInvoice(
        invoice_number=number, school_id=school.school_id,
        invoice_date=today(), due_date=payload.due_date,
        period_start=values["period_start"], period_end=values["period_end"],
        billing_cycle=values["billing_cycle"], billing_months=values["billing_months"],
        student_count_snapshot=values["student_count"], per_student_rate_snapshot=values["rate"],
        student_charge_snapshot=values["student_charge"], minimum_monthly_charge_snapshot=values["minimum"],
        monthly_charge_snapshot=values["monthly_charge"], taxable_amount=values["taxable"],
        gst_rate_snapshot=values["gst_rate"], gst_type=values["gst_type"],
        cgst_rate=values["cgst_rate"], cgst_amount=values["cgst_amount"],
        sgst_rate=values["sgst_rate"], sgst_amount=values["sgst_amount"],
        igst_rate=values["igst_rate"], igst_amount=values["igst_amount"],
        total_gst=values["total_gst"], total_amount=values["total_amount"],
        school_snapshot=school_snapshot, supplier_snapshot=supplier_snapshot,
        created_by=actor.user_id,
    )
    db.add(invoice)
    db.flush()
    audit(db, actor, "invoice_generated", school.school_id, invoice.invoice_id,
          new={"invoice_number": number, "period_start": values["period_start"].isoformat(), "period_end": values["period_end"].isoformat(), "total_amount": str(values["total_amount"])})
    db.commit()
    db.refresh(invoice)
    return invoice_read(db, actor, invoice)


def _valid_gstin(value: str) -> bool:
    from schemas import gstin_is_valid
    return gstin_is_valid(value)


def paid_amount(db: Session, invoice_id: int) -> Decimal:
    return Decimal(db.query(func.coalesce(func.sum(BillingPayment.amount), 0)).filter(BillingPayment.invoice_id == invoice_id).scalar() or 0)


def payment_status(invoice: BillingInvoice, paid: Decimal, on_date: date | None = None) -> str:
    if paid >= Decimal(invoice.total_amount):
        return "paid"
    if (on_date or today()) > invoice.due_date:
        return "overdue"
    return "unpaid"


def invoice_read(db: Session, actor, invoice: BillingInvoice) -> dict:
    school_for(db, actor, invoice.school_id)
    paid = paid_amount(db, invoice.invoice_id)
    return {
        "invoice_id": invoice.invoice_id, "invoice_number": invoice.invoice_number,
        "school_id": invoice.school_id, "school_name": invoice.school_snapshot["name"],
        "invoice_date": invoice.invoice_date, "due_date": invoice.due_date,
        "period_start": invoice.period_start, "period_end": invoice.period_end,
        "billing_cycle": invoice.billing_cycle, "billing_months": invoice.billing_months,
        "student_count": invoice.student_count_snapshot, "per_student_monthly_rate": invoice.per_student_rate_snapshot,
        "student_charge": invoice.student_charge_snapshot,
        "minimum_monthly_charge": invoice.minimum_monthly_charge_snapshot,
        "monthly_charge": invoice.monthly_charge_snapshot, "taxable_amount": invoice.taxable_amount,
        "gst_rate": invoice.gst_rate_snapshot, "gst_type": invoice.gst_type,
        "cgst_rate": invoice.cgst_rate, "cgst_amount": invoice.cgst_amount,
        "sgst_rate": invoice.sgst_rate, "sgst_amount": invoice.sgst_amount,
        "igst_rate": invoice.igst_rate, "igst_amount": invoice.igst_amount,
        "total_gst": invoice.total_gst, "total_amount": invoice.total_amount,
        "amount_paid": paid, "outstanding_amount": max(Decimal(invoice.total_amount) - paid, Decimal("0.00")),
        "payment_status": payment_status(invoice, paid),
        "school_snapshot": invoice.school_snapshot, "supplier_snapshot": invoice.supplier_snapshot,
        "created_at": invoice.created_at,
    }


def get_invoice(db: Session, actor, invoice_id: int) -> BillingInvoice:
    invoice = db.query(BillingInvoice).filter_by(invoice_id=invoice_id).first()
    if invoice is None:
        raise NotFoundError("Invoice not found")
    school_for(db, actor, invoice.school_id)
    return invoice


def list_invoices(db: Session, actor, query: InvoiceQuery) -> dict:
    ids = scoped_school_ids(db, actor)
    q = db.query(BillingInvoice).filter(BillingInvoice.school_id.in_(ids))
    if not ids:
        return {"items": [], "total": 0, "page": query.page, "page_size": query.page_size}
    if query.school_id is not None:
        if query.school_id not in ids:
            raise NotFoundError("School not found")
        q = q.filter(BillingInvoice.school_id == query.school_id)
    if query.cycle:
        q = q.filter(BillingInvoice.billing_cycle == query.cycle)
    if query.invoice_from:
        q = q.filter(BillingInvoice.invoice_date >= query.invoice_from)
    if query.invoice_to:
        q = q.filter(BillingInvoice.invoice_date <= query.invoice_to)
    if query.period_from:
        q = q.filter(BillingInvoice.period_end >= query.period_from)
    if query.period_to:
        q = q.filter(BillingInvoice.period_start <= query.period_to)
    if query.due_from:
        q = q.filter(BillingInvoice.due_date >= query.due_from)
    if query.due_to:
        q = q.filter(BillingInvoice.due_date <= query.due_to)
    if query.search:
        term = f"%{query.search.strip()}%"
        q = q.filter(or_(BillingInvoice.invoice_number.ilike(term), BillingInvoice.school_snapshot["name"].as_string().ilike(term), BillingInvoice.school_snapshot["gstin"].as_string().ilike(term)))
    rows = q.order_by(BillingInvoice.invoice_date.desc(), BillingInvoice.invoice_id.desc()).all()
    items = [invoice_read(db, actor, row) for row in rows]
    if query.overdue:
        items = [item for item in items if item["payment_status"] == "overdue"]
    if query.status:
        items = [item for item in items if item["payment_status"] == query.status]
    total = len(items)
    offset = (query.page - 1) * query.page_size
    return {"items": items[offset:offset + query.page_size], "total": total, "page": query.page, "page_size": query.page_size}


def add_payment(db: Session, actor, invoice_id: int, payload: PaymentCreate) -> dict:
    invoice = get_invoice(db, actor, invoice_id)
    invoice = db.query(BillingInvoice).filter_by(invoice_id=invoice_id).with_for_update().one()
    if payload.payment_date > today():
        raise AppError("Payment date cannot be in the future")
    if payload.payment_date < invoice.invoice_date:
        raise AppError("Payment date cannot be before the invoice date")
    paid = paid_amount(db, invoice_id)
    remaining = Decimal(invoice.total_amount) - paid
    amount = money(payload.amount)
    if amount > remaining:
        raise AppError("Payment cannot exceed the outstanding balance")
    reference = payload.payment_reference.strip() if payload.payment_reference else None
    duplicate = db.query(BillingPayment.payment_id).filter(
        BillingPayment.invoice_id == invoice_id,
        BillingPayment.payment_date == payload.payment_date,
        BillingPayment.amount == amount,
        func.coalesce(BillingPayment.payment_reference, "") == (reference or ""),
    ).first()
    if duplicate:
        raise ConflictError("This payment appears to have already been recorded")
    payment = BillingPayment(invoice_id=invoice_id, amount=amount, payment_date=payload.payment_date,
                             payment_reference=reference, remarks=payload.remarks, recorded_by=actor.user_id)
    db.add(payment)
    db.flush()
    audit(db, actor, "payment_recorded", invoice.school_id, invoice_id,
          new={"payment_id": payment.payment_id, "amount": str(amount), "payment_reference": reference, "payment_date": payload.payment_date.isoformat()})
    db.commit()
    return payment_history(db, actor, invoice_id)


def payment_history(db: Session, actor, invoice_id: int) -> dict:
    invoice = get_invoice(db, actor, invoice_id)
    payments = db.query(BillingPayment).filter_by(invoice_id=invoice_id).order_by(BillingPayment.payment_date, BillingPayment.payment_id).all()
    return {"invoice_id": invoice_id, "items": [{"payment_id": p.payment_id, "amount": p.amount,
        "payment_date": p.payment_date, "payment_reference": p.payment_reference, "remarks": p.remarks,
        "recorded_by": p.recorded_by, "created_at": p.created_at} for p in payments]}


def dashboard(db: Session, actor) -> dict:
    ids = scoped_school_ids(db, actor)
    schools_count = len(ids)
    configs = db.query(SchoolBillingConfig).filter(SchoolBillingConfig.school_id.in_(ids)).all() if ids else []
    enabled = schools_count - sum(1 for c in configs if not c.is_enabled)
    query = db.query(BillingInvoice).filter(BillingInvoice.school_id.in_(ids)) if ids else db.query(BillingInvoice).filter(False)
    invoices = query.order_by(BillingInvoice.invoice_date.desc(), BillingInvoice.invoice_id.desc()).all()
    items = [invoice_read(db, actor, item) for item in invoices]
    billed = sum((Decimal(i["total_amount"]) for i in items), Decimal("0"))
    collected = sum((Decimal(i["amount_paid"]) for i in items), Decimal("0"))
    outstanding = sum((Decimal(i["outstanding_amount"]) for i in items), Decimal("0"))
    overdue = sum((Decimal(i["outstanding_amount"]) for i in items if i["payment_status"] == "overdue"), Decimal("0"))
    upcoming = [i for i in items if i["payment_status"] == "unpaid" and i["due_date"] >= today()]
    cycle_summary = {cycle: {"count": sum(1 for i in items if i["billing_cycle"] == cycle),
                             "amount": sum((Decimal(i["total_amount"]) for i in items if i["billing_cycle"] == cycle), Decimal("0"))}
                     for cycle in ("monthly", "quarterly", "yearly")}
    return {"total_schools": schools_count, "billing_enabled_schools": enabled,
        "total_invoices": len(items), "total_billed": money(billed), "amount_collected": money(collected),
        "outstanding_amount": money(outstanding), "overdue_amount": money(overdue),
        "cycle_summary": cycle_summary, "recent_invoices": items[:8],
        "upcoming_due_invoices": sorted(upcoming, key=lambda x: x["due_date"])[:8],
        "overdue_invoices": [i for i in items if i["payment_status"] == "overdue"][:8]}


def _html_invoice(invoice: dict) -> str:
    school = invoice["school_snapshot"]
    supplier = invoice["supplier_snapshot"]
    rows = [("Billable students", str(invoice["student_count"])),
        (f"Monthly rate per student × {invoice['billing_months']} month(s)", f"₹{invoice['per_student_monthly_rate']}"),
        ("Effective monthly charge", f"₹{invoice['monthly_charge']}"),
        ("Taxable amount", f"₹{invoice['taxable_amount']}"),]
    if invoice["gst_type"] == "intra":
        rows += [(f"CGST ({invoice['cgst_rate']}%)", f"₹{invoice['cgst_amount']}"), (f"SGST ({invoice['sgst_rate']}%)", f"₹{invoice['sgst_amount']}")]
    else:
        rows.append((f"IGST ({invoice['igst_rate']}%)", f"₹{invoice['igst_amount']}"))
    trs = "".join(f"<tr><td>{escape(label)}</td><td>{escape(value)}</td></tr>" for label, value in rows)
    return f"""<!doctype html><html><head><meta charset='utf-8'><title>{escape(invoice['invoice_number'])}</title>
<style>@page{{size:A4;margin:18mm}}body{{font:14px Arial,sans-serif;color:#152238}}header{{display:flex;justify-content:space-between;border-bottom:2px solid #087e8b;padding-bottom:18px}}h1{{font-size:26px}}.grid{{display:grid;grid-template-columns:1fr 1fr;gap:24px;margin:22px 0}}table{{width:100%;border-collapse:collapse}}td{{padding:10px;border-bottom:1px solid #d8e2ec}}td:last-child{{text-align:right}}.total{{font-size:18px;font-weight:bold}}button{{padding:10px 18px}}@media print{{button{{display:none}}}}</style></head><body>
<button onclick='window.print()'>Print invoice</button><header><div><h1>{escape(supplier['name'])}</h1><p>{escape(supplier['address'])}<br>{escape(supplier['state'])} · GSTIN {escape(supplier.get('gstin') or '—')}</p></div><div><h1>INVOICE</h1><b>{escape(invoice['invoice_number'])}</b><p>Invoice date: {invoice['invoice_date']}<br>Due date: {invoice['due_date']}</p></div></header>
<section class='grid'><div><b>Bill to</b><p>{escape(school['name'])}<br>{escape(school['address'])}, {escape(school['city'])}, {escape(school['state'])} {escape(school['pincode'])}<br>GSTIN: {escape(school.get('gstin') or '—')}</p></div><div><b>Billing period</b><p>{invoice['period_start']} – {invoice['period_end']}<br>Cycle: {escape(invoice['billing_cycle'].title())}<br>Status: {escape(invoice['payment_status'].title())}</p></div></section>
<table>{trs}<tr class='total'><td>Total payable</td><td>INR {invoice['total_amount']}</td></tr><tr><td>Amount paid</td><td>INR {invoice['amount_paid']}</td></tr><tr class='total'><td>Outstanding</td><td>INR {invoice['outstanding_amount']}</td></tr></table></body></html>"""


def invoice_pdf(db: Session, actor, invoice: BillingInvoice) -> bytes:
    read = invoice_read(db, actor, invoice)
    try:
        from io import BytesIO
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_RIGHT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError as exc:
        raise AppError("Invoice PDF generation is unavailable") from exc
    stream = BytesIO()
    doc = SimpleDocTemplate(stream, pagesize=A4, rightMargin=18*mm, leftMargin=18*mm, topMargin=17*mm, bottomMargin=17*mm)
    styles = getSampleStyleSheet()
    story = []
    supplier = read["supplier_snapshot"]
    school = read["school_snapshot"]
    story += [Paragraph(escape(supplier["name"]), styles["Title"]), Paragraph(escape(supplier["address"] + ", " + supplier["state"]), styles["Normal"]), Paragraph("GSTIN: " + escape(supplier.get("gstin") or "—"), styles["Normal"]), Spacer(1, 12)]
    story += [Paragraph("INVOICE", styles["Heading1"]), Paragraph("<b>Invoice:</b> " + escape(read["invoice_number"]), styles["Normal"]), Paragraph(f"<b>Invoice date:</b> {read['invoice_date']} &nbsp;&nbsp; <b>Due date:</b> {read['due_date']}", styles["Normal"]), Spacer(1, 12)]
    details = [[Paragraph("<b>Bill to</b>", styles["Normal"]), Paragraph("<b>Billing period</b>", styles["Normal"])],
        [Paragraph("<br/>".join(escape(str(school.get(k) or "")) for k in ("name", "address", "city", "state", "pincode")) + "<br/>GSTIN: " + escape(school.get("gstin") or "—") + "<br/>Contact: " + escape(school.get("contact") or "—") + " · " + escape(school.get("email") or "—"), styles["Normal"]),
         Paragraph(f"{read['period_start']} – {read['period_end']}<br/>{read['billing_cycle'].title()} · {read['billing_months']} month(s)<br/>Status: {read['payment_status'].title()}", styles["Normal"])]]
    info = Table(details, colWidths=[85*mm, 85*mm])
    info.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#e8f4f8")), ("VALIGN",(0,0),(-1,-1),"TOP"), ("BOX",(0,0),(-1,-1),.5,colors.HexColor("#b9ceda")), ("INNERGRID",(0,0),(-1,-1),.3,colors.HexColor("#d5e1e8")), ("PADDING",(0,0),(-1,-1),9)]))
    story += [info, Spacer(1, 18)]
    rows = [["Description", "Amount (INR)"],
        [f"Active students: {read['student_count']} × INR {read['per_student_monthly_rate']} / month", f"INR {read['student_charge']:.2f}"],
        ["Minimum monthly charge", f"INR {read['minimum_monthly_charge']:.2f}"],
        [f"Effective monthly charge × {read['billing_months']} month(s)", f"INR {read['taxable_amount']:.2f}"],
        ["Effective monthly charge", f"INR {read['monthly_charge']:.2f}"]]
    if read["gst_type"] == "intra":
        rows += [[f"CGST ({read['cgst_rate']}%)", f"INR {read['cgst_amount']:.2f}"], [f"SGST ({read['sgst_rate']}%)", f"INR {read['sgst_amount']:.2f}"]]
    else:
        rows += [[f"IGST ({read['igst_rate']}%)", f"INR {read['igst_amount']:.2f}"]]
    rows += [["Total payable", f"INR {read['total_amount']:.2f}"], ["Amount paid", f"INR {read['amount_paid']:.2f}"], ["Outstanding", f"INR {read['outstanding_amount']:.2f}"]]
    table = Table(rows, colWidths=[125*mm, 45*mm], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#087e8b")), ("TEXTCOLOR",(0,0),(-1,0),colors.white), ("ALIGN",(1,0),(1,-1),"RIGHT"), ("GRID",(0,0),(-1,-1),.35,colors.HexColor("#c7d5df")), ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f4f8fb")]), ("PADDING",(0,0),(-1,-1),8), ("FONTNAME",(0,-3),(-1,-1),"Helvetica-Bold")]))
    story.append(table)
    payments = db.query(BillingPayment).filter_by(invoice_id=invoice.invoice_id).order_by(BillingPayment.payment_date, BillingPayment.payment_id).all()
    if payments:
        story += [Spacer(1, 16), Paragraph("Payment details", styles["Heading2"])]
        payment_rows = [["Date", "Reference", "Amount (INR)"]]
        payment_rows.extend([[str(p.payment_date), escape(p.payment_reference or "—"), f"INR {Decimal(p.amount):.2f}"] for p in payments])
        payment_table = Table(payment_rows, colWidths=[32*mm, 88*mm, 50*mm], repeatRows=1)
        payment_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#e8f4f8")), ("GRID",(0,0),(-1,-1),.35,colors.HexColor("#c7d5df")), ("ALIGN",(2,0),(2,-1),"RIGHT"), ("PADDING",(0,0),(-1,-1),7)]))
        story.append(payment_table)
    doc.build(story)
    return stream.getvalue()


def invoice_print_html(db: Session, actor, invoice: BillingInvoice) -> str:
    return _html_invoice(invoice_read(db, actor, invoice))
