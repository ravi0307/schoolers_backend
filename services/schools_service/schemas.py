import re
from datetime import datetime
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

# Same format the billing service enforces before a GSTIN is used for GST
# selection, so a school can never be saved with a value invoicing will reject.
_GSTIN_PATTERN = re.compile(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]")


def normalize_gstin(value: str | None) -> str | None:
    """Upper-case and validate a school GSTIN; blank values become None.

    Runs as a ``mode="before"`` validator, so the raw request value can be any
    JSON type. Non-strings are rejected here (a bare ``123`` would otherwise
    raise ``AttributeError`` on ``.strip()`` and surface as a 500).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Enter a valid GSTIN")
    cleaned = value.strip().upper()
    if not cleaned:
        return None
    if len(cleaned) != 15 or not _GSTIN_PATTERN.fullmatch(cleaned):
        raise ValueError("Enter a valid GSTIN")
    return cleaned


class SchoolBase(BaseModel):
    name: str
    code: str | None = Field(default=None, max_length=20, pattern=r"^[A-Za-z0-9_-]{2,20}$")
    school_type: str | None = Field(default=None, max_length=40)
    category: str | None = Field(default=None, max_length=40)
    established_year: int | None = Field(default=None, ge=1800, le=2100)
    address: str
    pincode: str
    city: str
    state: str
    gstin: str | None = Field(default=None, max_length=15)
    country: str = "India"
    primary_contact: str
    alternative_contact: str | None = Field(
        default=None,
        validation_alias=AliasChoices("alternative_contact", "alternate_contact"),
    )
    primary_email: str
    alternative_email: str | None = Field(
        default=None,
        validation_alias=AliasChoices("alternative_email", "alternate_email"),
    )
    first_name: str | None = None
    last_name: str | None = None
    logo_url: str | None = None


class SchoolCreate(SchoolBase):
    """Onboarding payload.

    Feature flags are accepted here so a school can be created and configured
    in one request; they are ordinary columns on ``schools`` and default off.
    The logo is applied after creation (its upload endpoint needs a school id).
    """

    route_enabled: bool = False
    website_enabled: bool = False
    library_enabled: bool = False
    fees_enabled: bool = False
    salary_enabled: bool = False
    examinations_enabled: bool = False
    status: Literal["Active", "Inactive"] = "Active"

    @field_validator("gstin", mode="before")
    @classmethod
    def gstin_format(cls, value):
        # Runs before the length constraint so surrounding whitespace is
        # stripped instead of counting towards the 15-character limit. Kept on
        # the write models only: a legacy row that predates validation must
        # still serialise through SchoolRead.
        return normalize_gstin(value)


class SchoolUpdate(BaseModel):
    name: str | None = None
    code: str | None = Field(default=None, max_length=20, pattern=r"^[A-Za-z0-9_-]{2,20}$")
    school_type: str | None = Field(default=None, max_length=40)
    category: str | None = Field(default=None, max_length=40)
    established_year: int | None = Field(default=None, ge=1800, le=2100)
    address: str | None = None
    pincode: str | None = None
    city: str | None = None
    state: str | None = None
    gstin: str | None = Field(default=None, max_length=15)
    country: str | None = None
    primary_contact: str | None = None
    alternative_contact: str | None = Field(
        default=None,
        validation_alias=AliasChoices("alternative_contact", "alternate_contact"),
    )
    primary_email: str | None = None
    alternative_email: str | None = Field(
        default=None,
        validation_alias=AliasChoices("alternative_email", "alternate_email"),
    )
    first_name: str | None = None
    last_name: str | None = None
    logo_url: str | None = None

    @field_validator("gstin", mode="before")
    @classmethod
    def gstin_format(cls, value):
        # See SchoolCreate.gstin_format: write models only.
        return normalize_gstin(value)


class FeatureFlags(BaseModel):
    """Write model for PATCH /schools/{id}/features (master only).

    extra="forbid": an unsupported feature key is a 422 instead of being
    silently ignored, so a client can never believe it flipped a feature
    the backend does not have.
    """

    model_config = ConfigDict(extra="forbid")

    route_enabled: bool | None = None
    website_enabled: bool | None = None
    library_enabled: bool | None = None
    fees_enabled: bool | None = None
    salary_enabled: bool | None = None
    examinations_enabled: bool | None = None


class SchoolFeatures(BaseModel):
    """Effective feature configuration for one school (read model).

    Served by GET /schools/{id}/features to the Master Admin (any school)
    and a School Admin (own school only).
    """

    school_id: int
    route_enabled: bool
    website_enabled: bool
    library_enabled: bool
    fees_enabled: bool
    salary_enabled: bool
    examinations_enabled: bool


class SchoolStatusUpdate(BaseModel):
    # Validated: the column is varchar(10) and only these two labels have
    # meaning. Arbitrary strings used to reach the database and could 500.
    status: Literal["Active", "Inactive"]


class SchoolRead(SchoolBase):
    school_id: int
    status: str
    created_at: datetime | None = None
    marking_system: str = "marks"
    examinations_enabled: bool = False
    route_enabled: bool
    website_enabled: bool
    library_enabled: bool
    fees_enabled: bool
    salary_enabled: bool
    # The Sub-Master whose billing scope contains this school. NULL means
    # Master-only: pre-existing schools keep NULL until a Master assigns them.
    # This is the dedicated billing ownership field, separate from created_by_user_id
    # (which tracks operational/portal ownership).
    billing_owner_user_id: int | None = None
    created_by_user_id: int | None = None

    class Config:
        from_attributes = True


class SchoolOwnerUpdate(BaseModel):
    """Master-only reassignment of a school's Sub-Master billing owner.

    ``null`` clears ownership, returning the school to Master-only, which is
    also where schools created before the billing rollout start.
    The field is required so an empty/misspelled request is rejected rather
    than silently clearing the owner; an explicit ``null`` still clears.
    """

    owner_user_id: int | None = Field(..., ge=1)


class SchoolStats(BaseModel):
    teachers: int
    staff: int
    students: int
    parents: int

class MarkingSystemUpdate(BaseModel):
    """Switch the school's marking system.

    `confirm` is required when the school already has marks or published
    examinations: switching only affects NEW examinations and entries
    (published history keeps its captured format), and the confirmation
    proves the admin saw the impact counts from the 409 response.
    """

    marking_system: Literal["marks", "grades"]
    confirm: bool = False


class SchoolAuditRead(BaseModel):
    """One recorded school-management operation, for the Activity drawer."""

    audit_id: int
    action: str
    actor_username: str | None = None
    actor_role: str | None = None
    details: dict | None = None
    created_at: datetime | None = None
