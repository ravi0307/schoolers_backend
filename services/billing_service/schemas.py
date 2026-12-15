from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


Cycle = Literal["monthly", "quarterly", "yearly"]
InvoiceStatus = Literal["unpaid", "paid", "overdue"]


def months_for_cycle(cycle: str) -> int:
    return {"monthly": 1, "quarterly": 3, "yearly": 12}[cycle]


class BillingConfigWrite(BaseModel):
    billing_cycle: Cycle
    billing_months: int
    per_student_monthly_rate: Decimal = Field(ge=Decimal("10.00"), max_digits=12, decimal_places=2)
    gst_rate: Decimal | None = Field(default=None, ge=0, max_digits=5, decimal_places=2)
    is_enabled: bool = True
    school_gstin: str | None = Field(default=None, max_length=15)

    @model_validator(mode="after")
    def cycle_months_match(self):
        if self.billing_months != months_for_cycle(self.billing_cycle):
            raise ValueError("Billing duration must match the selected cycle")
        return self

    @field_validator("school_gstin", mode="before")
    @classmethod
    def gstin_format(cls, value):
        # Strip/upper-case before the length constraint and reject anything
        # that would later be refused when an invoice is generated. Non-strings
        # are rejected explicitly: this runs before type validation.
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("Enter a valid GSTIN")
        value = value.strip()
        if not value:
            return None
        value = value.upper()
        if not gstin_is_valid(value):
            raise ValueError("Enter a valid GSTIN")
        return value


class SupplierConfigWrite(BaseModel):
    supplier_name: str = Field(min_length=1, max_length=180)
    supplier_address: str = Field(min_length=1, max_length=500)
    supplier_state: str = Field(min_length=1, max_length=80)
    supplier_state_code: str | None = Field(default=None, pattern=r"^\d{2}$")
    supplier_gstin: str | None = Field(default=None, max_length=15)
    default_gst_rate: Decimal = Field(ge=0, max_digits=5, decimal_places=2)

    @field_validator("supplier_gstin")
    @classmethod
    def gstin_format(cls, value):
        if value and not gstin_is_valid(value):
            raise ValueError("Enter a valid GSTIN")
        return value.upper() if value else value

    @model_validator(mode="after")
    def gstin_state_matches_code(self):
        if self.supplier_gstin and self.supplier_state_code and self.supplier_gstin[:2] != self.supplier_state_code:
            raise ValueError("Supplier GSTIN state prefix must match the registered state code")
        return self


class PreviewRequest(BaseModel):
    period_start: date
    billing_cycle: Cycle | None = None
    billing_months: int | None = Field(default=None, ge=1, le=12)
    per_student_monthly_rate: Decimal | None = Field(default=None, ge=Decimal("10.00"), max_digits=12, decimal_places=2)
    gst_rate: Decimal | None = Field(default=None, ge=0, max_digits=5, decimal_places=2)

    @model_validator(mode="after")
    def cycle_months_match(self):
        # The stored configuration supplies the cycle when the request omits it,
        # so a bare `billing_months` would otherwise be paired with whatever
        # cycle the school happens to have (e.g. monthly with 2 months).
        if self.billing_months is not None and self.billing_cycle is None:
            raise ValueError("billing_cycle is required when billing_months is provided")
        if self.billing_cycle and self.billing_months is not None and self.billing_months != months_for_cycle(self.billing_cycle):
            raise ValueError("Billing duration must match the selected cycle")
        if self.billing_cycle and self.billing_months is None:
            self.billing_months = months_for_cycle(self.billing_cycle)
        return self


class InvoiceCreate(BaseModel):
    school_id: int = Field(gt=0)
    period_start: date
    due_date: date


class PaymentCreate(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    payment_date: date
    payment_reference: str | None = Field(default=None, max_length=120)
    remarks: str | None = Field(default=None, max_length=500)


class InvoiceQuery(BaseModel):
    school_id: int | None = None
    cycle: Cycle | None = None
    status: InvoiceStatus | None = None
    invoice_from: date | None = None
    invoice_to: date | None = None
    period_from: date | None = None
    period_to: date | None = None
    due_from: date | None = None
    due_to: date | None = None
    overdue: bool = False
    search: str | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=25, ge=1, le=100)


class ORMRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)


def gstin_is_valid(value: str) -> bool:
    import re
    return bool(re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", value.upper()))
