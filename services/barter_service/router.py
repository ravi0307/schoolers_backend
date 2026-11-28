"""Parent barter REST API.

All routes require a parent token and take school scope from the token via
`require_school_scope`; no client-supplied school id is ever accepted. The
plain `/barter` routes at the bottom are kept for existing callers and seed
data, and delegate to the same guarded repository functions.
"""
from datetime import date

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from common.database import SessionLocal, get_db
from common.dependencies import CurrentUser, require_role, require_school_scope
from common.exceptions import AppError
from common.storage import media_type_for_filename
import repository as repo
from schemas import (
    CATEGORIES, CONDITIONS, LISTING_TYPES, REQUEST_TYPES,
    BarterCreate, BarterList, BarterRead, BarterSummary, BarterUpdate,
    CounterUpdate, FavouriteRead, ImageRead, InquiryCreate, InquiryRead,
    InquiryReply, ListingStatusUpdate, ReportCreate, RequestCreate,
    TransactionList, TransactionRead,
    normalize_legacy_create_payload, normalize_legacy_update_payload,
)
try:  # the service runs with its own directory on PYTHONPATH
    from uploads import read_upload_limited
except ModuleNotFoundError:  # imported from the repository root by tests
    from services.barter_service.uploads import read_upload_limited

router = APIRouter(prefix="/barter", tags=["barter"])

PARENT = Depends(require_role("parent"))
SCHOOL = Depends(require_school_scope)


def _parent_scope(user: CurrentUser = PARENT, school_id: int = SCHOOL):
    return school_id, user


# ---------------------------------------------------------------------------
# Static catalogue routes (declared before id routes)
# ---------------------------------------------------------------------------
@router.get("/categories")
def list_categories(user: CurrentUser = PARENT):
    return [{"id": key, "label": key.replace("_", " ").title()} for key in CATEGORIES]


@router.get("/conditions")
def list_conditions(user: CurrentUser = PARENT):
    return [{"id": key, "label": key.replace("_", " ").title()} for key in CONDITIONS]


@router.get("/listing-types")
def list_listing_types(user: CurrentUser = PARENT):
    return [{"id": key, "label": key.title()} for key in LISTING_TYPES]


@router.get("/request-types")
def list_request_types(user: CurrentUser = PARENT):
    return [{"id": key, "label": key.title()} for key in REQUEST_TYPES]


@router.get("/summary", response_model=BarterSummary)
def barter_summary(db: Session = Depends(get_db), scope=Depends(_parent_scope)):
    school_id, user = scope
    return repo.summary(db, school_id, user)


@router.get("/listings", response_model=BarterList)
def list_listings(
    search: str | None = Query(default=None),
    category: str | None = Query(default=None),
    listing_type: str | None = Query(default=None),
    condition: str | None = Query(default=None),
    min_price: float | None = Query(default=None),
    max_price: float | None = Query(default=None),
    location: str | None = Query(default=None),
    availability: str | None = Query(default=None),
    sort: str = Query(default="newest"),
    scope: str = Query(default="all"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.list_listings(
        db, school_id, user,
        search=search, category=category, listing_type=listing_type,
        condition=condition, min_price=min_price, max_price=max_price,
        location=location, availability=availability, sort=sort, scope=scope,
        page=page, page_size=page_size,
    )


@router.post("/listings", response_model=BarterRead, status_code=201)
def create_listing(
    payload: BarterCreate,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.create_listing(db, school_id, user, payload.model_dump())


@router.get("/my-listings", response_model=BarterList)
def my_listings(
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.my_listings(db, school_id, user, status=status, page=page, page_size=page_size)


# ---------------------------------------------------------------------------
# Requests and offers
# ---------------------------------------------------------------------------
@router.post("/requests", status_code=201)
def create_request(
    payload: RequestCreate,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.create_request(db, school_id, user, payload.model_dump())


@router.get("/requests/sent")
def sent_requests(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.list_requests(db, school_id, user, direction="sent", page=page, page_size=page_size)


@router.get("/requests/received")
def received_requests(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.list_requests(db, school_id, user, direction="received", page=page, page_size=page_size)


@router.patch("/requests/{request_id}/accept")
def accept_request(
    request_id: int,
    expected_revision: int | None = Query(default=None, ge=0),
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.respond_request(
        db, school_id, user, request_id, "accept",
        expected_revision=expected_revision,
    )


@router.patch("/requests/{request_id}/reject")
def reject_request(
    request_id: int,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.respond_request(db, school_id, user, request_id, "reject")


@router.patch("/requests/{request_id}/withdraw")
def withdraw_request(
    request_id: int,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.respond_request(db, school_id, user, request_id, "withdraw")


@router.patch("/requests/{request_id}/counter")
def counter_request(
    request_id: int,
    payload: CounterUpdate,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.counter_request(db, school_id, user, request_id, payload.model_dump())


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------
@router.get("/transactions", response_model=TransactionList)
def list_transactions(
    transaction_type: str | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.list_transactions(
        db, school_id, user, transaction_type=transaction_type,
        date_from=date_from, date_to=date_to, page=page, page_size=page_size,
    )


@router.get("/transactions/{transaction_id}", response_model=TransactionRead)
def get_transaction(
    transaction_id: int,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.get_transaction(db, school_id, user, transaction_id)


@router.patch("/transactions/{transaction_id}/confirm", response_model=TransactionRead)
def confirm_transaction(
    transaction_id: int,
    party: str = Query(pattern="^(seller|buyer)$"),
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.confirm_transaction(db, school_id, user, transaction_id, party)


# ---------------------------------------------------------------------------
# Favourites
# ---------------------------------------------------------------------------
@router.get("/favourites", response_model=list[FavouriteRead])
def list_favourites(db: Session = Depends(get_db), parent_scope=Depends(_parent_scope)):
    school_id, user = parent_scope
    return repo.list_favourites(db, school_id, user)


@router.post("/favourites/{listing_id}")
def add_favourite(
    listing_id: int,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.add_favourite(db, school_id, user, listing_id)


@router.delete("/favourites/{listing_id}", status_code=204)
def remove_favourite(
    listing_id: int,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    repo.remove_favourite(db, school_id, user, listing_id)


# ---------------------------------------------------------------------------
# Images — bytes in shared storage, metadata scoped to the school
# ---------------------------------------------------------------------------
@router.post("/images", response_model=list[ImageRead], status_code=201)
async def upload_images(
    files: list[UploadFile] = File(...),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    if len(files) > 8:
        raise AppError("At most 8 images can be uploaded at once")
    items = []
    for upload in files:
        content_type = upload.content_type or ""
        if not content_type.startswith("image/"):
            raise AppError("Only image files can be uploaded")
        items.append({
            "data": await read_upload_limited(upload),
            "content_type": content_type,
        })

    def persist():
        # Decoding, file writes and the commit are synchronous. Give the
        # worker its own session instead of blocking the async event loop.
        with SessionLocal() as worker_db:
            return repo.save_images(worker_db, school_id, user, items)

    # Validate and persist the whole HTTP batch in one transaction: a bad
    # second file must not leave the first file already committed. The shared
    # body cap bounds the memory used by these eight reads.
    return await run_in_threadpool(persist)


@router.get("/images/{image_id}")
def serve_image(
    image_id: int,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    path, filename = repo.image_path(db, school_id, user, image_id)
    media_type = media_type_for_filename(filename)
    # Authorization is checked on the origin request only. Prevent a browser
    # from reusing a cached image after the account's school changes, and make
    # uploaded SVGs inert so they cannot run script on the API origin.
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if media_type == "image/svg+xml":
        headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return FileResponse(path, media_type=media_type, headers=headers)


# ---------------------------------------------------------------------------
# Inquiries and reports
# ---------------------------------------------------------------------------
@router.get("/inquiries", response_model=list[InquiryRead])
def list_inquiries(db: Session = Depends(get_db), parent_scope=Depends(_parent_scope)):
    school_id, user = parent_scope
    return repo.list_inquiries(db, school_id, user)


@router.post("/inquiries", response_model=InquiryRead, status_code=201)
def create_inquiry(
    payload: InquiryCreate,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.create_inquiry(db, school_id, user, payload.model_dump())


@router.post("/inquiries/{inquiry_id}/reply", response_model=InquiryRead)
def reply_inquiry(
    inquiry_id: int,
    payload: InquiryReply,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.reply_inquiry(db, school_id, user, inquiry_id, payload.body)


@router.patch("/inquiries/{inquiry_id}/close", response_model=InquiryRead)
def close_inquiry(
    inquiry_id: int,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.close_inquiry(db, school_id, user, inquiry_id)


@router.post("/reports", status_code=201)
def create_report(
    payload: ReportCreate,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.create_report(db, school_id, user, payload.model_dump())


# ---------------------------------------------------------------------------
# Single listing routes
# ---------------------------------------------------------------------------
@router.get("/listings/{listing_id}", response_model=BarterRead)
def get_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.get_listing(db, school_id, user, listing_id)


@router.patch("/listings/{listing_id}", response_model=BarterRead)
def update_listing(
    listing_id: int,
    payload: BarterUpdate,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.update_listing(db, school_id, user, listing_id, payload.model_dump(exclude_unset=True))


@router.patch("/listings/{listing_id}/status", response_model=BarterRead)
def set_listing_status(
    listing_id: int,
    payload: ListingStatusUpdate,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    return repo.set_listing_status(db, school_id, user, listing_id, payload.status)


@router.delete("/listings/{listing_id}", status_code=204)
def delete_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    repo.delete_listing(db, school_id, user, listing_id)


# ---------------------------------------------------------------------------
# Legacy routes — kept for seed data and existing integrations
# ---------------------------------------------------------------------------
@router.get("", response_model=list[BarterRead])
def legacy_list_listings(db: Session = Depends(get_db), parent_scope=Depends(_parent_scope)):
    school_id, user = parent_scope
    return repo.legacy_active_listings(db, school_id, user)


@router.post("", response_model=BarterRead, status_code=201)
def legacy_create_listing(
    payload: dict,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    data = normalize_legacy_create_payload(payload)
    return repo.create_listing(db, school_id, user, data)


@router.patch("/{listing_id}", response_model=BarterRead)
def legacy_update_listing(
    listing_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    data = normalize_legacy_update_payload(payload)
    return repo.update_listing(db, school_id, user, listing_id, data)


@router.delete("/{listing_id}", status_code=204)
def legacy_delete_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    parent_scope=Depends(_parent_scope),
):
    school_id, user = parent_scope
    repo.delete_listing(db, school_id, user, listing_id)
