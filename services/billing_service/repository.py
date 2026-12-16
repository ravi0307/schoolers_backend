from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from html import escape
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from common.authz import is_master_like
from common.email import enqueue_billing_invoice_email
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError
from common.models import (
    BillingAuditLog, BillingInvoice, BillingInvoiceSequence, BillingPayment,
    BillingSupplierConfig, School, SchoolBillingConfig, Student,
)
from schemas import (
    BillingConfigWrite, InvoiceCreate, InvoiceQuery, PaymentCreate, SupplierConfigWrite,
    gstin_is_valid,
)

MONEY = Decimal("0.01")
HUNDRED = Decimal("100")
MINIMUM_MONTHLY = Decimal("1000.00")
DEFAULT_RATE = Decimal("10.00")
DEFAULT_GST = Decimal("18.00")
# Column limits from common/models.py: the *_snapshot and monthly charge columns
# are NUMERIC(12,2), the taxable/total/gst columns are NUMERIC(14,2). A rate is
# accepted at request time but the multiplied amount must still fit.
MAX_SNAPSHOT_AMOUNT = Decimal("9999999999.99")
MAX_TOTAL_AMOUNT = Decimal("999999999999.99")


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


def school_for(db: Session, actor, school_id: int, lock: bool = False, require_active: bool = True) -> School:
    """Resolve a school the actor may bill, or raise 404.

    ``require_active`` stays True for configuration, previews and new invoices.
    Historical billing (invoice detail, PDF, print, payments) passes False so a
    school that was later deactivated keeps its invoices reachable.

    Billing scope uses ``billing_owner_user_id`` (separate from operational
    ``created_by_user_id``) so a billing handoff does not grant portal access.
    """
    query = db.query(School).filter(School.school_id == school_id)
    if require_active:
        query = query.filter(School.is_active.is_(True))
    if not is_master_like(actor.role):
        # Non-privileged roles are denied by the router before reaching here.
        raise ForbiddenError("Billing is restricted to Master and Submaster users")
    if actor.role == "submaster":
        query = query.filter(School.billing_owner_user_id == actor.user_id)
    if lock:
        query = query.with_for_update()
    school = query.first()
    if school is None:
        # Use a 404 for inaccessible schools to avoid disclosing their existence.
        raise NotFoundError("School not found")
    return school


def scoped_school_ids(db: Session, actor, active_only: bool = False) -> list[int]:
    """School ids the actor may bill.

    ``active_only`` is used for configuration and school counts. Invoice
    listing and dashboard totals leave it False so retained invoices of
    deactivated (soft-deleted) schools stay visible and payable.

    Billing scope uses ``billing_owner_user_id`` (separate from operational
    ``created_by_user_id``) so a billing handoff does not grant portal access.
    """
    query = db.query(School.school_id)
    if active_only:
        query = query.filter(School.is_active.is_(True))
    if actor.role == "submaster":
        query = query.filter(School.billing_owner_user_id == actor.user_id)
    return [row[0] for row in query.all()]


def _config_versions(db: Session, school_id: int, on_date: date | None = None):
    query = db.query(SchoolBillingConfig).filter_by(school_id=school_id)
    if on_date is not None:
        query = query.filter(SchoolBillingConfig.effective_from <= on_date)
    return query.order_by(SchoolBillingConfig.effective_from.desc(), SchoolBillingConfig.config_id.desc())


def latest_config(db: Session, school_id: int) -> SchoolBillingConfig | None:
    """Most recently scheduled (or effective) configuration, newest first."""
    return _config_versions(db, school_id).first()


def config_version_for(db: Session, school_id: int, on_date: date) -> SchoolBillingConfig | None:
    """Configuration in force for ``on_date`` (a scheduled future row is ignored)."""
    return _config_versions(db, school_id, on_date).first()


def current_month_start(on_date: date | None = None) -> date:
    return (on_date or today()).replace(day=1)


def _effective_configs(db: Session, school_ids: list[int],
                       on_date: date | None = None) -> dict[int, SchoolBillingConfig]:
    """Newest configuration in force by ``on_date`` per school, in one query.

    A version scheduled for a later month is deliberately excluded: the school
    list and the dashboard describe the terms that apply now, not the ones that
    will apply next month.
    """
    if not school_ids:
        return {}
    rows = (db.query(SchoolBillingConfig)
            .filter(SchoolBillingConfig.school_id.in_(school_ids),
                    SchoolBillingConfig.effective_from <= current_month_start(on_date))
            .order_by(SchoolBillingConfig.school_id, SchoolBillingConfig.effective_from.desc(),
                      SchoolBillingConfig.config_id.desc())
            .all())
    effective: dict[int, SchoolBillingConfig] = {}
    for row in rows:
        effective.setdefault(row.school_id, row)
    return effective


def list_schools(db: Session, actor) -> list[dict]:
    """Active schools the actor may bill.

    Uses ``billing_owner_user_id`` (not ``created_by_user_id``) so a billing
    handoff from Sub-Master A to B is reflected immediately in the list.
    """
    # Read the authorized school, active student count, and effective pricing
    # in one statement. This keeps a billing-owner handoff from authorizing a
    # school in one query and then loading its protected billing data later.
    config_filter = SchoolBillingConfig.school_id == School.school_id
    config_filter &= SchoolBillingConfig.effective_from <= current_month_start(today())

    def effective_config_value(column):
        return (select(column).where(config_filter)
                .order_by(SchoolBillingConfig.effective_from.desc(),
                          SchoolBillingConfig.config_id.desc())
                .limit(1).correlate(School).scalar_subquery())

    active_student_count = (select(func.count(Student.student_id))
                            .where(Student.school_id == School.school_id,
                                   Student.is_active.is_(True))
                            .correlate(School).scalar_subquery())
    query = db.query(
        School,
        active_student_count.label("active_student_count"),
        effective_config_value(SchoolBillingConfig.per_student_monthly_rate).label("effective_rate"),
        effective_config_value(SchoolBillingConfig.is_enabled).label("effective_enabled"),
        effective_config_value(SchoolBillingConfig.billing_cycle).label("effective_cycle"),
    ).filter(School.is_active.is_(True))
    if actor.role == "submaster":
        query = query.filter(School.billing_owner_user_id == actor.user_id)
    rows = query.order_by(School.name, School.school_id).all()
    result = []
    for school, count, configured_rate, billing_enabled, billing_cycle in rows:
        rate = Decimal(configured_rate) if configured_rate is not None else DEFAULT_RATE
        # Invoice calculation always applies the fixed minimum, regardless of
        # older configuration rows that may contain a different stored value.
        minimum = MINIMUM_MONTHLY
        try:
            monthly_estimate = money(max(minimum, Decimal(count) * rate))
            estimate_available = monthly_estimate <= MAX_SNAPSHOT_AMOUNT
        except ArithmeticError:
            estimate_available = False
            monthly_estimate = None
        if not estimate_available:
            monthly_estimate = None
        result.append({
            "school_id": school.school_id, "name": school.name, "city": school.city,
            "state": school.state, "status": school.status,
            "student_count": count,
            "per_student_monthly_rate": rate,
            "estimated_monthly_charge": monthly_estimate,
            "estimate_unavailable_reason": (
                None if estimate_available else "Calculated monthly charge exceeds the supported invoice amount range"
            ),
            "minimum_monthly_charge": minimum,
            "billing_enabled": billing_enabled if billing_enabled is not None else True,
            "billing_cycle": billing_cycle or "monthly",
        })
    return result


def config_for(db: Session, actor, school_id: int) -> dict:
    school = school_for(db, actor, school_id)
    config = latest_config(db, school_id)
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
    old = config_for(db, actor, school_id)
    now = today()
    # A change always takes effect on the first day of the next month. The row
    # for that month is created/updated, so the version in force today (and any
    # earlier one) is preserved for current and historical billing periods.
    effective_from = date(now.year + (now.month == 12), now.month % 12 + 1, 1)
    config = (db.query(SchoolBillingConfig)
              .filter_by(school_id=school_id, effective_from=effective_from)
              .with_for_update().first())
    if config is None:
        # Initialize from the preceding effective configuration (period-pure),
        # so omitted settings carry forward. If no preceding config exists,
        # fall back to defaults.
        prior = config_version_for(db, school_id, effective_from - timedelta(days=1))
        if prior:
            config = SchoolBillingConfig(
                school_id=school_id,
                effective_from=effective_from,
                billing_cycle=prior.billing_cycle,
                billing_months=prior.billing_months,
                per_student_monthly_rate=prior.per_student_monthly_rate,
                minimum_monthly_charge=MINIMUM_MONTHLY,
                gst_rate=prior.gst_rate,
                is_enabled=prior.is_enabled,
                created_by=actor.user_id,
            )
        else:
            config = SchoolBillingConfig(
                school_id=school_id,
                effective_from=effective_from,
                billing_cycle="monthly",
                billing_months=1,
                per_student_monthly_rate=DEFAULT_RATE,
                minimum_monthly_charge=MINIMUM_MONTHLY,
                gst_rate=None,
                is_enabled=True,
                created_by=actor.user_id,
            )
        db.add(config)
    # Only assign what the request actually carried: an omitted gst_rate must not
    # clear an existing override, and an omitted is_enabled must not re-enable
    # billing on a scheduled row.
    assigned = payload.model_dump(mode="json", exclude_unset=True)
    for field in ("billing_cycle", "billing_months", "per_student_monthly_rate", "gst_rate", "is_enabled"):
        if field in assigned:
            setattr(config, field, getattr(payload, field))
    config.minimum_monthly_charge = MINIMUM_MONTHLY
    config.updated_by = actor.user_id
    # The audit entry records the values that were written, including defaults
    # applied to a brand-new scheduled row.
    written = {
        "billing_cycle": config.billing_cycle,
        "billing_months": config.billing_months,
        "per_student_monthly_rate": str(config.per_student_monthly_rate),
        "gst_rate": str(config.gst_rate) if config.gst_rate is not None else None,
        "is_enabled": config.is_enabled,
        "minimum_monthly_charge": str(MINIMUM_MONTHLY),
        "effective_from": effective_from.isoformat(),
    }
    # Only touch the school GSTIN when the request actually carries the field,
    # so editing rates does not silently clear it. An explicit null still clears.
    if "school_gstin" in payload.model_fields_set:
        school.gstin = payload.school_gstin
        written["school_gstin"] = school.gstin
    audit(db, actor, "school_config_updated", school_id, old=old, new=written)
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


def _configuration(db: Session, school: School, on_date: date, allow_disabled=False):
    # Only the version in force for this billing period applies: a change
    # scheduled for a later month must not leak into an earlier period. When the
    # school has no version yet for the period (its first configuration is still
    # scheduled), the documented defaults apply, exactly as they did before any
    # configuration existed.
    config = config_version_for(db, school.school_id, on_date)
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


def _supplier_state_code(supplier: BillingSupplierConfig | None) -> str | None:
    """State code for the supplier: the explicit code, else its GSTIN prefix."""
    if supplier is None:
        return None
    explicit = (supplier.supplier_state_code or "").strip()
    if explicit:
        return explicit
    gstin = (supplier.supplier_gstin or "").strip().upper()
    if gstin and gstin_is_valid(gstin):
        return gstin[:2]
    return None


def _calculation(db: Session, school: School, start: date, require_effective=True, overrides=None) -> dict:
    config, supplier, cycle, months, rate, minimum, gst_rate = _configuration(
        db, school, start, allow_disabled=not require_effective
    )
    overrides = overrides or {}
    cycle = overrides.get("billing_cycle") or cycle
    months = overrides.get("billing_months") or {"monthly": 1, "quarterly": 3, "yearly": 12}[cycle]
    rate = Decimal(str(overrides.get("per_student_monthly_rate", rate)))
    gst_rate = Decimal(str(overrides.get("gst_rate", gst_rate)))
    if start.day != 1:
        raise AppError("Billing periods must start on the first day of a month")
    try:
        end = add_months(start, months) - timedelta(days=1)
    except (ValueError, OverflowError) as exc:
        raise AppError("Billing period is outside the supported date range") from exc
    student_count = db.query(func.count(Student.student_id)).filter(
        Student.school_id == school.school_id, Student.is_active.is_(True)
    ).scalar() or 0
    student_charge = money(Decimal(student_count) * rate)
    monthly_charge = max(minimum, student_charge)
    taxable = money(monthly_charge * months)
    total_gst = money(taxable * gst_rate / HUNDRED)
    total_amount = taxable + total_gst
    # Rates are validated on their own column precision; the multiplied amounts
    # must also fit the snapshot/total columns or the insert would fail later.
    if (student_charge > MAX_SNAPSHOT_AMOUNT or monthly_charge > MAX_SNAPSHOT_AMOUNT
            or taxable > MAX_TOTAL_AMOUNT or total_amount > MAX_TOTAL_AMOUNT):
        raise AppError("The calculated billing amount is outside the supported range")
    same_state = school.state.strip().casefold() == supplier.supplier_state.strip().casefold()
    state_code = _supplier_state_code(supplier)
    if school.gstin and state_code:
        same_state = school.gstin[:2] == state_code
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
        "igst_amount": igst, "total_gst": total_gst, "total_amount": total_amount,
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
    if school.primary_email:
        enqueue_billing_invoice_email(
            invoice_id=invoice.invoice_id,
            invoice_number=invoice.invoice_number,
            school_name=school.name,
            recipients=[school.primary_email],
            invoice_date=invoice.invoice_date,
            period_start=invoice.period_start,
            period_end=invoice.period_end,
            due_date=invoice.due_date,
            total_amount=invoice.total_amount,
            db=db,
        )
    audit(db, actor, "invoice_generated", school.school_id, invoice.invoice_id,
          new={"invoice_number": number, "period_start": values["period_start"].isoformat(), "period_end": values["period_end"].isoformat(), "total_amount": str(values["total_amount"])})
    db.commit()
    db.refresh(invoice)
    return invoice_read(db, actor, invoice)


def _valid_gstin(value: str) -> bool:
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
    # Historical record: a school deactivated after the invoice was issued must
    # still be able to show, print and download it.
    school_for(db, actor, invoice.school_id, require_active=False)
    return _invoice_payload(invoice, paid_amount(db, invoice.invoice_id))


def _invoice_payload(invoice: BillingInvoice, paid: Decimal, on_date: date | None = None) -> dict:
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
        "payment_status": payment_status(invoice, paid, on_date),
        "school_snapshot": invoice.school_snapshot, "supplier_snapshot": invoice.supplier_snapshot,
        "created_at": invoice.created_at,
    }


def get_invoice(db: Session, actor, invoice_id: int) -> BillingInvoice:
    invoice = db.query(BillingInvoice).filter_by(invoice_id=invoice_id).first()
    if invoice is None:
        raise NotFoundError("Invoice not found")
    # Historical billing access: authorization follows the retained school and
    # its ownership, not whether the school is still active.
    school_for(db, actor, invoice.school_id, require_active=False)
    return invoice


def _paid_totals(db: Session, school_ids: list[int]):
    """Per-invoice paid amount aggregated in SQL, scoped to the actor's schools.

    The aggregate joins payments to the authorized invoices before grouping, so
    a single-school request never scans payments that belong to other schools.
    """
    return (db.query(BillingPayment.invoice_id.label("invoice_id"),
                     func.sum(BillingPayment.amount).label("paid"))
            .join(BillingInvoice, BillingInvoice.invoice_id == BillingPayment.invoice_id)
            .filter(BillingInvoice.school_id.in_(school_ids))
            .group_by(BillingPayment.invoice_id).subquery())


def _invoice_rows(db: Session, school_ids: list[int]):
    """Invoice rows joined with their paid total, so no per-invoice queries run."""
    paid = _paid_totals(db, school_ids)
    paid_col = func.coalesce(paid.c.paid, 0)
    query = (db.query(BillingInvoice, paid_col.label("paid"))
             .outerjoin(paid, paid.c.invoice_id == BillingInvoice.invoice_id)
             .filter(BillingInvoice.school_id.in_(school_ids)))
    return query, paid_col


def _amount(value) -> Decimal:
    return money(Decimal(str(value))) if value is not None else Decimal("0.00")


def list_invoices(db: Session, actor, query: InvoiceQuery) -> dict:
    ids = scoped_school_ids(db, actor)
    empty = {"items": [], "total": 0, "page": query.page, "page_size": query.page_size}
    if not ids:
        return empty
    # One date for both the SQL status predicates and the serialized payload, so
    # a request that crosses midnight cannot return rows its own filter excludes.
    today_value = today()
    rows, paid_col = _invoice_rows(db, ids)
    total_col = BillingInvoice.total_amount
    if query.school_id is not None:
        if query.school_id not in ids:
            raise NotFoundError("School not found")
        rows = rows.filter(BillingInvoice.school_id == query.school_id)
    if query.cycle:
        rows = rows.filter(BillingInvoice.billing_cycle == query.cycle)
    if query.invoice_from:
        rows = rows.filter(BillingInvoice.invoice_date >= query.invoice_from)
    if query.invoice_to:
        rows = rows.filter(BillingInvoice.invoice_date <= query.invoice_to)
    if query.period_from:
        rows = rows.filter(BillingInvoice.period_end >= query.period_from)
    if query.period_to:
        rows = rows.filter(BillingInvoice.period_start <= query.period_to)
    if query.due_from:
        rows = rows.filter(BillingInvoice.due_date >= query.due_from)
    if query.due_to:
        rows = rows.filter(BillingInvoice.due_date <= query.due_to)
    if query.search:
        term = f"%{query.search.strip()}%"
        rows = rows.filter(or_(BillingInvoice.invoice_number.ilike(term), BillingInvoice.school_snapshot["name"].as_string().ilike(term), BillingInvoice.school_snapshot["gstin"].as_string().ilike(term)))
    # Derive payment status in SQL instead of loading every invoice and its
    # payments: paid when the recorded total covers the invoice, overdue when a
    # balance remains past the due date, unpaid otherwise.
    is_paid = paid_col >= total_col
    is_overdue = and_(paid_col < total_col, BillingInvoice.due_date < today_value)
    is_unpaid = and_(paid_col < total_col, BillingInvoice.due_date >= today_value)
    if query.overdue:
        rows = rows.filter(is_overdue)
    if query.status == "paid":
        rows = rows.filter(is_paid)
    elif query.status == "overdue":
        rows = rows.filter(is_overdue)
    elif query.status == "unpaid":
        rows = rows.filter(is_unpaid)
    total = rows.order_by(None).count()
    offset = (query.page - 1) * query.page_size
    # A page beyond the result set is simply empty; never send an offset the
    # database cannot represent as an integer.
    if offset >= total:
        return {"items": [], "total": total, "page": query.page, "page_size": query.page_size}
    page_rows = (rows.order_by(BillingInvoice.invoice_date.desc(), BillingInvoice.invoice_id.desc())
                 .offset(offset).limit(query.page_size).all())
    items = [_invoice_payload(invoice, _amount(paid), today_value) for invoice, paid in page_rows]
    return {"items": items, "total": total, "page": query.page, "page_size": query.page_size}


def add_payment(db: Session, actor, invoice_id: int, payload: PaymentCreate) -> dict:
    # Lock the school first (consistent order: school then invoice) so this
    # serializes with assign_owner which also locks the school row.
    invoice = db.query(BillingInvoice).filter_by(invoice_id=invoice_id).first()
    if invoice is None:
        raise NotFoundError("Invoice not found")
    # Authorization: check the actor's scope while holding the school lock.
    # This prevents a race where assign_owner transfers ownership between the
    # check and the payment commit.
    school = (
        db.query(School)
        .filter(School.school_id == invoice.school_id)
        .with_for_update()
        .first()
    )
    if school is None:
        raise NotFoundError("Invoice not found")
    if actor.role == "submaster" and school.billing_owner_user_id != actor.user_id:
        raise NotFoundError("Invoice not found")
    # Now lock the invoice for the payment update.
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
    # Normalize whitespace-only references to None before duplicate detection
    # and insertion, so "   " behaves like an omitted reference.
    reference = payload.payment_reference.strip() if payload.payment_reference else None
    if reference == "":
        reference = None
    # A reference identifies a submission, so only a referenced payment can be a
    # retry. Two separate cash payments of the same amount on the same day are
    # legitimate and must both be recorded.
    if reference:
        duplicate = db.query(BillingPayment.payment_id).filter(
            BillingPayment.invoice_id == invoice_id,
            BillingPayment.payment_date == payload.payment_date,
            BillingPayment.amount == amount,
            BillingPayment.payment_reference == reference,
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


def school_payment_history(db: Session, actor, school_id: int, page: int = 1, page_size: int = 25) -> dict:
    """Payment ledger for one authorized school, newest receipts first."""
    school_query = db.query(School.school_id).filter(School.school_id == school_id)
    if actor.role == "submaster":
        school_query = school_query.filter(School.billing_owner_user_id == actor.user_id)
    # Keep a handoff from committing between the ownership check and the
    # ledger reads. PostgreSQL holds this row lock until the request transaction
    # ends; all subsequent count/page statements remain owner-scoped as well.
    authorized_school = school_query.with_for_update().first()
    if authorized_school is None:
        raise NotFoundError("School not found")
    query = (db.query(BillingPayment, BillingInvoice.invoice_number)
             .join(BillingInvoice, BillingInvoice.invoice_id == BillingPayment.invoice_id)
             .filter(BillingInvoice.school_id == school_query.scalar_subquery()))
    total = query.count()
    offset = (page - 1) * page_size
    rows = [] if offset >= total else (
        query.order_by(BillingPayment.payment_date.desc(), BillingPayment.payment_id.desc())
        .offset(offset).limit(page_size).all()
    )
    return {"school_id": school_id, "items": [{
        "payment_id": payment.payment_id, "invoice_id": payment.invoice_id,
        "invoice_number": invoice_number, "amount": payment.amount,
        "payment_date": payment.payment_date, "payment_reference": payment.payment_reference,
        "remarks": payment.remarks, "recorded_by": payment.recorded_by,
        "created_at": payment.created_at,
    } for payment, invoice_number in rows], "total": total, "page": page, "page_size": page_size}


def dashboard(db: Session, actor) -> dict:
    active_ids = scoped_school_ids(db, actor, active_only=True)
    ids = scoped_school_ids(db, actor)
    schools_count = len(active_ids)
    configs = _effective_configs(db, active_ids)
    enabled = sum(1 for school_id in active_ids if school_id not in configs or configs[school_id].is_enabled)
    zero = {"total_schools": schools_count, "billing_enabled_schools": enabled,
            "total_invoices": 0, "total_billed": Decimal("0.00"), "amount_collected": Decimal("0.00"),
            "outstanding_amount": Decimal("0.00"), "overdue_amount": Decimal("0.00"),
            "cycle_summary": {cycle: {"count": 0, "amount": Decimal("0.00")} for cycle in ("monthly", "quarterly", "yearly")},
            "recent_invoices": [], "upcoming_due_invoices": [], "overdue_invoices": []}
    if not ids:
        return zero
    # One date for the aggregates, the row selection and the serialized statuses.
    today_value = today()
    rows, paid_col = _invoice_rows(db, ids)
    total_col = BillingInvoice.total_amount
    is_overdue = and_(paid_col < total_col, BillingInvoice.due_date < today_value)
    # Totals are aggregated in SQL over the authorized invoices instead of
    # building a response object (and payment query) for every invoice.
    invoice_count, billed, collected, outstanding, overdue = (
        rows.with_entities(
            func.count(BillingInvoice.invoice_id),
            func.coalesce(func.sum(total_col), 0),
            func.coalesce(func.sum(paid_col), 0),
            func.coalesce(func.sum(case((paid_col < total_col, total_col - paid_col), else_=0)), 0),
            func.coalesce(func.sum(case((is_overdue, total_col - paid_col), else_=0)), 0),
        ).order_by(None).one()
    )
    if not invoice_count:
        return zero
    cycle_summary = {cycle: {"count": 0, "amount": Decimal("0.00")} for cycle in ("monthly", "quarterly", "yearly")}
    for cycle, count, amount in (rows.with_entities(BillingInvoice.billing_cycle, func.count(BillingInvoice.invoice_id),
                                                    func.coalesce(func.sum(total_col), 0))
                                 .order_by(None).group_by(BillingInvoice.billing_cycle).all()):
        cycle_summary[cycle] = {"count": count, "amount": money(amount)}
    def payloads(query, limit=8):
        return [_invoice_payload(invoice, _amount(paid), today_value) for invoice, paid in query.limit(limit).all()]
    recent = payloads(rows.order_by(BillingInvoice.invoice_date.desc(), BillingInvoice.invoice_id.desc()))
    upcoming = payloads(rows.filter(paid_col < total_col, BillingInvoice.due_date >= today_value)
                        .order_by(BillingInvoice.due_date, BillingInvoice.invoice_id))
    overdue_rows = payloads(rows.filter(is_overdue).order_by(BillingInvoice.due_date, BillingInvoice.invoice_id))
    return {"total_schools": schools_count, "billing_enabled_schools": enabled,
        "total_invoices": invoice_count, "total_billed": money(Decimal(str(billed))),
        "amount_collected": money(Decimal(str(collected))), "outstanding_amount": money(Decimal(str(outstanding))),
        "overdue_amount": money(Decimal(str(overdue))),
        "cycle_summary": cycle_summary, "recent_invoices": recent,
        "upcoming_due_invoices": upcoming, "overdue_invoices": overdue_rows}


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
        cell = ParagraphStyle("reference", parent=styles["Normal"], splitLongWords=True)
        payment_rows = [["Date", "Reference", "Amount (INR)"]]
        payment_rows.extend([
            [str(p.payment_date), Paragraph(escape(p.payment_reference or "—"), cell), f"INR {Decimal(p.amount):.2f}"]
            for p in payments
        ])
        payment_table = Table(payment_rows, colWidths=[32*mm, 88*mm, 50*mm], repeatRows=1)
        payment_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#e8f4f8")), ("GRID",(0,0),(-1,-1),.35,colors.HexColor("#c7d5df")), ("ALIGN",(2,0),(2,-1),"RIGHT"), ("VALIGN",(0,0),(-1,-1),"TOP"), ("PADDING",(0,0),(-1,-1),7)]))
        story.append(payment_table)
    doc.build(story)
    return stream.getvalue()


def invoice_print_html(db: Session, actor, invoice: BillingInvoice) -> str:
    return _html_invoice(invoice_read(db, actor, invoice))
