from datetime import datetime
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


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

    class Config:
        from_attributes = True


class SchoolWithCredentials(SchoolRead):
    """SchoolRead plus the freshly-issued admin login credentials.

    Returned only when a school admin account is provisioned/rotated by the
    create/update endpoints; every other school endpoint stays on SchoolRead.
    """

    admin_username: str | None = None
    admin_password: str | None = None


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
