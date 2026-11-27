"""Data access for the school-scoped parent barter marketplace.

Every public function takes the school id resolved by `require_school_scope`
from the signed token and re-resolves the parent behind that token. Listing
ids are only ever looked up together with that school id, so a parent in one
school cannot read, mutate or transact on another school's data even by
passing a different id in the request.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.config import settings
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError
from common.models import (
    BarterFavourite,
    BarterImage,
    BarterInquiry,
    BarterListing,
    BarterReport,
    BarterRequest,
    BarterTransaction,
    Parent,
    School,
    User,
)
from common.parent_notifications import resolve_parent_user
from common.storage import ALLOWED_IMAGE_TYPES, resolve_upload_path, save_media
try:  # the service runs with its own directory on PYTHONPATH
    from uploads import validate_image_bytes

    from schemas import (
        CATEGORIES, CONDITIONS, LISTING_STATUSES, LISTING_TYPES, _price_in_range,
    )
except ModuleNotFoundError:  # imported from the repository root by tests
    from services.barter_service.uploads import validate_image_bytes

    from services.barter_service.schemas import (
        CATEGORIES, CONDITIONS, LISTING_STATUSES, LISTING_TYPES, _price_in_range,
    )

PAGE_SIZE_CAP = 100

TERMINAL_STATUSES = {"completed", "withdrawn", "expired"}
ACTIVE_STATUSES = {"active", "reserved", "draft"}
STATUS_TRANSITIONS = {
    "draft": {"active"},
    "active": {"draft", "reserved", "withdrawn", "expired"},
    # Completion is owned by the transaction workflow, not by a manual status
    # change; both parties must confirm before the listing can be completed.
    "reserved": {"active", "withdrawn"},
    "completed": set(),
    "withdrawn": {"active"},
    "expired": {"active"},
}

REQUEST_TYPE_FOR_LISTING = {
    "sale": {"purchase", "offer"},
    "exchange": {"exchange"},
    "free": {"request"},
}
TRANSACTION_TYPE_FOR_LISTING = {
    "sale": "sale",
    "exchange": "exchange",
    "free": "free",
}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _parent(db: Session, school_id: int | None, current_user):
    """Resolve the verified parent behind the request (never from the body)."""
    if school_id is None:
        raise ForbiddenError("User is not associated with a school")
    parent, _user = resolve_parent_user(
        db, current_user.user_id, school_id, current_user.linked_person_id
    )
    return parent


def _school_name(db: Session, school_id: int) -> str:
    school = db.query(School).filter(School.school_id == school_id).first()
    return school.name if school else ""


def _lock(query, db: Session):
    if db.get_bind().dialect.name == "postgresql":
        return query.with_for_update()
    return query


def _listing_row(db: Session, school_id: int, listing_id: int) -> BarterListing:
    listing = (
        db.query(BarterListing)
        .filter(
            BarterListing.school_id == school_id,
            BarterListing.listing_id == listing_id,
        )
        .first()
    )
    if not listing:
        # Deliberately the same answer for "other school" and "does not exist".
        raise NotFoundError("Listing not found")
    return listing


def _visible_listing(db: Session, school_id: int, listing_id: int) -> BarterListing:
    listing = _listing_row(db, school_id, listing_id)
    if (
        not listing.is_active
        or listing.status != "active"
        or (listing.expires_at is not None and listing.expires_at <= _now())
    ):
        raise NotFoundError("Listing is not available")
    return listing


def _owns(listing: BarterListing, user_id: int, parent_name: str | None = None) -> bool:
    """Strict owner check: a verified user id, never a display name.

    Legacy rows with no seller_user_id are read-only. Names are not unique, so
    authorizing edits by name would let one parent modify another's listing.
    """
    return listing.seller_user_id == user_id


def _owned_listing(
    db: Session, school_id: int, current_user, listing_id: int, *, locked: bool = False
):
    parent = _parent(db, school_id, current_user)
    listing = (
        _locked_listing_row(db, school_id, listing_id)
        if locked
        else _listing_row(db, school_id, listing_id)
    )
    if not _owns(listing, current_user.user_id, parent.name):
        raise ForbiddenError("Only the listing owner can do that")
    return listing, parent


def _owner_user_id(db: Session, school_id: int, listing: BarterListing) -> int:
    """Return the verified seller id, or refuse to route private traffic.

    A legacy listing with no ``seller_user_id`` has no authoritative owner:
    display names are not unique and the named parent may have left or
    changed their name. Routing a request or private inquiry by name would
    hand one family's messages to an unrelated namesake, so those operations
    stay unavailable until the listing is recreated with a verified seller.
    """
    if listing.seller_user_id is not None:
        return listing.seller_user_id
    raise ConflictError("Listing owner is not verified; ask the seller to recreate the listing")


def _images_for(db: Session, school_id: int, listing_id: int) -> list[dict]:
    rows = (
        db.query(BarterImage)
        .filter(
            BarterImage.school_id == school_id,
            BarterImage.listing_id == listing_id,
            BarterImage.is_active.is_(True),
        )
        .order_by(BarterImage.image_id)
        .all()
    )
    return [{"image_id": row.image_id, "file_url": row.file_url} for row in rows]


def _image_for_attachment(db: Session, school_id: int, user_id: int, listing_id: int, image_id: int):
    """Resolve one image the uploader may attach to this listing."""
    return (
        db.query(BarterImage)
        .filter(
            BarterImage.image_id == image_id,
            BarterImage.school_id == school_id,
            BarterImage.uploader_user_id == user_id,
            BarterImage.is_active.is_(True),
            or_(
                BarterImage.listing_id.is_(None),
                BarterImage.listing_id == listing_id,
            ),
        )
        .first()
    )


def _attach_images(
    db: Session, school_id: int, user_id: int, listing_id: int, image_ids: list[int]
) -> None:
    """Attach the desired image set, leaving images already attached intact."""
    desired = list(dict.fromkeys(image_ids or []))
    if not desired:
        return
    attached_ids = {image["image_id"] for image in _images_for(db, school_id, listing_id)}
    if len(attached_ids | set(desired)) > 8:
        raise AppError("A listing can have at most 8 images")
    for image_id in desired:
        if image_id in attached_ids:
            continue
        image = _image_for_attachment(db, school_id, user_id, listing_id, image_id)
        if not image:
            raise ForbiddenError("Image is not available for this listing")
        image.listing_id = listing_id


def _price_string(listing_type: str, amount) -> str:
    if listing_type == "free":
        return "Free"
    if listing_type == "exchange":
        return "Exchange"
    return f"₹{amount:g}" if amount is not None else "₹0"


def _valid_price(amount) -> bool:
    """Guard the NUMERIC(12, 2) column from direct repository callers too."""
    return amount is None or _price_in_range(amount)


def _valid_published_price(amount) -> bool:
    """Drafts may omit a price; a public sale listing may not."""
    return amount is not None and _valid_price(amount)


def _listing_dict(
    db: Session,
    school_id: int,
    listing: BarterListing,
    user_id: int,
    parent_name: str,
    favourite_ids: set[int] | None = None,
    school_name: str | None = None,
) -> dict:
    is_favourite = (
        listing.listing_id in favourite_ids
        if favourite_ids is not None
        else db.query(BarterFavourite)
        .filter(
            BarterFavourite.school_id == school_id,
            BarterFavourite.user_id == user_id,
            BarterFavourite.listing_id == listing.listing_id,
        )
        .first()
        is not None
    )
    return {
        "listing_id": listing.listing_id,
        "school_id": listing.school_id,
        "title": listing.title,
        "price": listing.price,
        "icon": listing.icon,
        "listed_by": listing.listed_by,
        "seller_name": listing.listed_by,
        "seller_user_id": listing.seller_user_id,
        "description": listing.description,
        "category": listing.category,
        "listing_type": listing.listing_type or "sale",
        "condition": listing.condition,
        "price_amount": float(listing.price_amount) if listing.price_amount is not None else None,
        "negotiable": bool(listing.negotiable),
        "exchange_item": listing.exchange_item,
        "exchange_preferences": listing.exchange_preferences,
        "pickup_location": listing.pickup_location,
        "availability_notes": listing.availability_notes,
        "status": listing.status or "active",
        "expires_at": _iso(listing.expires_at),
        "views": listing.views or 0,
        "created_at": _iso(listing.created_at),
        "updated_at": _iso(listing.modified_at),
        "school_name": school_name if school_name is not None else _school_name(db, school_id),
        "images": _images_for(db, school_id, listing.listing_id),
        "is_favourite": is_favourite,
        "is_own": _owns(listing, user_id, parent_name),
    }


# ---------------------------------------------------------------------------
# Marketplace
# ---------------------------------------------------------------------------
def list_listings(
    db: Session,
    school_id: int,
    current_user,
    *,
    search: str | None = None,
    category: str | None = None,
    listing_type: str | None = None,
    condition: str | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
    location: str | None = None,
    availability: str | None = None,
    sort: str = "newest",
    page: int = 1,
    page_size: int = 10,
    scope: str = "all",
) -> dict:
    parent = _parent(db, school_id, current_user)
    query = db.query(BarterListing).filter(BarterListing.school_id == school_id)
    if scope == "requests":
        requested = (
            db.query(BarterRequest.listing_id)
            .filter(
                BarterRequest.school_id == school_id,
                BarterRequest.requester_user_id == current_user.user_id,
            )
        )
        query = query.filter(
            BarterListing.listing_id.in_(requested),
            # A buyer can still see their request on a withdrawn or reserved
            # listing, but draft edits are private until published.
            BarterListing.status != "draft",
        )
    else:
        query = query.filter(
            BarterListing.is_active.is_(True),
            BarterListing.status == "active",
            or_(
                BarterListing.expires_at.is_(None),
                BarterListing.expires_at > _now(),
            ),
        )

    if search:
        pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(
                BarterListing.title.ilike(pattern),
                BarterListing.description.ilike(pattern),
            )
        )
    if category:
        query = query.filter(BarterListing.category == category)
    if listing_type:
        query = query.filter(BarterListing.listing_type == listing_type)
    if condition:
        query = query.filter(BarterListing.condition == condition)
    if min_price is not None:
        query = query.filter(BarterListing.price_amount >= min_price)
    if max_price is not None:
        query = query.filter(BarterListing.price_amount <= max_price)
    if location:
        query = query.filter(BarterListing.pickup_location.ilike(f"%{location.strip()}%"))
    if availability:
        query = query.filter(BarterListing.status == availability)

    if sort == "price_asc":
        query = query.order_by(
            BarterListing.price_amount.asc().nulls_last(),
            BarterListing.created_at.desc(),
            BarterListing.listing_id.desc(),
        )
    elif sort == "price_desc":
        query = query.order_by(
            BarterListing.price_amount.desc().nulls_last(),
            BarterListing.created_at.desc(),
            BarterListing.listing_id.desc(),
        )
    else:
        query = query.order_by(BarterListing.created_at.desc(), BarterListing.listing_id.desc())

    total = query.count()
    page = max(1, page)
    page_size = min(PAGE_SIZE_CAP, max(1, page_size))
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    favourite_ids = {
        row.listing_id
        for row in db.query(BarterFavourite.listing_id)
        .filter(
            BarterFavourite.school_id == school_id,
            BarterFavourite.user_id == current_user.user_id,
        )
        .all()
    }
    school_name = _school_name(db, school_id)
    return {
        "items": [
            _listing_dict(db, school_id, row, current_user.user_id, parent.name, favourite_ids, school_name)
            for row in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def get_listing(db: Session, school_id: int, current_user, listing_id: int) -> dict:
    parent = _parent(db, school_id, current_user)
    listing = _visible_listing(db, school_id, listing_id)
    if not _owns(listing, current_user.user_id, parent.name):
        listing.views = (listing.views or 0) + 1
        db.commit()
        db.refresh(listing)
    return _listing_dict(db, school_id, listing, current_user.user_id, parent.name)


def summary(db: Session, school_id: int, current_user) -> dict:
    _parent(db, school_id, current_user)
    available = (
        db.query(func.count(BarterListing.listing_id))
        .filter(
            BarterListing.school_id == school_id,
            BarterListing.is_active.is_(True),
            BarterListing.status == "active",
            or_(BarterListing.expires_at.is_(None), BarterListing.expires_at > _now()),
        )
        .scalar()
        or 0
    )
    mine = (
        db.query(func.count(BarterListing.listing_id))
        .filter(
            BarterListing.school_id == school_id,
            BarterListing.status.in_(("active", "reserved")),
            BarterListing.seller_user_id == current_user.user_id,
        )
        .scalar()
        or 0
    )
    pending = (
        db.query(func.count(BarterRequest.request_id))
        .filter(
            BarterRequest.school_id == school_id,
            BarterRequest.status == "pending",
            or_(
                BarterRequest.requester_user_id == current_user.user_id,
                BarterRequest.owner_user_id == current_user.user_id,
            ),
        )
        .scalar()
        or 0
    )
    completed = (
        db.query(func.count(BarterTransaction.transaction_id))
        .filter(
            BarterTransaction.school_id == school_id,
            BarterTransaction.status == "completed",
            or_(
                BarterTransaction.seller_id == current_user.user_id,
                BarterTransaction.buyer_id == current_user.user_id,
            ),
        )
        .scalar()
        or 0
    )
    return {
        "available_items": available,
        "my_active_listings": mine,
        "my_pending_requests": pending,
        "completed_exchanges": completed,
        "school_name": _school_name(db, school_id),
    }


# ---------------------------------------------------------------------------
# Listing management
# ---------------------------------------------------------------------------
def create_listing(db: Session, school_id: int, current_user, data: dict) -> dict:
    parent = _parent(db, school_id, current_user)
    listing_type = data.get("listing_type") or "sale"
    status = data.get("status") or "active"
    amount = data.get("price_amount")
    condition = data.get("condition")
    category = data.get("category")

    # Repeat the business rules here as well as in the schema so direct
    # repository callers cannot publish an invalid listing.
    if listing_type not in LISTING_TYPES:
        raise AppError("Unknown listing type")
    if status not in ("draft", "active"):
        raise AppError("A new listing can only be draft or active")
    if category is not None and category not in CATEGORIES:
        raise AppError("Unknown category")
    if condition is not None and condition not in CONDITIONS:
        raise AppError("Unknown condition")
    if listing_type == "sale" and not _valid_price(amount):
        raise AppError("Asking price must be between 0 and 9999999999.99")
    if status == "active":
        if not condition:
            raise AppError("Item condition is required for a published listing")
        if listing_type == "sale" and amount is None:
            raise AppError("A published sale listing needs an asking price")
        if listing_type == "exchange" and not (data.get("exchange_item") or data.get("exchange_preferences")):
            raise AppError("An exchange listing needs an expected item or preferences")
    if listing_type in ("free", "exchange"):
        amount = None

    listing = BarterListing(
        school_id=school_id,
        seller_user_id=current_user.user_id,
        listed_by=parent.name,
        title=data["title"].strip(),
        price=_price_string(listing_type, amount),
        icon=data.get("icon"),
        description=data.get("description"),
        category=data.get("category"),
        listing_type=listing_type,
        condition=data.get("condition"),
        price_amount=amount,
        negotiable=bool(data.get("negotiable")),
        exchange_item=data.get("exchange_item"),
        exchange_preferences=data.get("exchange_preferences"),
        pickup_location=data.get("pickup_location"),
        availability_notes=data.get("availability_notes"),
        status=status,
        expires_at=data.get("expires_at"),
        is_active=status == "active",
        views=0,
    )
    db.add(listing)
    db.flush()
    _attach_images(db, school_id, current_user.user_id, listing.listing_id, data.get("image_ids") or [])
    db.commit()
    db.refresh(listing)
    return _listing_dict(db, school_id, listing, current_user.user_id, parent.name)


def update_listing(db: Session, school_id: int, current_user, listing_id: int, data: dict) -> dict:
    # Lock the listing before reading its attachment set so two image-only
    # edits cannot both attach eight photos and leave sixteen on the item.
    listing, parent = _owned_listing(
        db, school_id, current_user, listing_id, locked=True
    )
    if listing.status == "completed":
        raise ForbiddenError("Completed listings cannot be modified")

    fields = (
        "title", "description", "category", "condition", "negotiable",
        "exchange_item", "exchange_preferences", "pickup_location",
        "availability_notes", "expires_at",
    )
    for key in fields:
        if key in data:
            setattr(listing, key, data[key].strip() if isinstance(data[key], str) else data[key])
    if "listing_type" in data:
        listing.listing_type = data["listing_type"]
    if "price_amount" in data:
        if not _valid_price(data["price_amount"]):
            raise AppError("Asking price must be between 0 and 9999999999.99")
        listing.price_amount = data["price_amount"]
        if listing.listing_type == "sale":
            listing.price = _price_string("sale", data["price_amount"])
    if listing.listing_type == "free":
        listing.price = "Free"
        listing.price_amount = None
    elif listing.listing_type == "exchange":
        listing.price = "Exchange"
        listing.price_amount = None
    if listing.status == "active":
        if not listing.condition:
            raise AppError("Item condition is required")
        if listing.listing_type == "sale" and not _valid_published_price(listing.price_amount):
            raise AppError("A price between 0 and 9999999999.99 is required for a sale listing")
        if listing.listing_type == "exchange" and not (listing.exchange_item or listing.exchange_preferences):
            raise AppError("An exchange listing needs an expected item or preferences")

    if "image_ids" in data:
        desired_ids = list(dict.fromkeys(data["image_ids"] or []))
        if len(desired_ids) > 8:
            raise AppError("A listing can have at most 8 images")
        current_ids = {image["image_id"] for image in _images_for(db, school_id, listing_id)}
        # Validate the new references before releasing anything already shown
        # on the listing, so a bad id cannot leave the item with no photos.
        for image_id in desired_ids:
            if image_id not in current_ids and not _image_for_attachment(
                db, school_id, current_user.user_id, listing_id, image_id
            ):
                raise ForbiddenError("Image is not available for this listing")
        for image_id in current_ids - set(desired_ids):
            db.query(BarterImage).filter(BarterImage.image_id == image_id).update(
                {"is_active": False, "listing_id": None},
                synchronize_session=False,
            )
        _attach_images(db, school_id, current_user.user_id, listing_id, desired_ids)
    db.commit()
    db.refresh(listing)
    return _listing_dict(db, school_id, listing, current_user.user_id, parent.name)


def _locked_listing_row(db: Session, school_id: int, listing_id: int) -> BarterListing:
    listing = _lock(
        db.query(BarterListing).filter(
            BarterListing.school_id == school_id,
            BarterListing.listing_id == listing_id,
        ),
        db,
    ).first()
    if not listing:
        raise NotFoundError("Listing not found")
    return listing


def _cancel_accepted_deal(db: Session, school_id: int, request: BarterRequest) -> bool:
    """Release every reservation held by an accepted deal.

    Used when a seller reopens or withdraws a reserved item and when the buyer
    withdraws an accepted request. The transaction is retained as history but
    marked cancelled, and both sides of an exchange become available again.
    """
    if request.status != "accepted":
        return False
    transaction = _lock(
        db.query(BarterTransaction).filter(
            BarterTransaction.school_id == school_id,
            BarterTransaction.request_id == request.request_id,
        ),
        db,
    ).first()
    if transaction and transaction.status == "completed":
        return False
    if transaction and transaction.status == "pending":
        transaction.status = "cancelled"
    request.status = "withdrawn"

    listing_ids = {request.listing_id}
    if request.exchange_listing_id:
        listing_ids.add(request.exchange_listing_id)
    for listing_id in listing_ids:
        listing = _locked_listing_row(db, school_id, listing_id)
        if listing.status == "reserved":
            listing.status = "active"
            listing.is_active = True
    return True


def _cancel_deals_for_listing(db: Session, school_id: int, listing_id: int) -> None:
    deals = _lock(
        db.query(BarterRequest).filter(
            BarterRequest.school_id == school_id,
            BarterRequest.status == "accepted",
            or_(
                BarterRequest.listing_id == listing_id,
                BarterRequest.exchange_listing_id == listing_id,
            ),
        ),
        db,
    ).all()
    for deal in deals:
        _cancel_accepted_deal(db, school_id, deal)


def set_listing_status(db: Session, school_id: int, current_user, listing_id: int, status: str) -> dict:
    listing, parent = _owned_listing(db, school_id, current_user, listing_id)
    if status not in LISTING_STATUSES:
        raise AppError("Unknown listing status")
    if listing.status == "completed":
        raise ForbiddenError("Completed listings cannot be modified")
    if status not in STATUS_TRANSITIONS.get(listing.status or "active", set()):
        raise ConflictError(f"Cannot change a {listing.status} listing to {status}")
    if status == "active":
        if not listing.condition:
            raise AppError("Item condition is required before publishing")
        if listing.listing_type == "sale" and not _valid_published_price(listing.price_amount):
            raise AppError("A price between 0 and 9999999999.99 is required before publishing")
        if listing.listing_type == "exchange" and not (listing.exchange_item or listing.exchange_preferences):
            raise AppError("An exchange listing needs an expected item or preferences")
    if status in ("active", "withdrawn"):
        # Reopening or withdrawing cancels any deal that had reserved this item
        # or that used it as the offered side of an exchange. Leaving the old
        # accepted request in place would block every future acceptance.
        _cancel_deals_for_listing(db, school_id, listing.listing_id)
    listing.status = status
    listing.is_active = status in ACTIVE_STATUSES
    db.commit()
    db.refresh(listing)
    return _listing_dict(db, school_id, listing, current_user.user_id, parent.name)


def delete_listing(db: Session, school_id: int, current_user, listing_id: int) -> None:
    listing, _parent_row = _owned_listing(db, school_id, current_user, listing_id)
    if listing.status == "completed":
        raise ForbiddenError("Completed listings are kept as transaction history")
    _cancel_deals_for_listing(db, school_id, listing.listing_id)
    listing.status = "withdrawn"
    listing.is_active = False
    db.commit()


def my_listings(
    db: Session, school_id: int, current_user, *, status: str | None = None,
    page: int = 1, page_size: int = 10,
) -> dict:
    parent = _parent(db, school_id, current_user)
    query = db.query(BarterListing).filter(
        BarterListing.school_id == school_id,
        BarterListing.seller_user_id == current_user.user_id,
    )
    if status == "all_active":
        query = query.filter(BarterListing.status.in_(("active", "reserved")))
    elif status:
        query = query.filter(BarterListing.status == status)

    total = query.count()
    page = max(1, page)
    page_size = min(PAGE_SIZE_CAP, max(1, page_size))
    rows = query.order_by(BarterListing.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    school_name = _school_name(db, school_id)
    return {
        "items": [_listing_dict(db, school_id, row, current_user.user_id, parent.name, school_name=school_name) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


# ---------------------------------------------------------------------------
# Requests, offers and exchange proposals
# ---------------------------------------------------------------------------
def _request_dict(db: Session, school_id: int, row: BarterRequest, user_names: dict, titles: dict) -> dict:
    listing = titles.get(row.listing_id)
    exchanged = titles.get(row.exchange_listing_id) if row.exchange_listing_id else None
    return {
        "request_id": row.request_id,
        "school_id": row.school_id,
        "listing_id": row.listing_id,
        "item_title": listing or "Unavailable listing",
        "seller_name": user_names.get(row.owner_user_id) or "Parent",
        "requester_name": user_names.get(row.requester_user_id) or "Parent",
        "request_type": row.request_type,
        "offered_price": float(row.offered_price) if row.offered_price is not None else None,
        "counter_price": float(row.counter_price) if row.counter_price is not None else None,
        "exchange_listing_id": row.exchange_listing_id,
        "exchange_item_title": exchanged,
        "message": row.message,
        "status": row.status,
        # Bumped on every counter-offer so a buyer can bind acceptance to the
        # terms they actually saw.
        "revision": row.revision or 0,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "latest_update": (row.status or "pending").capitalize(),
    }


def _display_names(db: Session, school_id: int, user_ids: set[int]) -> dict[int, str]:
    """Parent display names, never private contact details."""
    if not user_ids:
        return {}

    users = (
        db.query(User)
        .filter(User.school_id == school_id, User.user_id.in_(user_ids))
        .all()
    )
    people = {
        row.parent_id: row.name
        for row in db.query(Parent)
        .filter(Parent.school_id == school_id, Parent.parent_id.in_({
            user.linked_person_id for user in users if user.linked_person_id
        }))
        .all()
    }
    return {
        user.user_id: people.get(user.linked_person_id) or user.username
        for user in users
    }


def _request_context(db: Session, school_id: int, rows: list[BarterRequest]) -> tuple[dict, dict]:
    user_ids = {row.owner_user_id for row in rows} | {row.requester_user_id for row in rows}
    listing_ids = {row.listing_id for row in rows} | {
        row.exchange_listing_id for row in rows if row.exchange_listing_id
    }
    names = _display_names(db, school_id, user_ids)
    titles = {
        row.listing_id: row.title
        for row in db.query(BarterListing)
        .filter(
            BarterListing.school_id == school_id,
            BarterListing.listing_id.in_(listing_ids),
            # Draft titles are private until published, even when a stale
            # request row still references them.
            BarterListing.status != "draft",
        )
        .all()
    } if listing_ids else {}
    return names, titles


def _exchange_offer_listing(
    db: Session, school_id: int, current_user, parent, listing_id: int
) -> BarterListing:
    """Resolve a requester-owned listing offered as part of an exchange."""
    # Query school-scoped directly so a cross-school or unknown id is refused
    # with the same authorization error legacy callers already expect.
    listing = (
        db.query(BarterListing)
        .filter(
            BarterListing.school_id == school_id,
            BarterListing.listing_id == listing_id,
        )
        .first()
    )
    if not listing or not _owns(listing, current_user.user_id, parent.name):
        raise ForbiddenError("Exchange listings must be yours and in this school")
    if (
        listing.status != "active"
        or not listing.is_active
        or (listing.expires_at is not None and listing.expires_at <= _now())
    ):
        raise ConflictError("The offered listing is not available")
    return listing


def create_request(db: Session, school_id: int, current_user, data: dict) -> dict:
    parent = _parent(db, school_id, current_user)
    listing = _visible_listing(db, school_id, data["listing_id"])
    if _owns(listing, current_user.user_id, parent.name):
        raise ForbiddenError("You cannot request your own listing")

    request_type = data.get("request_type") or "purchase"
    allowed = REQUEST_TYPE_FOR_LISTING.get(listing.listing_type or "sale", set())
    if request_type not in allowed:
        raise AppError(f"A {listing.listing_type} listing only accepts {', '.join(sorted(allowed))} requests")

    offered_price = data.get("offered_price")
    exchange_listing_id = data.get("exchange_listing_id")
    if request_type in ("purchase", "offer") and (offered_price is None or offered_price < 0):
        raise AppError("Enter a valid offered price")
    if request_type in ("exchange", "request"):
        offered_price = None
    if request_type == "exchange":
        if exchange_listing_id is None:
            raise AppError("Select one of your listings to exchange")
        _exchange_offer_listing(db, school_id, current_user, parent, exchange_listing_id)
    else:
        # Only exchange proposals may carry an offered listing. Drop a stray id
        # on other request types so it can never expose a draft title during
        # request serialization (even if a client supplies somebody else's).
        exchange_listing_id = None

    duplicate = (
        _lock(
            db.query(BarterRequest).filter(
                BarterRequest.school_id == school_id,
                BarterRequest.listing_id == listing.listing_id,
                BarterRequest.requester_user_id == current_user.user_id,
                BarterRequest.status.in_(("pending", "countered", "accepted")),
            ),
            db,
        )
        .first()
    )
    if duplicate:
        raise ConflictError("You already have an active request on this listing")

    row = BarterRequest(
        school_id=school_id,
        listing_id=listing.listing_id,
        requester_user_id=current_user.user_id,
        owner_user_id=_owner_user_id(db, school_id, listing),
        request_type=request_type,
        offered_price=offered_price,
        exchange_listing_id=exchange_listing_id,
        message=data.get("message"),
        status="pending",
    )
    db.add(row)
    try:
        # The partial unique index is authoritative when two submissions race.
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError("You already have an active request on this listing") from exc
    db.refresh(row)
    names, titles = _request_context(db, school_id, [row])
    return _request_dict(db, school_id, row, names, titles)


def list_requests(
    db: Session, school_id: int, current_user, *, direction: str = "sent",
    page: int = 1, page_size: int = 10,
) -> dict:
    _parent(db, school_id, current_user)
    field = (
        BarterRequest.requester_user_id if direction == "sent" else BarterRequest.owner_user_id
    )
    query = db.query(BarterRequest).filter(
        BarterRequest.school_id == school_id,
        field == current_user.user_id,
    )
    total = query.count()
    page = max(1, page)
    page_size = min(PAGE_SIZE_CAP, max(1, page_size))
    rows = query.order_by(BarterRequest.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    names, titles = _request_context(db, school_id, rows)
    return {
        "items": [_request_dict(db, school_id, row, names, titles) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def _request_row(db: Session, school_id: int, request_id: int) -> BarterRequest:
    row = (
        db.query(BarterRequest)
        .filter(BarterRequest.school_id == school_id, BarterRequest.request_id == request_id)
        .first()
    )
    if not row:
        raise NotFoundError("Request not found")
    return row


def _accepted_deal_conflict(
    db: Session, school_id: int, listing_id: int, offered_id: int | None, request_id: int
) -> BarterRequest | None:
    """Find a deal that already promised either side of this exchange."""
    conditions = [BarterRequest.listing_id == listing_id]
    if offered_id:
        conditions.extend((
            BarterRequest.listing_id == offered_id,
            BarterRequest.exchange_listing_id == offered_id,
        ))
    return _lock(
        db.query(BarterRequest).filter(
            BarterRequest.school_id == school_id,
            BarterRequest.status == "accepted",
            BarterRequest.request_id != request_id,
            or_(*conditions),
        ),
        db,
    ).first()


def _reject_competing_requests(db: Session, school_id: int, accepted: BarterRequest) -> None:
    """Leave exactly one live request on each item involved in a deal."""
    reserved_ids = {accepted.listing_id}
    if accepted.exchange_listing_id:
        reserved_ids.add(accepted.exchange_listing_id)
    active = ("pending", "countered")
    db.query(BarterRequest).filter(
        BarterRequest.school_id == school_id,
        BarterRequest.request_id != accepted.request_id,
        BarterRequest.status.in_(active),
        or_(
            BarterRequest.listing_id.in_(reserved_ids),
            BarterRequest.exchange_listing_id.in_(reserved_ids),
        ),
    ).update({"status": "rejected"}, synchronize_session=False)


def respond_request(
    db: Session,
    school_id: int,
    current_user,
    request_id: int,
    action: str,
    expected_revision: int | None = None,
) -> dict:
    _parent(db, school_id, current_user)
    row = _lock(
        db.query(BarterRequest).filter(
            BarterRequest.school_id == school_id,
            BarterRequest.request_id == request_id,
        ).populate_existing(),
        db,
    ).first()
    if not row:
        raise NotFoundError("Request not found")

    owner = row.owner_user_id == current_user.user_id
    requester = row.requester_user_id == current_user.user_id
    if action == "accept":
        # A pending request is the buyer's offer for the seller to accept. A
        # countered request is the seller's offer, so only the requester may
        # agree to it — otherwise the seller could counter and immediately
        # accept their own terms before the buyer ever sees them.
        if row.status == "countered":
            if not requester:
                raise ForbiddenError("Only the requester can accept a counteroffer")
        elif row.status == "pending":
            if not owner:
                raise ForbiddenError("Only the listing owner can accept a pending request")
    elif action in ("reject", "counter") and not owner:
        raise ForbiddenError("Only the listing owner can do that")
    elif action == "withdraw" and not requester:
        raise ForbiddenError("Only the requester can withdraw a request")
    elif action not in ("accept", "reject", "withdraw", "counter"):
        raise AppError("Unknown request action")

    allowed_statuses = ("pending", "countered", "accepted") if action == "withdraw" else ("pending", "countered")
    if row.status not in allowed_statuses:
        raise ConflictError("This request is no longer active")

    if action == "accept":
        # A countered request always carries terms the buyer must have seen.
        # Require the observed revision so a re-counter cannot be accepted
        # implicitly; pending requests keep the legacy no-revision call shape.
        if expected_revision is None and row.status == "countered":
            raise ConflictError("Review the latest counteroffer before accepting")
        if expected_revision is not None and (row.revision or 0) != expected_revision:
            raise ConflictError("This offer has changed; review the latest terms")

        listing = _locked_listing_row(db, school_id, row.listing_id)
        if (
            listing.status != "active"
            or not listing.is_active
            or (listing.expires_at is not None and listing.expires_at <= _now())
        ):
            raise ConflictError("The listing is no longer available")
        allowed_types = REQUEST_TYPE_FOR_LISTING.get(listing.listing_type or "sale", set())
        if row.request_type not in allowed_types:
            raise ConflictError(
                f"A {listing.listing_type} listing no longer accepts {row.request_type} requests"
            )

        offered = None
        if row.request_type == "exchange":
            if not row.exchange_listing_id:
                raise ConflictError("This exchange has no offered listing")
            offered = _locked_listing_row(db, school_id, row.exchange_listing_id)
            if (
                offered.status != "active"
                or not offered.is_active
                or (offered.expires_at is not None and offered.expires_at <= _now())
            ):
                raise ConflictError("The offered exchange item is no longer available")

        if _accepted_deal_conflict(
            db, school_id, listing.listing_id,
            offered.listing_id if offered else None, row.request_id,
        ):
            raise ConflictError("An item in this exchange has already been reserved")

        accepted_price = row.counter_price if row.status == "countered" else row.offered_price
        if accepted_price is None:
            accepted_price = row.offered_price
        row.status = "accepted"
        listing.status = "reserved"
        listing.is_active = False
        if offered:
            offered.status = "reserved"
            offered.is_active = False
        db.add(
            BarterTransaction(
                school_id=school_id,
                listing_id=listing.listing_id,
                request_id=row.request_id,
                seller_id=row.owner_user_id,
                buyer_id=row.requester_user_id,
                transaction_type=TRANSACTION_TYPE_FOR_LISTING.get(listing.listing_type or "sale", "sale"),
                final_price=accepted_price if listing.listing_type == "sale" else None,
                status="pending",
            )
        )
        _reject_competing_requests(db, school_id, row)
    elif action == "reject":
        row.status = "rejected"
    elif action == "withdraw":
        if row.status == "accepted":
            _cancel_accepted_deal(db, school_id, row)
        else:
            row.status = "withdrawn"
    elif action == "counter":
        raise AppError("Use the counter-offer endpoint to propose a price")

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError("Another request has already reserved this item") from exc
    db.refresh(row)
    names, titles = _request_context(db, school_id, [row])
    return _request_dict(db, school_id, row, names, titles)


def counter_request(db: Session, school_id: int, current_user, request_id: int, data: dict) -> dict:
    _parent(db, school_id, current_user)
    row = _lock(
        db.query(BarterRequest).filter(
            BarterRequest.school_id == school_id,
            BarterRequest.request_id == request_id,
        ).populate_existing(),
        db,
    ).first()
    if not row:
        raise NotFoundError("Request not found")
    if row.owner_user_id != current_user.user_id:
        raise ForbiddenError("Only the listing owner can counter an offer")
    if row.status not in ("pending", "countered"):
        raise ConflictError("This request is no longer active")
    row.counter_price = data["counter_price"]
    row.revision = (row.revision or 0) + 1
    row.status = "countered"
    row.message = data.get("message") or row.message
    db.commit()
    db.refresh(row)
    names, titles = _request_context(db, school_id, [row])
    return _request_dict(db, school_id, row, names, titles)


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------
def _transaction_dict(
    db: Session, school_id: int, row: BarterTransaction,
    user_names: dict, titles: dict, current_user_id: int,
) -> dict:
    is_seller = row.seller_id == current_user_id
    return {
        "transaction_id": row.transaction_id,
        "school_id": row.school_id,
        "listing_id": row.listing_id,
        "item_title": titles.get(row.listing_id) or "Unavailable listing",
        "transaction_type": row.transaction_type,
        "my_role": "seller" if is_seller else "buyer",
        "other_parent_name": user_names.get(row.buyer_id if is_seller else row.seller_id) or "Parent",
        "final_price": float(row.final_price) if row.final_price is not None else None,
        "status": row.status,
        "seller_confirmed_at": _iso(row.seller_confirmed_at),
        "buyer_confirmed_at": _iso(row.buyer_confirmed_at),
        "completed_at": _iso(row.completed_at),
        "created_at": _iso(row.created_at),
    }


def list_transactions(
    db: Session, school_id: int, current_user, *, transaction_type: str | None = None,
    date_from=None, date_to=None, page: int = 1, page_size: int = 10,
) -> dict:
    _parent(db, school_id, current_user)
    query = db.query(BarterTransaction).filter(
        BarterTransaction.school_id == school_id,
        or_(
            BarterTransaction.seller_id == current_user.user_id,
            BarterTransaction.buyer_id == current_user.user_id,
        ),
    )
    if transaction_type:
        query = query.filter(BarterTransaction.transaction_type == transaction_type)
    if date_from:
        query = query.filter(BarterTransaction.created_at >= date_from)
    if date_to:
        query = query.filter(BarterTransaction.created_at < date_to)
    total = query.count()
    page = max(1, page)
    page_size = min(PAGE_SIZE_CAP, max(1, page_size))
    rows = query.order_by(BarterTransaction.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    names, titles = _transaction_context(db, school_id, rows)
    return {
        "items": [
            _transaction_dict(db, school_id, row, names, titles, current_user.user_id)
            for row in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def _transaction_context(db: Session, school_id: int, rows: list[BarterTransaction]) -> tuple[dict, dict]:
    user_ids = {row.seller_id for row in rows} | {row.buyer_id for row in rows}
    listing_ids = {row.listing_id for row in rows if row.listing_id}
    names = _display_names(db, school_id, user_ids)
    titles = {
        row.listing_id: row.title
        for row in db.query(BarterListing)
        .filter(BarterListing.school_id == school_id, BarterListing.listing_id.in_(listing_ids))
        .all()
    } if listing_ids else {}
    return names, titles


def get_transaction(db: Session, school_id: int, current_user, transaction_id: int) -> dict:
    _parent(db, school_id, current_user)
    row = (
        db.query(BarterTransaction)
        .filter(
            BarterTransaction.school_id == school_id,
            BarterTransaction.transaction_id == transaction_id,
            or_(
                BarterTransaction.seller_id == current_user.user_id,
                BarterTransaction.buyer_id == current_user.user_id,
            ),
        )
        .first()
    )
    if not row:
        raise NotFoundError("Transaction not found")
    names, titles = _transaction_context(db, school_id, [row])
    return _transaction_dict(db, school_id, row, names, titles, current_user.user_id)


def confirm_transaction(db: Session, school_id: int, current_user, transaction_id: int, party: str) -> dict:
    _parent(db, school_id, current_user)
    # Use the same lock order as every other deal mutation: request, then
    # transaction, then listing. The unlocked probe only discovers the request
    # id; the request is locked before the transaction it belongs to.
    probe = (
        db.query(BarterTransaction)
        .filter(
            BarterTransaction.school_id == school_id,
            BarterTransaction.transaction_id == transaction_id,
        )
        .first()
    )
    if not probe:
        raise NotFoundError("Transaction not found")
    request = None
    if probe.request_id:
        request = _lock(
            db.query(BarterRequest).filter(
                BarterRequest.school_id == school_id,
                BarterRequest.request_id == probe.request_id,
            ).populate_existing(),
            db,
        ).first()

    row = _lock(
        db.query(BarterTransaction).filter(
            BarterTransaction.school_id == school_id,
            BarterTransaction.transaction_id == transaction_id,
        ).populate_existing(),
        db,
    ).first()
    # Check participation before status dispatch so a same-school parent who
    # is not a party cannot distinguish pending, cancelled and completed rows.
    if row is None or current_user.user_id not in (row.seller_id, row.buyer_id):
        raise NotFoundError("Transaction not found")
    if row.status == "completed":
        return get_transaction(db, school_id, current_user, transaction_id)
    if row.status != "pending":
        raise ConflictError("This transaction is no longer active")

    if party == "seller" and row.seller_id == current_user.user_id:
        if row.seller_confirmed_at is None:
            row.seller_confirmed_at = _now()
    elif party == "buyer" and row.buyer_id == current_user.user_id:
        if row.buyer_confirmed_at is None:
            row.buyer_confirmed_at = _now()
    else:
        raise ForbiddenError("You are not a party to this transaction")

    # Flush our own confirmation and re-read inside the row lock. Two parents
    # confirming at the same time then serialize on Postgres, and the second
    # caller sees the first confirmation instead of its stale snapshot.
    db.flush()
    db.refresh(row)
    if row.seller_confirmed_at and row.buyer_confirmed_at:
        row.status = "completed"
        row.completed_at = _now()
        listing_ids = set()
        if row.listing_id:
            listing_ids.add(row.listing_id)
        if request and request.exchange_listing_id:
            listing_ids.add(request.exchange_listing_id)
        for listing_id in sorted(listing_ids):
            listing = _lock(
                db.query(BarterListing).filter(
                    BarterListing.school_id == school_id,
                    BarterListing.listing_id == listing_id,
                ).populate_existing(),
                db,
            ).first()
            if listing:
                listing.status = "completed"
                listing.is_active = False
        if request:
            request.status = "completed"
    db.commit()
    db.refresh(row)
    return get_transaction(db, school_id, current_user, transaction_id)


# ---------------------------------------------------------------------------
# Favourites
# ---------------------------------------------------------------------------
def add_favourite(db: Session, school_id: int, current_user, listing_id: int) -> dict:
    _parent(db, school_id, current_user)
    _visible_listing(db, school_id, listing_id)
    existing = (
        db.query(BarterFavourite)
        .filter(
            BarterFavourite.school_id == school_id,
            BarterFavourite.user_id == current_user.user_id,
            BarterFavourite.listing_id == listing_id,
        )
        .first()
    )
    if existing:
        return {"favourite_id": existing.favourite_id, "listing_id": listing_id, "added": False}
    row = BarterFavourite(
        school_id=school_id, user_id=current_user.user_id, listing_id=listing_id
    )
    db.add(row)
    try:
        # Two concurrent adds can both miss in the check above; the unique key
        # decides the winner and the loser returns the surviving favourite.
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        existing = (
            db.query(BarterFavourite)
            .filter(
                BarterFavourite.school_id == school_id,
                BarterFavourite.user_id == current_user.user_id,
                BarterFavourite.listing_id == listing_id,
            )
            .first()
        )
        if existing:
            return {
                "favourite_id": existing.favourite_id,
                "listing_id": listing_id,
                "added": False,
            }
        raise ConflictError("Could not add this favourite") from exc
    db.refresh(row)
    return {"favourite_id": row.favourite_id, "listing_id": listing_id, "added": True}


def remove_favourite(db: Session, school_id: int, current_user, listing_id: int) -> None:
    _parent(db, school_id, current_user)
    db.query(BarterFavourite).filter(
        BarterFavourite.school_id == school_id,
        BarterFavourite.user_id == current_user.user_id,
        BarterFavourite.listing_id == listing_id,
    ).delete(synchronize_session=False)
    db.commit()


def list_favourites(db: Session, school_id: int, current_user) -> list[dict]:
    parent = _parent(db, school_id, current_user)
    rows = (
        db.query(BarterFavourite, BarterListing)
        .join(BarterListing, BarterListing.listing_id == BarterFavourite.listing_id)
        .filter(
            BarterFavourite.school_id == school_id,
            BarterFavourite.user_id == current_user.user_id,
            BarterListing.school_id == school_id,
        )
        .order_by(BarterFavourite.created_at.desc())
        .all()
    )
    return [
        {
            "favourite_id": favourite.favourite_id,
            "listing_id": listing.listing_id,
            "title": listing.title,
            "price": listing.price,
            "listing_type": listing.listing_type or "sale",
            "status": listing.status or "active",
            "created_at": _iso(favourite.created_at),
            "seller_name": listing.listed_by,
            "is_own": _owns(listing, current_user.user_id, parent.name),
            "images": _images_for(db, school_id, listing.listing_id),
        }
        for favourite, listing in rows
    ]


# ---------------------------------------------------------------------------
# Images (references in the database, bytes in the shared file storage)
# ---------------------------------------------------------------------------
def _remove_written_file(filename: str, school_id: int, school_name: str) -> None:
    """Remove a file written by a batch that did not commit."""
    try:
        path = resolve_upload_path(
            filename, school_id=school_id, school_name=school_name, category="images"
        )
    except FileNotFoundError:
        return
    try:
        path.unlink()
    except OSError:
        pass


def save_images(db: Session, school_id: int, current_user, files: list[dict]) -> list[dict]:
    _parent(db, school_id, current_user)
    if len(files) > 8:
        raise AppError("At most 8 images can be uploaded at once")
    school_name = _school_name(db, school_id)

    # Validate the whole batch before writing any bytes. A rejected second file
    # must not leave the first one on disk without a committed database row.
    for item in files:
        content_type = item.get("content_type")
        if content_type not in ALLOWED_IMAGE_TYPES:
            raise AppError("Only image files can be uploaded")
        if len(item.get("data") or b"") > settings.UPLOAD_MAX_BYTES:
            raise AppError(f"Image must be {settings.UPLOAD_MAX_BYTES // (1024 * 1024)} MB or smaller")
        # Trust the bytes, not the client-supplied MIME type. Validation runs
        # before any file is written so a bad item cannot leave a partial batch.
        validate_image_bytes(content_type, item.get("data") or b"")

    created = []
    written_files = []
    pending_rows = []
    try:
        # Write all bytes and stage all rows first, then flush and commit once.
        # No file is left pointing at a partly committed batch: a failure rolls
        # back every row and removes every file written by this batch.
        for item in files:
            filename = save_media(
                item["data"], item["content_type"], school_id=school_id, school_name=school_name
            )
            written_files.append(filename)
            row = BarterImage(
                school_id=school_id,
                uploader_user_id=current_user.user_id,
                file_name=filename,
                # Replaced with the numeric serving id immediately after flush.
                file_url="",
                is_active=True,
            )
            db.add(row)
            pending_rows.append(row)
        db.flush()
        for row in pending_rows:
            row.file_url = f"/api/v1/barter/images/{row.image_id}"
            created.append({"image_id": row.image_id, "file_url": row.file_url})
        db.commit()
    except ValueError as exc:
        db.rollback()
        for filename in written_files:
            _remove_written_file(filename, school_id, school_name)
        raise AppError(str(exc)) from exc
    except Exception:
        db.rollback()
        for filename in written_files:
            _remove_written_file(filename, school_id, school_name)
        raise
    return created


def image_path(db: Session, school_id: int, current_user, image_id: int) -> tuple[Path, str]:
    _parent(db, school_id, current_user)
    image = _lock(
        db.query(BarterImage).filter(
            BarterImage.school_id == school_id,
            BarterImage.image_id == image_id,
            BarterImage.is_active.is_(True),
        ),
        db,
    ).first()
    if not image:
        raise NotFoundError("Image not found")
    # Uploaders may preview their own unattached or draft photos. Everyone else
    # only gets images attached to a published listing in this school.
    if image.uploader_user_id != current_user.user_id:
        if image.listing_id is None:
            raise NotFoundError("Image not found")
        _visible_listing(db, school_id, image.listing_id)
    school_name = _school_name(db, school_id)
    try:
        path = resolve_upload_path(
            image.file_name, school_id=school_id, school_name=school_name, category="images"
        )
    except FileNotFoundError:
        raise NotFoundError("Image not found") from None
    return path, image.file_name


# ---------------------------------------------------------------------------
# Inquiries and reports
# ---------------------------------------------------------------------------
def _inquiry_dict(db: Session, school_id: int, row: BarterInquiry, current_user_id: int) -> dict:
    listing = (
        db.query(BarterListing)
        .filter(BarterListing.school_id == school_id, BarterListing.listing_id == row.listing_id)
        .first()
    )
    other_id = row.recipient_user_id if row.sender_user_id == current_user_id else row.sender_user_id
    other_name = _display_names(db, school_id, {other_id}).get(other_id, "Parent")
    messages = row.messages or []
    return {
        "inquiry_id": row.inquiry_id,
        "school_id": row.school_id,
        "listing_id": row.listing_id,
        "item_title": listing.title if listing else "Unavailable listing",
        "other_parent_name": other_name,
        "status": row.status,
        "messages": messages,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


INQUIRY_RATE_WINDOW_SECONDS = 60
INQUIRY_RATE_LIMIT = 5


def _message_timestamp(value) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value)) if not isinstance(value, datetime) else value
        if parsed.tzinfo:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    except (TypeError, ValueError):
        return datetime.min


def _lock_inquiry_sender(db: Session, school_id: int, user_id: int) -> None:
    """Serialize a parent's message rate check across concurrent requests."""
    sender = _lock(
        db.query(User).filter(
            User.user_id == user_id,
            User.school_id == school_id,
            User.is_active.is_(True),
        ),
        db,
    ).first()
    if not sender:
        raise ForbiddenError("Parent account is not authorized for this request")


def _check_inquiry_rate(db: Session, school_id: int, user_id: int) -> None:
    """Count a sender's recent messages without locking every shared thread.

    Callers lock the sender's user row first, which serializes that parent's
    writes. A different parent's messages do not change this count, so no
    inquiry-row lock is needed here. Locking all recent threads would risk a
    deadlock when two parents reply concurrently to two shared threads: each
    could hold its target thread and then wait for the other's rate-check
    locks. The target thread is still locked by ``_inquiry_row`` for the
    actual append.
    """
    window_start = _now() - timedelta(seconds=INQUIRY_RATE_WINDOW_SECONDS)
    threads = (
        db.query(BarterInquiry).filter(
            BarterInquiry.school_id == school_id,
            or_(
                BarterInquiry.sender_user_id == user_id,
                BarterInquiry.recipient_user_id == user_id,
            ),
            BarterInquiry.updated_at >= window_start,
        )
        .all()
    )
    sent = sum(
        1
        for thread in threads
        for message in (thread.messages or [])
        if message.get("author_user_id") == user_id
        and _message_timestamp(message.get("created_at")) >= window_start
    )
    if sent >= INQUIRY_RATE_LIMIT:
        raise AppError("Too many messages. Please wait a moment before sending another.")


def _new_message(user_id: int, body: str) -> dict:
    return {
        "author_user_id": user_id,
        "author_name": "You",
        "body": body.strip(),
        "created_at": _iso(_now()),
    }


def create_inquiry(db: Session, school_id: int, current_user, data: dict) -> dict:
    _parent(db, school_id, current_user)
    listing = _visible_listing(db, school_id, data["listing_id"])
    owner_id = _owner_user_id(db, school_id, listing)
    if owner_id == current_user.user_id:
        raise ForbiddenError("You cannot inquire about your own listing")
    _lock_inquiry_sender(db, school_id, current_user.user_id)
    existing = _lock(
        db.query(BarterInquiry).filter(
            BarterInquiry.school_id == school_id,
            BarterInquiry.listing_id == listing.listing_id,
            BarterInquiry.sender_user_id == current_user.user_id,
            BarterInquiry.recipient_user_id == owner_id,
            BarterInquiry.status == "open",
        ),
        db,
    ).first()
    _check_inquiry_rate(db, school_id, current_user.user_id)
    message = _new_message(current_user.user_id, data["body"])
    if existing:
        existing.messages = list(existing.messages or []) + [message]
        existing.updated_at = _now()
        db.commit()
        db.refresh(existing)
        return _inquiry_dict(db, school_id, existing, current_user.user_id)
    row = BarterInquiry(
        school_id=school_id,
        listing_id=listing.listing_id,
        sender_user_id=current_user.user_id,
        recipient_user_id=owner_id,
        status="open",
        messages=[message],
        # Use the application clock, not the DB default transaction start, so
        # the rate window cannot miss a message delayed behind the sender lock.
        updated_at=_now(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _inquiry_dict(db, school_id, row, current_user.user_id)


def list_inquiries(db: Session, school_id: int, current_user) -> list[dict]:
    _parent(db, school_id, current_user)
    rows = (
        db.query(BarterInquiry)
        .filter(
            BarterInquiry.school_id == school_id,
            or_(
                BarterInquiry.sender_user_id == current_user.user_id,
                BarterInquiry.recipient_user_id == current_user.user_id,
            ),
        )
        .order_by(BarterInquiry.updated_at.desc())
        .all()
    )
    return [_inquiry_dict(db, school_id, row, current_user.user_id) for row in rows]


def _inquiry_row(db: Session, school_id: int, current_user, inquiry_id: int) -> BarterInquiry:
    row = _lock(
        db.query(BarterInquiry).filter(
            BarterInquiry.school_id == school_id,
            BarterInquiry.inquiry_id == inquiry_id,
            or_(
                BarterInquiry.sender_user_id == current_user.user_id,
                BarterInquiry.recipient_user_id == current_user.user_id,
            ),
        ),
        db,
    ).first()
    if not row:
        raise NotFoundError("Inquiry not found")
    return row


def reply_inquiry(db: Session, school_id: int, current_user, inquiry_id: int, body: str) -> dict:
    _parent(db, school_id, current_user)
    _lock_inquiry_sender(db, school_id, current_user.user_id)
    row = _inquiry_row(db, school_id, current_user, inquiry_id)
    if row.status != "open":
        raise ConflictError("This inquiry is closed")
    _check_inquiry_rate(db, school_id, current_user.user_id)
    row.messages = list(row.messages or []) + [_new_message(current_user.user_id, body)]
    row.updated_at = _now()
    db.commit()
    db.refresh(row)
    return _inquiry_dict(db, school_id, row, current_user.user_id)


def close_inquiry(db: Session, school_id: int, current_user, inquiry_id: int) -> dict:
    _parent(db, school_id, current_user)
    row = _inquiry_row(db, school_id, current_user, inquiry_id)
    row.status = "closed"
    db.commit()
    db.refresh(row)
    return _inquiry_dict(db, school_id, row, current_user.user_id)


def create_report(db: Session, school_id: int, current_user, data: dict) -> dict:
    _parent(db, school_id, current_user)
    _visible_listing(db, school_id, data["listing_id"])
    row = BarterReport(
        school_id=school_id,
        listing_id=data["listing_id"],
        reporter_user_id=current_user.user_id,
        reason=data["reason"],
        details=data.get("details"),
        status="open",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "report_id": row.report_id,
        "school_id": row.school_id,
        "listing_id": row.listing_id,
        "reason": row.reason,
        "status": row.status,
        "created_at": _iso(row.created_at),
    }
