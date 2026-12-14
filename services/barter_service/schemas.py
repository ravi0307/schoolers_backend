"""Request/response schemas for the school-scoped parent barter marketplace."""
import re

from datetime import datetime
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from common.exceptions import AppError

LISTING_TYPES = ("sale", "exchange", "free")
LISTING_STATUSES = ("draft", "active", "reserved", "completed", "withdrawn", "expired")
CONDITIONS = ("new", "like_new", "good", "fair", "used")
CATEGORIES = (
    "books_stationery",
    "uniforms",
    "bags",
    "sports",
    "toys_games",
    "electronics",
    "educational",
    "other",
)
REQUEST_TYPES = ("purchase", "offer", "exchange", "request")
REQUEST_STATUSES = ("pending", "accepted", "rejected", "countered", "withdrawn", "completed")
REPORT_REASONS = (
    "inappropriate", "counterfeit", "prohibited", "misleading", "unsafe", "other",
)


class _DictModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


_PRICE_PREFIX_RE = re.compile(r"^\s*(?:₹|rs\.?|inr|\$)\s*", re.IGNORECASE)
_VALID_AMOUNT_RE = re.compile(r"^\d+(?:\.\d{1,2})?$")

# price_amount is NUMERIC(12, 2) in Postgres: ten integer digits plus two
# decimals. Anything larger would abort the migration backfill on assignment.
MAX_PRICE_AMOUNT = Decimal("9999999999.99")


def _price_in_range(value) -> bool:
    """Match the ``NUMERIC(12, 2)`` columns before a value reaches Postgres."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return False
    return (
        amount.is_finite()
        and amount.as_tuple().exponent >= -2
        and 0 <= amount <= MAX_PRICE_AMOUNT
    )


def _price_display(amount) -> str:
    """Format stored cents without general-format rounding surprises."""
    if amount is None:
        return "₹0"
    return f"₹{Decimal(str(amount)).quantize(Decimal('0.01')):.2f}"


def _trim_text(value):
    """Trim before length validation so whitespace cannot satisfy min_length."""
    return value.strip() if isinstance(value, str) else value


def _parse_price_amount(value) -> float | None:
    """Parse a legacy display price without coercing malformed text.

    Currency prefixes and thousands separators are stripped before the value
    is validated, so ``Rs. 1,200.00`` yields 1200.0 while ``.1200.00`` stays
    unset. Values outside the NUMERIC(12, 2) target range are also left unset
    instead of producing a sortable number that the database cannot store.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not _price_in_range(value):
            return None
        return float(value)
    if not isinstance(value, str):
        return None
    cleaned = _PRICE_PREFIX_RE.sub("", value.strip()).replace(",", "").replace(" ", "")
    if not _VALID_AMOUNT_RE.fullmatch(cleaned):
        return None
    if not _price_in_range(cleaned):
        return None
    return float(cleaned)


class BarterCreate(BaseModel):
    """Payload for a new listing.

    Legacy callers post only title, price and listed_by; those still work.
    Identity fields (listed_by / seller_user_id / school_id) are ignored and
    derived from the authenticated parent by the repository.
    """
    title: str = Field(min_length=2, max_length=150)
    price: str | float | None = None
    icon: str | None = Field(default=None, max_length=10)
    listed_by: str | None = None
    description: str | None = None
    category: str | None = None
    listing_type: str = "sale"
    condition: str | None = None
    price_amount: float | None = None
    negotiable: bool = False
    exchange_item: str | None = Field(default=None, max_length=150)
    exchange_preferences: str | None = None
    pickup_location: str | None = Field(default=None, max_length=120)
    availability_notes: str | None = None
    status: str = "active"
    expires_at: datetime | None = None
    image_ids: list[int] = Field(default_factory=list)

    @field_validator("title", mode="before")
    @classmethod
    def _title_text(cls, value):
        return _trim_text(value)

    @field_validator("category")
    @classmethod
    def _category(cls, value):
        if value is not None and value not in CATEGORIES:
            raise ValueError(f"category must be one of {', '.join(CATEGORIES)}")
        return value

    @field_validator("condition")
    @classmethod
    def _condition(cls, value):
        if value is not None and value not in CONDITIONS:
            raise ValueError(f"condition must be one of {', '.join(CONDITIONS)}")
        return value

    @field_validator("image_ids")
    @classmethod
    def _images(cls, value):
        if len(value) > 8:
            raise ValueError("a listing can have at most 8 images")
        if len(set(value)) != len(value):
            raise ValueError("duplicate image ids are not allowed")
        return value

    @field_validator("price_amount")
    @classmethod
    def _price_range(cls, value):
        if value is not None and not _price_in_range(value):
            raise ValueError("price is outside the supported range")
        return value

    @model_validator(mode="after")
    def _rules(self):
        if self.listing_type not in LISTING_TYPES:
            raise ValueError("listing_type must be sale, exchange or free")
        if self.status not in ("draft", "active"):
            raise ValueError("a new listing can only be draft or active")

        # Keep the legacy display price in sync with the numeric price. Only
        # validated amounts are parsed; stray punctuation cannot produce a
        # nonsense value like `.1200.00` from a currency-prefixed price.
        amount = self.price_amount
        if amount is None:
            amount = _parse_price_amount(self.price)
        self.price_amount = amount
        if amount is not None and amount < 0:
            raise ValueError("price cannot be negative")

        if self.listing_type == "sale":
            # Non-negative is a rule for every sale listing; a missing price
            # is only fatal when the listing is published.
            if self.status == "active" and amount is None:
                raise ValueError("a published sale listing needs an asking price")
            self.price = self.price or _price_display(amount)
        elif self.listing_type == "free":
            self.price = "Free"
            self.price_amount = None
            self.negotiable = False
        else:
            self.price = "Exchange"
            self.price_amount = None
            self.negotiable = False
            if self.status == "active" and not (self.exchange_item or self.exchange_preferences):
                raise ValueError("an exchange listing needs an expected item or preferences")
        if self.status == "active" and not self.condition:
            raise ValueError("item condition is required for a published listing")
        return self


# Old seed scripts post only title/price/listed_by. They have no condition
# field, so the legacy endpoint supplies a safe default instead of rejecting
# them with a Pydantic error (which would surface as a 500).
LEGACY_DEFAULT_CONDITION = "good"


def _validate_legacy_payload(payload, model, *, exclude_unset: bool = False):
    if not isinstance(payload, dict):
        raise AppError("Listing payload must be a JSON object")
    try:
        return model.model_validate(payload).model_dump(exclude_unset=exclude_unset)
    except ValidationError as exc:
        errors = exc.errors()
        detail = errors[0].get("msg", "Invalid listing payload") if errors else "Invalid listing payload"
        raise AppError(f"Invalid listing payload: {detail}") from exc


def normalize_legacy_create_payload(payload) -> dict:
    if not isinstance(payload, dict):
        raise AppError("Listing payload must be a JSON object")
    data = dict(payload)
    if not data.get("condition"):
        data["condition"] = LEGACY_DEFAULT_CONDITION
    return _validate_legacy_payload(data, BarterCreate)


def normalize_legacy_update_payload(payload) -> dict:
    return _validate_legacy_payload(payload, BarterUpdate, exclude_unset=True)


class BarterUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=2, max_length=150)
    price: str | float | None = None
    icon: str | None = Field(default=None, max_length=10)
    description: str | None = None
    category: str | None = None
    listing_type: str | None = None
    condition: str | None = None
    price_amount: float | None = None
    negotiable: bool | None = None
    exchange_item: str | None = Field(default=None, max_length=150)
    exchange_preferences: str | None = None
    pickup_location: str | None = Field(default=None, max_length=120)
    availability_notes: str | None = None
    expires_at: datetime | None = None
    image_ids: list[int] | None = None

    @field_validator("title", "icon", mode="before")
    @classmethod
    def _trim_text_fields(cls, value):
        return _trim_text(value)

    @field_validator("price_amount")
    @classmethod
    def _price_range(cls, value):
        if value is not None and not _price_in_range(value):
            raise ValueError("price is outside the supported range")
        return value

    @field_validator("price")
    @classmethod
    def _legacy_price(cls, value):
        if value is not None and _parse_price_amount(value) is None:
            raise ValueError("price is outside the supported range")
        return value

    @model_validator(mode="before")
    @classmethod
    def _reject_explicit_nulls(cls, value):
        """Omission means 'leave unchanged'; null is not a valid new value."""
        if isinstance(value, dict):
            for field in ("title", "listing_type", "negotiable"):
                if field in value and value[field] is None:
                    raise ValueError(f"{field} cannot be null")
        return value

    @model_validator(mode="after")
    def _rules(self):
        if self.category is not None and self.category not in CATEGORIES:
            raise ValueError("unknown category")
        if self.condition is not None and self.condition not in CONDITIONS:
            raise ValueError("unknown condition")
        if self.listing_type is not None and self.listing_type not in LISTING_TYPES:
            raise ValueError("unknown listing_type")
        if self.price_amount is not None and self.price_amount < 0:
            raise ValueError("price cannot be negative")
        if self.image_ids is not None and len(self.image_ids) > 8:
            raise ValueError("a listing can have at most 8 images")
        return self


class ListingStatusUpdate(BaseModel):
    status: str

    @field_validator("status")
    @classmethod
    def _status(cls, value):
        if value not in LISTING_STATUSES:
            raise ValueError("unknown listing status")
        return value


class BarterRead(_DictModel):
    listing_id: int
    school_id: int
    title: str
    price: str
    icon: str | None = None
    listed_by: str
    seller_name: str | None = None
    seller_user_id: int | None = None
    description: str | None = None
    category: str | None = None
    listing_type: str = "sale"
    condition: str | None = None
    price_amount: float | None = None
    negotiable: bool = False
    exchange_item: str | None = None
    exchange_preferences: str | None = None
    pickup_location: str | None = None
    availability_notes: str | None = None
    status: str = "active"
    expires_at: datetime | None = None
    views: int = 0
    request_count: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    school_name: str | None = None
    images: list[dict] = Field(default_factory=list)
    is_favourite: bool = False
    is_own: bool = False


class BarterList(_DictModel):
    items: list[BarterRead]
    total: int
    page: int
    page_size: int


class BarterSummary(_DictModel):
    available_items: int
    my_active_listings: int
    my_pending_requests: int
    completed_exchanges: int
    school_name: str | None = None


class RequestCreate(BaseModel):
    listing_id: int
    request_type: str = "purchase"
    offered_price: float | None = None
    exchange_listing_id: int | None = None
    message: str | None = None

    @field_validator("request_type")
    @classmethod
    def _type(cls, value):
        if value not in REQUEST_TYPES:
            raise ValueError("unknown request type")
        return value

    @field_validator("offered_price", mode="before")
    @classmethod
    def _price(cls, value):
        # bool is an int subclass; Pydantic would silently coerce ``true`` to
        # 1.0. Check the raw value before float narrowing so a string with more
        # than two decimals cannot be rounded into the NUMERIC(12, 2) column.
        if isinstance(value, bool) or (value is not None and not _price_in_range(value)):
            raise ValueError("offered price is outside the supported range")
        return value


class CounterUpdate(BaseModel):
    counter_price: float = Field(gt=0)
    message: str | None = None

    @field_validator("counter_price", mode="before")
    @classmethod
    def _price(cls, value):
        if isinstance(value, bool) or not _price_in_range(value):
            raise ValueError("counter price must be at least 0.01 and have at most two decimals")
        if Decimal(str(value)) < Decimal("0.01"):
            raise ValueError("counter price must be at least 0.01 and have at most two decimals")
        return value


class BarterRequestRead(_DictModel):
    request_id: int
    school_id: int
    listing_id: int
    item_title: str
    seller_name: str
    requester_name: str
    request_type: str
    offered_price: float | None = None
    counter_price: float | None = None
    exchange_listing_id: int | None = None
    exchange_item_title: str | None = None
    message: str | None = None
    status: str
    revision: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    latest_update: str | None = None


class TransactionRead(_DictModel):
    transaction_id: int
    school_id: int
    listing_id: int | None = None
    item_title: str
    transaction_type: str
    my_role: str
    other_parent_name: str
    final_price: float | None = None
    status: str
    seller_confirmed_at: datetime | None = None
    buyer_confirmed_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime | None = None


class TransactionList(_DictModel):
    items: list[TransactionRead]
    total: int
    page: int
    page_size: int


class FavouriteRead(_DictModel):
    favourite_id: int
    listing_id: int
    title: str
    price: str
    listing_type: str
    status: str
    seller_name: str | None = None
    is_own: bool = False
    images: list[dict] = Field(default_factory=list)
    created_at: datetime | None = None


class ImageRead(_DictModel):
    image_id: int
    file_url: str


class InquiryCreate(BaseModel):
    listing_id: int
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("body", mode="before")
    @classmethod
    def _body_text(cls, value):
        return _trim_text(value)


class InquiryReply(BaseModel):
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("body", mode="before")
    @classmethod
    def _body_text(cls, value):
        return _trim_text(value)


class InquiryRead(_DictModel):
    inquiry_id: int
    school_id: int
    listing_id: int
    item_title: str
    other_parent_name: str
    status: str
    messages: list[dict]
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ReportCreate(BaseModel):
    listing_id: int
    reason: str
    details: str | None = None

    @field_validator("reason")
    @classmethod
    def _reason(cls, value):
        if value not in REPORT_REASONS:
            raise ValueError("unknown report reason")
        return value
