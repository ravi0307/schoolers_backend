from datetime import date, datetime

from pydantic import BaseModel, Field, field_validator, model_validator

from common.enums import BoardingStatus, DropStatus, RouteStatus, TripDirection
from common.security import validate_password_byte_length


def _password_within_bcrypt_limit(value: str) -> str:
    validate_password_byte_length(value)
    return value


class VehicleCreate(BaseModel):
    vehicle_number: str
    vehicle_type: str | None = None
    registration_number: str


class VehicleUpdate(BaseModel):
    vehicle_number: str | None = None
    vehicle_type: str | None = None
    registration_number: str | None = None
    is_active: bool | None = None


class VehicleRead(BaseModel):
    vehicle_id: int
    school_id: int
    vehicle_number: str
    vehicle_type: str | None
    registration_number: str
    is_active: bool

    class Config:
        from_attributes = True


class PilotCreate(BaseModel):
    # Credentials are optional: a driver can be recorded without portal access.
    username: str | None = None
    password: str | None = None
    full_name: str
    phone: str = ""
    email: str | None = None
    present_address: str | None = None
    permanent_address: str | None = None
    aadhaar_number: str | None = None
    dl_number: str | None = None
    license_expiry: date | None = None
    route_id: int | None = None

    @field_validator("password")
    @classmethod
    def password_within_bcrypt_limit(cls, value: str) -> str:
        _password_within_bcrypt_limit(value)
        return value


class PilotUpdate(BaseModel):
    username: str | None = None
    password: str | None = None
    full_name: str | None = None
    phone: str | None = None
    email: str | None = None
    present_address: str | None = None
    permanent_address: str | None = None
    aadhaar_number: str | None = None
    dl_number: str | None = None
    license_expiry: date | None = None
    route_id: int | None = None
    is_active: bool | None = None

    @field_validator("password")
    @classmethod
    def password_within_bcrypt_limit(cls, value: str | None) -> str | None:
        if value is not None:
            _password_within_bcrypt_limit(value)
        return value


class PilotRead(BaseModel):
    pilot_id: int
    staff_id: int | None = None
    user_id: int | None = None
    school_id: int
    role: str
    username: str | None = None
    full_name: str
    email: str | None
    phone: str
    present_address: str | None
    permanent_address: str | None
    aadhaar_number: str | None
    dl_number: str | None
    license_expiry: date | None = None
    route_id: int | None = None
    is_active: bool

    class Config:
        from_attributes = True


class RouteCreate(BaseModel):
    name: str
    vehicle: str
    driver_pilot_id: int | None = None
    status: str = "Scheduled"


class RouteUpdate(BaseModel):
    name: str | None = None
    vehicle: str | None = None
    # driver_name is intentionally not writable: it is derived from the driver.
    driver_pilot_id: int | None = None
    status: str | None = None


class RouteRead(BaseModel):
    route_id: int
    school_id: int
    name: str
    vehicle: str
    # Derived from the assigned driver, so the parent portal keeps working.
    driver_name: str | None = None
    status: str

    class Config:
        from_attributes = True


class StopCreate(BaseModel):
    stop_name: str | None = None
    pickup_time: str | None = None
    pickup_order: int = 1
    drop_time: str | None = None
    drop_order: int = 1
    # Legacy single-direction fields remain accepted during the API transition.
    name: str | None = None
    stop_time: str | None = None
    stop_type: str | None = None
    stop_order: int | None = None

    @model_validator(mode="after")
    def normalize_legacy_fields(self):
        if self.stop_name is None:
            self.stop_name = self.name
        if self.stop_type == "pickup" and self.pickup_time is None:
            self.pickup_time = self.stop_time
            if self.stop_order is not None:
                self.pickup_order = self.stop_order
        if self.stop_type == "drop" and self.drop_time is None:
            self.drop_time = self.stop_time
            if self.stop_order is not None:
                self.drop_order = self.stop_order
        if not self.stop_name:
            raise ValueError("stop_name is required")
        if not self.pickup_time and not self.drop_time:
            raise ValueError("pickup_time or drop_time is required")
        return self


class StopUpdate(BaseModel):
    stop_name: str | None = None
    pickup_time: str | None = None
    pickup_order: int | None = None
    drop_time: str | None = None
    drop_order: int | None = None
    # Legacy single-direction fields remain accepted during the API transition.
    name: str | None = None
    stop_time: str | None = None
    stop_type: str | None = None
    stop_order: int | None = None

    @model_validator(mode="after")
    def normalize_legacy_fields(self):
        if self.stop_name is None:
            self.stop_name = self.name
        if self.stop_type == "pickup" and self.pickup_time is None:
            self.pickup_time = self.stop_time
            self.pickup_order = self.stop_order
        if self.stop_type == "drop" and self.drop_time is None:
            self.drop_time = self.stop_time
            self.drop_order = self.stop_order
        return self


class StopRead(BaseModel):
    stop_id: int
    route_id: int
    stop_name: str
    pickup_time: str | None
    pickup_order: int | None
    drop_time: str | None
    drop_order: int | None
    pickup_stop_id: int | None = None
    drop_stop_id: int | None = None
    is_active: bool = True



class RouteStudentRead(BaseModel):
    id: int
    route_id: int
    student_id: int
    student_name: str
    admission_no: str
    photo_url: str | None = None
    parent_name: str | None = None
    class_name: str | None = None
    status: str
    pickup_stop_id: int | None = None
    drop_stop_id: int | None = None
    pickup_stop_name: str | None = None
    drop_stop_name: str | None = None


class RouteStudentAssign(BaseModel):
    pickup_stop_id: int | None = None
    drop_stop_id: int | None = None


class RouteStudentStatusUpdate(BaseModel):
    status: str  # 'pending' | 'picked' | 'dropped'
    stop_id: int | None = None

    @field_validator("status")
    @classmethod
    def _status_must_be_known(cls, value: str) -> str:
        if value not in {"pending", "picked", "dropped"}:
            raise ValueError("status must be pending, picked or dropped")
        return value


class ParentPickDropRead(BaseModel):
    """Pick/drop snapshot for one of the logged-in parent's children."""

    student_id: int
    student_name: str
    admission_no: str
    route_id: int | None = None
    route_name: str | None = None
    vehicle: str | None = None
    driver_name: str | None = None
    status: str = "not_assigned"  # 'pending' | 'picked' | 'dropped' | 'not_assigned'
    # The route's stop schedule, in boarding order. Without this a parent sees
    # only "Route 1 / Picked up" and cannot tell where or when. Note the stops
    # belong to the route, not to the child: route_students does not record
    # which stop a given student boards at, so this is the full route stop
    # list and the client decides which one is next.
    stops: list[StopRead] = Field(default_factory=list)


class ParentJourneyStopRead(BaseModel):
    stop_id: int
    stop_name: str
    stop_order: int
    pickup_time: str | None = None
    drop_time: str | None = None
    arrived_at: datetime | None = None
    pickup_completed_at: datetime | None = None
    drop_completed_at: datetime | None = None
    is_current: bool = False
    is_completed: bool = False
    is_child_pickup: bool = False
    is_child_drop: bool = False


class ParentJourneyActivityRead(BaseModel):
    stop_id: int | None = None
    stop_name: str | None = None
    scheduled_time: str | None = None
    actual_at: datetime | None = None
    status: str
    journey_date: date


class ParentVehicleStatusRead(BaseModel):
    student_id: int
    student_name: str
    class_name: str | None = None
    journey_date: date
    has_transport_assignment: bool
    route_id: int | None = None
    route_name: str | None = None
    vehicle: str | None = None
    pilot_name: str | None = None
    status: str | None = None
    current_stop_id: int | None = None
    current_stop: str | None = None
    scheduled_departure: str | None = None
    expected_arrival: str | None = None
    actual_started_at: datetime | None = None
    actual_completed_at: datetime | None = None
    last_updated: datetime | None = None
    total_stops: int = 0
    completed_stops: int = 0
    progress_percent: int = 0
    pickup: ParentJourneyActivityRead
    drop: ParentJourneyActivityRead
    stops: list[ParentJourneyStopRead] = Field(default_factory=list)


class TripSummaryRead(BaseModel):
    """Base read model for a historical trip. Shared by admin, pilot and parent."""

    trip_id: int
    trip_date: date
    route_id: int
    route_name: str
    direction: str  # 'pickup' | 'drop'
    status: str  # 'scheduled' | 'in_progress' | 'completed' | 'cancelled'
    pilot_id: int | None = None
    driver_name: str | None = None
    vehicle: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    cancelled_at: datetime | None = None


class AdminTripRead(TripSummaryRead):
    """Admin-facing summary; adds the server-computed outcome summary string."""

    outcome_summary: str = ""
    student_count: int = 0
    boarded_count: int = 0
    did_not_board_count: int = 0
    dropped_count: int = 0
    pending_pickup_count: int = 0
    pending_drop_count: int = 0
    pending_count: int = 0
    drop_not_recorded_count: int = 0


class AdminTripHistorySummaryRead(BaseModel):
    total: int = 0
    completed: int = 0
    incomplete: int = 0
    cancelled: int = 0
    pickup: int = 0
    drop: int = 0


class AdminTripHistoryPageRead(BaseModel):
    items: list[AdminTripRead] = Field(default_factory=list)
    total: int = 0
    page: int
    page_size: int
    total_pages: int = 0
    summary: AdminTripHistorySummaryRead
    vehicle_options: list[str] = Field(default_factory=list)


class TripStudentRead(BaseModel):
    """One student's boarding/drop snapshot within a trip."""

    student_id: int
    student_name: str
    boarding_status: str  # 'pending' | 'picked' | 'did_not_board'
    boarding_at: datetime | None = None
    boarding_stop_id: int | None = None
    drop_status: str  # 'pending' | 'dropped' | 'drop_not_recorded'
    drop_at: datetime | None = None
    drop_stop_id: int | None = None


class AdminTripStopProgressRead(BaseModel):
    stop_id: int
    stop_name: str
    stop_order: int | None = None
    stop_type: str | None = None
    scheduled_time: str | None = None
    arrived_at: datetime | None = None
    pickup_completed_at: datetime | None = None
    drop_completed_at: datetime | None = None
    is_completed: bool = False


class AdminTripDetailRead(AdminTripRead):
    """Full admin detail: summary + cancellation/reopen history + students."""

    stop_progress: list[AdminTripStopProgressRead] = Field(default_factory=list)
    cancelled_by: int | None = None
    cancellation_reason: str | None = None
    reopened_at: datetime | None = None
    reopened_by: int | None = None
    reopen_reason: str | None = None
    students: list[TripStudentRead] = Field(default_factory=list)


class VehicleMonitorStudentRead(BaseModel):
    student_id: int
    student_name: str
    class_name: str | None = None
    pickup_route_stop_id: int | None = None
    pickup_stop_name: str | None = None
    drop_route_stop_id: int | None = None
    drop_stop_name: str | None = None
    boarding_status: str
    boarding_at: datetime | None = None
    boarding_stop_id: int | None = None
    drop_status: str
    drop_at: datetime | None = None
    drop_stop_id: int | None = None


class VehicleMonitorStopRead(BaseModel):
    stop_id: int
    stop_name: str
    scheduled_time: str
    stop_order: int
    status: str
    actual_at: datetime | None = None
    student_count: int
    completed_count: int
    pending_count: int


class VehicleMonitorTripRead(BaseModel):
    trip_id: int | None = None
    trip_date: date
    route_id: int
    route_name: str
    destination_name: str | None = None
    direction: str
    status: str
    vehicle: str | None = None
    pilot_id: int | None = None
    pilot_name: str | None = None
    scheduled_departure: str | None = None
    expected_arrival: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancellation_reason: str | None = None
    current_stop: str | None = None
    total_stops: int
    completed_stops: int
    progress_percent: int
    last_updated: datetime | None = None
    total_students: int
    picked_up_count: int
    dropped_count: int
    pending_pickup_count: int
    pending_drop_count: int
    stops: list[VehicleMonitorStopRead] = Field(default_factory=list)
    students: list[VehicleMonitorStudentRead] = Field(default_factory=list)


class ParentTripRead(TripSummaryRead):
    """A trip as seen by a parent: trip facts + this child's own snapshot.

    Scheduled times are the route's own recorded stop times for the trip's
    direction. They are strings ("07:45") exactly as stored, and stay None when
    the route has no stops for that direction - nothing is invented here.
    """

    boarding_status: str  # 'pending' | 'picked' | 'did_not_board'
    boarding_at: datetime | None = None
    boarding_stop_id: int | None = None
    boarding_stop_name: str | None = None
    drop_status: str  # 'pending' | 'dropped' | 'drop_not_recorded'
    drop_at: datetime | None = None
    drop_stop_id: int | None = None
    drop_stop_name: str | None = None
    scheduled_start: str | None = None
    scheduled_end: str | None = None
    scheduled_time: str | None = None


class ParentTripStudentRead(BaseModel):
    """The child a parent detail view is about. School name is the trip's own
    school, resolved server-side; the client never supplies it."""

    student_id: int
    name: str
    class_name: str | None = None
    photo_url: str | None = None
    admission_no: str | None = None
    school_name: str | None = None


class ParentTripStopProgressRead(BaseModel):
    """One genuinely recorded stop-progress row. No rows are synthesized for
    stops the pilot never logged."""

    stop_id: int
    stop_name: str
    stop_order: int | None = None
    stop_type: str | None = None
    scheduled_time: str | None = None
    arrived_at: datetime | None = None
    pickup_completed_at: datetime | None = None
    drop_completed_at: datetime | None = None
    is_completed: bool = False


class ParentTripDetailRead(ParentTripRead):
    """One of the parent's own child's trips, with the child identity and the
    journey's recorded stop progress. Remarks/incidents are not stored by the
    transport service, so they are intentionally absent rather than faked."""

    student: ParentTripStudentRead
    cancellation_reason: str | None = None
    reopened_at: datetime | None = None
    stop_progress: list[ParentTripStopProgressRead] = Field(default_factory=list)


class PilotStudentRead(BaseModel):
    """One student's historical TripStudent snapshot on a pilot's own trip."""

    student_id: int
    student_name: str
    boarding_status: str  # 'pending' | 'picked' | 'did_not_board'
    boarding_at: datetime | None = None
    boarding_stop_id: int | None = None
    boarding_stop_name: str | None = None
    drop_status: str  # 'pending' | 'dropped' | 'drop_not_recorded'
    drop_at: datetime | None = None
    drop_stop_id: int | None = None
    drop_stop_name: str | None = None


class PilotTripDetailRead(TripSummaryRead):
    """Detail of ONE of the pilot's own trips plus its historical TripStudent
    roster. Adds the trip's cancellation/reopen context a pilot needs but keeps
    Admin-only audit fields (cancelled_by/reopened_by) and the server-computed
    outcome_summary out of the pilot response."""

    cancellation_reason: str | None = None
    reopened_at: datetime | None = None
    reopen_reason: str | None = None
    students: list[PilotStudentRead] = Field(default_factory=list)


class TripCreate(BaseModel):
    """Create the day's trip for a route.

    Only identity inputs come from the client. Everything else (school scope,
    pilot, driver_name, vehicle) is snapshotted server-side from the route's
    own records, never trusted from the payload.
    """

    route_id: int
    trip_date: date
    direction: str = "pickup"

    @field_validator("direction")
    @classmethod
    def _direction_must_be_known(cls, value: str) -> str:
        allowed = {member.value for member in TripDirection}
        if value not in allowed:
            raise ValueError("direction must be 'pickup' or 'drop'")
        return value


class TripStudentUpdate(BaseModel):
    """Outcome snapshot for one student on an in-progress trip.

    Timestamps are recorded server-side; the client only reports which status
    applied and, when explicitly selected, the stop it happened at.
    """

    boarding_status: str | None = None
    boarding_stop_id: int | None = None
    drop_status: str | None = None
    drop_stop_id: int | None = None

    @field_validator("boarding_status")
    @classmethod
    def _boarding_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in {member.value for member in BoardingStatus}:
            raise ValueError("boarding_status must be pending, picked or did_not_board")
        return value

    @field_validator("drop_status")
    @classmethod
    def _drop_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in {member.value for member in DropStatus}:
            raise ValueError("drop_status must be pending, dropped or drop_not_recorded")
        return value

    @model_validator(mode="after")
    def _at_least_one_field(self):
        if all(v is None for v in (self.boarding_status, self.boarding_stop_id,
                                   self.drop_status, self.drop_stop_id)):
            raise ValueError("at least one outcome field is required")
        return self


def _not_blank(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("must not be blank")
    return stripped


class TripCancel(BaseModel):
    cancellation_reason: str

    @field_validator("cancellation_reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        return _not_blank(value)


class TripReopen(BaseModel):
    reopen_reason: str

    @field_validator("reopen_reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        return _not_blank(value)


# ============================================================================
# JOURNEY / RUNNING STATUS SCHEMAS (no GPS)
# ============================================================================

_JOURNEY_STATUSES = {
    member.value for member in RouteStatus
}  # type: ignore[name-defined]


class JourneyAction(BaseModel):
    """Base payload for driver journey actions.

    Timestamps are always server-side; the client reports intent and, where
    applicable, the stop being acted on plus an optional reason.
    """

    stop_id: int | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _delay_requires_reason(self):
        return self


class StartRoute(JourneyAction):
    """Start a route's journey.

    `mode` chooses "starting_soon" (driver about to depart) or "running"
    (departing now). Defaults to "running".
    """

    mode: str = "running"

    @field_validator("mode")
    @classmethod
    def _mode_must_be_known(cls, value: str) -> str:
        if value not in ("starting_soon", "running"):
            raise ValueError("mode must be 'starting_soon' or 'running'")
        return value


class MarkArrivedAtStop(JourneyAction):
    """Driver has arrived at a stop (sets the route's current stop)."""

    stop_id: int  # required for this action


class MarkPickupCompleted(JourneyAction):
    """Pickup completed at the current/last-arrived stop."""

    stop_id: int


class MarkDropCompleted(JourneyAction):
    """Drop completed at the current/last-arrived stop."""

    stop_id: int


class MarkDelayed(JourneyAction):
    """Mark the journey delayed. Reason is required."""

    reason: str

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        return _not_blank(value)


class CompleteRoute(JourneyAction):
    """Complete the route. Requires all stops to be completed."""

    confirm: bool = False

    @field_validator("confirm")
    @classmethod
    def _confirm_must_be_true(cls, value: bool) -> bool:
        if not value:
            raise ValueError("completing a route requires explicit confirmation")
        return value


class CancelRoute(JourneyAction):
    """Cancel the journey. Requires confirmation and a reason."""

    confirm: bool = False
    reason: str

    @field_validator("confirm")
    @classmethod
    def _confirm_must_be_true(cls, value: bool) -> bool:
        if not value:
            raise ValueError("cancelling a journey requires explicit confirmation")
        return value

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        return _not_blank(value)


class RouteStopProgressRead(BaseModel):
    """One stop's progress within a route's live journey."""

    stop_id: int
    stop_name: str
    stop_order: int | None = None
    stop_type: str | None = None
    scheduled_time: str | None = None
    arrived_at: datetime | None = None
    pickup_completed_at: datetime | None = None
    drop_completed_at: datetime | None = None
    is_completed: bool = False

    class Config:
        from_attributes = True


class RouteStatusHistoryRead(BaseModel):
    """One entry in a route's status-change audit trail."""

    history_id: int
    from_status: str | None = None
    to_status: str
    action: str | None = None
    reason: str | None = None
    changed_by: int | None = None
    changed_by_name: str | None = None
    changed_at: datetime

    class Config:
        from_attributes = True


class RouteJourneyRead(BaseModel):
    """Full journey view for a route: route fields + stop-wise progress +
    journey summary. Used by the route details screen (vertical timeline)."""

    route_id: int
    school_id: int
    name: str
    vehicle: str
    driver_name: str | None = None
    driver_pilot_id: int | None = None
    status: str
    current_stop: str | None = None
    current_stop_id: int | None = None
    delay_reason: str | None = None
    last_status_update: datetime | None = None
    actual_started_at: datetime | None = None
    actual_completed_at: datetime | None = None
    scheduled_departure: str | None = None
    expected_arrival: str | None = None
    stops_completed: int = 0
    total_stops: int = 0
    progress_percent: float = 0.0
    stops: list[RouteStopProgressRead] = Field(default_factory=list)
    history: list[RouteStatusHistoryRead] = Field(default_factory=list)

    class Config:
        from_attributes = True


# Update RouteRead to carry journey fields so the existing route listing can
# show status badges and progress without a separate endpoint.
class RouteRead(BaseModel):
    route_id: int
    school_id: int
    name: str
    vehicle: str
    driver_name: str | None = None
    status: str
    current_stop_id: int | None = None
    current_stop: str | None = None
    stops_completed: int = 0
    total_stops: int = 0
    delay_reason: str | None = None
    last_status_update: datetime | None = None

    class Config:
        from_attributes = True
