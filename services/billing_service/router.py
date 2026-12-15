from datetime import date

from fastapi import APIRouter, Depends, Query
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from common.database import get_db
from common.dependencies import (
    CurrentUser, require_active_master_only, require_active_role,
)
from repository import (
    add_payment, config_for, dashboard, generate_invoice, get_invoice, invoice_pdf,
    invoice_print_html, invoice_read, list_invoices, list_schools, payment_history,
    preview, save_config, save_supplier, school_payment_history, supplier_data,
)
from schemas import (
    BillingConfigWrite, Cycle, InvoiceCreate, InvoiceQuery, InvoiceStatus, PaymentCreate,
    PreviewRequest, SupplierConfigWrite,
)

router = APIRouter(prefix="/billing", tags=["billing"])
# Reads and school-scoped billing work: Master or Sub-Master, active account.
PRIVILEGED = Depends(require_active_role("master"))
# Platform-wide invoicing identity (supplier name, address, state, GSTIN and
# default GST rate) is Master-only: a Sub-Master must not be able to change the
# terms every school's invoices are issued under.
MASTER_ONLY = Depends(require_active_master_only)


@router.get("/dashboard")
def get_dashboard(db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    return dashboard(db, current_user)


@router.get("/schools")
def get_schools(db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    return list_schools(db, current_user)


@router.get("/schools/{school_id}/config")
def get_config(school_id: int, db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    return config_for(db, current_user, school_id)


@router.put("/schools/{school_id}/config")
def put_config(school_id: int, payload: BillingConfigWrite, db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    return save_config(db, current_user, school_id, payload)


@router.post("/schools/{school_id}/preview")
def post_preview(school_id: int, period: PreviewRequest, db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    return preview(db, current_user, school_id, period.period_start, period.model_dump(exclude={"period_start"}, exclude_none=True))


@router.get("/schools/{school_id}/payments")
def get_school_payments(
    school_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED,
):
    return school_payment_history(db, current_user, school_id, page, page_size)


@router.get("/supplier")
def get_supplier(db: Session = Depends(get_db), current_user: CurrentUser = MASTER_ONLY):
    return supplier_data(db)


@router.put("/supplier")
def put_supplier(payload: SupplierConfigWrite, db: Session = Depends(get_db), current_user: CurrentUser = MASTER_ONLY):
    return save_supplier(db, current_user, payload)


@router.get("/invoices")
def get_invoices(
    school_id: int | None = Query(default=None, gt=0),
    cycle: Cycle | None = None,
    status: InvoiceStatus | None = None,
    invoice_from: date | None = None,
    invoice_to: date | None = None,
    period_from: date | None = None,
    period_to: date | None = None,
    due_from: date | None = None,
    due_to: date | None = None,
    overdue: bool = False,
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED,
):
    # FastAPI validates these typed parameters, so an unsupported cycle/status
    # or a malformed date is rejected with 422 at the boundary instead of
    # raising a pydantic ValidationError inside the handler (which would be a 500).
    query = InvoiceQuery(school_id=school_id, cycle=cycle, status=status,
        invoice_from=invoice_from, invoice_to=invoice_to,
        period_from=period_from, period_to=period_to,
        due_from=due_from, due_to=due_to, overdue=overdue,
        search=search, page=page, page_size=page_size)
    return list_invoices(db, current_user, query)


@router.post("/invoices", status_code=201)
def post_invoice(payload: InvoiceCreate, db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    return generate_invoice(db, current_user, payload)


@router.get("/invoices/{invoice_id}")
def get_invoice_detail(invoice_id: int, db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    invoice = get_invoice(db, current_user, invoice_id)
    return invoice_read(db, current_user, invoice)


@router.get("/invoices/{invoice_id}/pdf")
def get_invoice_pdf(invoice_id: int, db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    invoice = get_invoice(db, current_user, invoice_id)
    content = invoice_pdf(db, current_user, invoice)
    return Response(content, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{invoice.invoice_number.replace("/", "-")}.pdf"',
        "Cache-Control": "private, no-store",
    })


@router.get("/invoices/{invoice_id}/print", response_class=HTMLResponse)
def get_invoice_print(invoice_id: int, db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    invoice = get_invoice(db, current_user, invoice_id)
    return HTMLResponse(invoice_print_html(db, current_user, invoice), headers={"Cache-Control": "private, no-store"})


@router.get("/invoices/{invoice_id}/payments")
def get_payments(invoice_id: int, db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    return payment_history(db, current_user, invoice_id)


@router.post("/invoices/{invoice_id}/payments", status_code=201)
def post_payment(invoice_id: int, payload: PaymentCreate, db: Session = Depends(get_db), current_user: CurrentUser = PRIVILEGED):
    return add_payment(db, current_user, invoice_id, payload)
