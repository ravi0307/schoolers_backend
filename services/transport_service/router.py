from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.orm import Session

from common.database import get_db
from common.dependencies import (
    require_feature, require_role, require_school_scope, require_active_role,
    CurrentUser,
)
from common.enums import TripDirection, TripStatus
from common.exceptions import AppError, ForbiddenError, NotFoundError
from common.models import RouteStop, Student, Trip, TripStudent
from common.parent_notifications import notify_parents_for_student, schedule_deliveries
import repository as repo
from schemas import (
    VehicleCreate, VehicleUpdate, VehicleRead,
    PilotCreate, PilotUpdate, PilotRead,
    RouteCreate, RouteUpdate, RouteRead, StopCreate, StopUpdate, StopRead,
    RouteStudentRead, RouteStudentAssign, RouteStudentStatusUpdate, ParentPickDropRead,
    AdminTripDetailRead, AdminTripHistoryPageRead, AdminTripRead, ParentTripDetailRead,
    ParentTripRead, TripSummaryRead,
    PilotTripDetailRead,
    VehicleMonitorTripRead,
    TripCancel, TripCreate, TripReopen, TripStudentRead, TripStudentUpdate,
    StartRoute, MarkArrivedAtStop, MarkPickupCompleted, MarkDropCompleted,
    MarkDelayed, CompleteRoute, CancelRoute, JourneyAction,
    RouteJourneyRead, ParentVehicleStatusRead,
)

router = APIRouter(prefix="/routes", tags=["transport"])


@router.get("/vehicles", response_model=list[VehicleRead])
def list_vehicles(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    return repo.list_vehicles(db, school_id)


@router.post("/vehicles", response_model=VehicleRead, status_code=201)
def create_vehicle(
    payload: VehicleCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("route_enabled")),
    current_user: CurrentUser = Depends(require_active_role("admin")),
):
    return repo.create_vehicle(db, school_id, payload.model_dump())


@router.put("/vehicles/{vehicle_id}", response_model=VehicleRead)
@router.patch("/vehicles/{vehicle_id}", response_model=VehicleRead)
def update_vehicle(
    vehicle_id: int,
    payload: VehicleUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("route_enabled")),
    # require_active_role: vehicle removal is persistent inventory mutation, so
    # a token issued before the account was demoted must not keep working.
    current_user: CurrentUser = Depends(require_active_role("admin")),
):
    # get_vehicle_for_update (not get_vehicle): the endpoint must be able to
    # reach an inactive vehicle to reactivate it.
    vehicle = repo.get_vehicle_for_update(db, school_id, vehicle_id)
    if not vehicle:
        raise NotFoundError("Vehicle not found")
    return repo.update_vehicle(db, vehicle, payload.model_dump(exclude_unset=True))


@router.get("/vehicles/{vehicle_id}", response_model=VehicleRead)
def get_vehicle(
    vehicle_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    vehicle = repo.get_vehicle(db, school_id, vehicle_id)
    if not vehicle:
        raise NotFoundError("Vehicle not found")
    return vehicle


@router.get("/pilots", response_model=list[PilotRead])
def list_pilots(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.list_pilots(db, school_id)


@router.post("/pilots", response_model=PilotRead, status_code=201)
def create_pilot(
    payload: PilotCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("route_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.create_pilot(school_id=school_id, db=db, data=payload.model_dump())


@router.put("/pilots/{pilot_id}", response_model=PilotRead)
@router.patch("/pilots/{pilot_id}", response_model=PilotRead)
def update_pilot(
    pilot_id: int,
    payload: PilotUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("route_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    pilot = repo.get_pilot(db, school_id, pilot_id)
    if not pilot:
        raise NotFoundError("Pilot not found")
    pilot_record, staff_record, user = pilot
    return repo.update_pilot(
        db, pilot_record, staff_record, user, payload.model_dump(exclude_unset=True)
    )


@router.get("/pilots/{pilot_id}", response_model=PilotRead)
def get_pilot(
    pilot_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    pilot = repo.get_pilot(db, school_id, pilot_id)
    if not pilot:
        raise NotFoundError("Pilot not found")
    return repo._pilot_response(*pilot)


@router.get("", response_model=list[RouteRead])
def list_routes(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot", "staff")),
):
    return repo.list_routes_with_journey(
        db,
        school_id,
        staff_id=current_user.linked_person_id if current_user.role == "pilot" else None,
    )


@router.post("", response_model=RouteRead, status_code=201)
def create_route(
    payload: RouteCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("route_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.create_route(db, school_id, payload.model_dump())


@router.patch("/{route_id}", response_model=RouteRead)
def update_route(
    route_id: int,
    payload: RouteUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("route_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    route = repo.get_route(db, school_id, route_id)
    if not route:
        raise NotFoundError("Route not found")
    return repo.update_route(db, route, payload.model_dump(exclude_unset=True))


@router.delete("/{route_id}", status_code=204)
def delete_route(
    route_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("route_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    route = repo.get_route(db, school_id, route_id)
    if not route:
        raise NotFoundError("Route not found")
    repo.delete_route(db, route)


# --- Journey / running status (no GPS) -------------------------------------
# Driver-facing journey actions. Identity for a pilot comes from the JWT's
# linked_person_id (staff_id); an admin may act on any in-school route.
# Driver authorization is enforced inside the repository helpers.

_JOURNEY_ROLES = ("admin", "pilot")


def _authorize_pilot_route(
    db: Session, school_id: int, route_id: int, current_user: CurrentUser,
) -> None:
    if current_user.role == "pilot" and (
        current_user.linked_person_id is None
        or not repo._is_driver_assigned(
            db, school_id, route_id, current_user.linked_person_id
        )
    ):
        raise ForbiddenError("This route is not assigned to you")


@router.post("/{route_id}/start", response_model=RouteRead)
def start_route(
    route_id: int,
    payload: StartRoute,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """Start a journey: Scheduled -> Starting Soon | Running."""
    _authorize_pilot_route(db, school_id, route_id, current_user)
    return repo.start_route(
        db,
        school_id=school_id,
        route_id=route_id,
        actor=current_user.user_id,
        staff_id=current_user.linked_person_id,
        mode=payload.mode,
    )


@router.post("/{route_id}/arrived", response_model=RouteRead)
def mark_arrived_at_stop(
    route_id: int,
    payload: MarkArrivedAtStop,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """Driver has arrived at a stop; sets the route's current stop."""
    _authorize_pilot_route(db, school_id, route_id, current_user)
    return repo.mark_arrived_at_stop(
        db,
        school_id=school_id,
        route_id=route_id,
        actor=current_user.user_id,
        staff_id=current_user.linked_person_id,
        stop_id=payload.stop_id,
    )


@router.post("/{route_id}/pickup-completed", response_model=RouteRead)
def mark_pickup_completed(
    route_id: int,
    payload: MarkPickupCompleted,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """Pickup completed at a stop."""
    _authorize_pilot_route(db, school_id, route_id, current_user)
    return repo.mark_pickup_completed(
        db,
        school_id=school_id,
        route_id=route_id,
        actor=current_user.user_id,
        staff_id=current_user.linked_person_id,
        stop_id=payload.stop_id,
    )


@router.post("/{route_id}/drop-completed", response_model=RouteRead)
def mark_drop_completed(
    route_id: int,
    payload: MarkDropCompleted,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """Drop completed at a stop."""
    _authorize_pilot_route(db, school_id, route_id, current_user)
    return repo.mark_drop_completed(
        db,
        school_id=school_id,
        route_id=route_id,
        actor=current_user.user_id,
        staff_id=current_user.linked_person_id,
        stop_id=payload.stop_id,
    )


@router.post("/{route_id}/next-stop", response_model=RouteRead)
def move_to_next_stop(
    route_id: int,
    payload: JourneyAction | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """Move to the next stop (status -> Running)."""
    _authorize_pilot_route(db, school_id, route_id, current_user)
    return repo.move_to_next_stop(
        db,
        school_id=school_id,
        route_id=route_id,
        actor=current_user.user_id,
        staff_id=current_user.linked_person_id,
        stop_id=payload.stop_id if payload else None,
    )


@router.post("/{route_id}/delayed", response_model=RouteRead)
def mark_delayed(
    route_id: int,
    payload: MarkDelayed,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """Mark the journey delayed with an optional reason."""
    _authorize_pilot_route(db, school_id, route_id, current_user)
    return repo.mark_delayed(
        db,
        school_id=school_id,
        route_id=route_id,
        actor=current_user.user_id,
        staff_id=current_user.linked_person_id,
        reason=payload.reason,
    )


@router.post("/{route_id}/complete", response_model=RouteRead)
def complete_route(
    route_id: int,
    payload: CompleteRoute,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """Complete the route (confirmation required; all stops must be done)."""
    _authorize_pilot_route(db, school_id, route_id, current_user)
    return repo.complete_route(
        db,
        school_id=school_id,
        route_id=route_id,
        actor=current_user.user_id,
        staff_id=current_user.linked_person_id,
        confirm=payload.confirm,
    )


@router.post("/{route_id}/cancel", response_model=RouteRead)
def cancel_route(
    route_id: int,
    payload: CancelRoute,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """Cancel the journey (confirmation + reason required)."""
    _authorize_pilot_route(db, school_id, route_id, current_user)
    return repo.cancel_route(
        db,
        school_id=school_id,
        route_id=route_id,
        actor=current_user.user_id,
        staff_id=current_user.linked_person_id,
        confirm=payload.confirm,
        reason=payload.reason,
    )


@router.post("/{route_id}/restart", response_model=RouteRead)
def restart_route(
    route_id: int,
    payload: JourneyAction | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Administrative restart of a completed or cancelled route."""
    return repo.restart_route(
        db,
        school_id=school_id,
        route_id=route_id,
        actor=current_user.user_id,
        reason=payload.reason if payload else None,
    )


@router.get("/{route_id}/journey", response_model=RouteJourneyRead)
def get_route_journey(
    route_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """Full journey detail for the route details screen (vertical timeline)."""
    _authorize_pilot_route(db, school_id, route_id, current_user)
    detail = repo.get_route_journey_detail(db, school_id, route_id)
    if detail is None:
        raise NotFoundError("Route not found")
    return detail


@router.post("/{route_id}/stops", response_model=StopRead, status_code=201)
def add_stop(
    route_id: int,
    payload: StopCreate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.add_stop(db, route_id, payload.model_dump())


@router.get("/{route_id}/stops", response_model=list[StopRead])
def list_stops(
    route_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    _authorize_pilot_route(db, school_id, route_id, current_user)
    return repo.list_stops(db, route_id)


@router.patch("/stops/{stop_id}", response_model=StopRead)
def update_stop(
    stop_id: int,
    payload: StopUpdate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    stop = repo.get_stop(db, stop_id)
    if not stop:
        raise NotFoundError("Stop not found")
    return repo.update_stop(db, stop, payload.model_dump(exclude_unset=True))


@router.delete("/stops/{stop_id}", status_code=204)
def remove_stop(
    stop_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    repo.remove_stop(db, stop_id)


@router.post("/{route_id}/students/{student_id}", response_model=RouteStudentRead, status_code=201)
def add_student_to_route(
    route_id: int,
    student_id: int,
    payload: RouteStudentAssign | None = None,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    data = payload.model_dump(exclude_unset=True) if payload else {}
    return repo.add_student(db, route_id, student_id, **data)


@router.delete("/{route_id}/students/{student_id}", status_code=204)
def remove_student_from_route(
    route_id: int,
    student_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    repo.remove_student(db, route_id, student_id)


@router.get("/{route_id}/students", response_model=list[RouteStudentRead])
def list_route_students(
    route_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    _authorize_pilot_route(db, school_id, route_id, current_user)
    return repo.list_route_students(db, route_id)


@router.patch("/{route_id}/students/{student_id}/status", response_model=RouteStudentRead)
def update_pickup_drop_status(
    route_id: int,
    student_id: int,
    payload: RouteStudentStatusUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("pilot")),
    background_tasks: BackgroundTasks = None,
):
    if current_user.role != "pilot":
        raise ForbiddenError("Only the assigned Pilot may record student activities")
    _authorize_pilot_route(db, school_id, route_id, current_user)
    route = repo.get_route(db, school_id, route_id)
    if route is None:
        raise NotFoundError("Route not found")
    if route.status in ("Completed", "Cancelled"):
        raise AppError(f"Cannot update students on a {route.status.lower()} route")
    student = repo.get_route_student(db, route_id, student_id)
    if student is None:
        raise NotFoundError("Student is not on this route")
    if current_user.role == "pilot" and payload.status in ("picked", "dropped"):
        expected_stop = (
            student.pickup_stop_id if payload.status == "picked"
            else student.drop_stop_id
        )
        at_current_stop = payload.stop_id == route.current_stop_id
        if (
            not at_current_stop
            and payload.stop_id is not None
            and route.current_stop_id is not None
        ):
            stop_rows = db.query(RouteStop).filter(
                RouteStop.route_id == route_id,
                RouteStop.stop_id.in_((route.current_stop_id, payload.stop_id)),
            ).all()
            stops_by_id = {stop.stop_id: stop for stop in stop_rows}
            current_stop = stops_by_id.get(route.current_stop_id)
            activity_stop = stops_by_id.get(payload.stop_id)
            at_current_stop = bool(
                current_stop
                and activity_stop
                and current_stop.name == activity_stop.name
                and current_stop.stop_order == activity_stop.stop_order
            )
        if route.status != "At Stop" or not at_current_stop:
            raise AppError("Student pickup or drop can only be recorded at the current stop")
        if expected_stop is None or payload.stop_id != expected_stop:
            raise AppError("Student is not scheduled for this activity at the current stop")
        if payload.status == "picked" and student.status != "pending":
            raise AppError("This student's pickup has already been recorded")
        if payload.status == "dropped" and (
            student.status == "dropped"
            or (student.pickup_stop_id is not None and student.status != "picked")
        ):
            raise AppError("This student's drop cannot be recorded before pickup or more than once")
    rs = repo.update_student_status(
        db, route_id, student_id, payload.status, actor=current_user.user_id,
    )
    if not rs:
        raise NotFoundError("Student is not on this route")

    labels = {
        "picked": "Student boarded successfully",
        "dropped": "Student dropped successfully",
        "pending": "Transport status reset",
    }
    created = notify_parents_for_student(
        db,
        student_id,
        category="transport",
        title=labels.get(payload.status, "Transport update"),
        message=(
            f"{route.name}: {labels.get(payload.status, payload.status).lower()} "
            f"on {date.today().isoformat()}."
        ),
        source_module="transport",
        source_type="transport_pickdrop",
        source_event_key=(
            f"transport:{route_id}:{student_id}:{payload.status}:{date.today().isoformat()}"
        ),
        deep_link="/parent/vehicle-status",
    )
    if created:
        db.commit()
        schedule_deliveries(background_tasks, created)
    return rs


@router.get("/mine", response_model=list[ParentPickDropRead])
def my_pickdrop_status(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    """Pick/drop status for the logged-in parent's children."""
    parent_id = current_user.linked_person_id
    if parent_id is None:
        return []
    return repo.list_children_pickdrop(db, school_id, parent_id)


@router.get("/mine/{student_id}/vehicle-status", response_model=ParentVehicleStatusRead)
def my_child_vehicle_status(
    student_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    """Current journey and activity for exactly one child linked to this parent."""
    _require_own_school(school_id, current_user)
    return repo.get_parent_vehicle_status(
        db, school_id, current_user.linked_person_id, student_id
    )


trips_router = APIRouter(prefix="/trips", tags=["transport"])

_DIRECTIONS = {member.value for member in TripDirection}
_STATUSES = {member.value for member in TripStatus}


def _require_own_school(school_id: int, current_user: CurrentUser) -> None:
    if current_user.school_id != school_id:
        raise ForbiddenError("You can only access journeys belonging to your school")


def _validate_optional_filter(value, allowed, label):
    if value is not None and value not in allowed:
        raise AppError(f"Invalid {label}: '{value}'")


def _validate_date_range(from_date, to_date):
    if from_date is not None and to_date is not None and from_date > to_date:
        raise AppError("from_date must not be later than to_date")


@trips_router.get("", response_model=list[AdminTripRead] | AdminTripHistoryPageRead)
def list_trips(
    from_date: date | None = None,
    to_date: date | None = None,
    route_id: int | None = None,
    pilot_id: int | None = None,
    direction: str | None = None,
    status: str | None = None,
    vehicle: str | None = None,
    search: str | None = None,
    page: int | None = None,
    page_size: int = 20,
    sort_by: str = "date",
    sort_order: str = "desc",
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Admin trip history. School scope comes from the token, never the client."""
    _require_own_school(school_id, current_user)
    _validate_optional_filter(direction, _DIRECTIONS, "direction")
    _validate_optional_filter(
        status, _STATUSES | ({"incomplete"} if page is not None else set()), "status"
    )
    _validate_optional_filter(sort_by, {"date", "route", "pilot", "status"}, "sort_by")
    _validate_optional_filter(sort_order, {"asc", "desc"}, "sort_order")
    _validate_date_range(from_date, to_date)
    if page is not None and page < 1:
        raise AppError("page must be at least 1")
    if not 1 <= page_size <= 100:
        raise AppError("page_size must be between 1 and 100")
    if page is not None:
        return repo.list_admin_trip_history_page(
            db, school_id, route_id, pilot_id, direction, status, from_date, to_date,
            vehicle, search, page, page_size, sort_by, sort_order,
        )
    return repo.list_trips(
        db, school_id, route_id, pilot_id, direction, status, from_date, to_date
    )


@trips_router.get("/monitoring", response_model=list[VehicleMonitorTripRead])
def vehicle_monitoring(
    trip_date: date,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Current-date (or selected-date) vehicle monitoring, strictly school scoped."""
    _require_own_school(school_id, current_user)
    return repo.list_vehicle_monitoring(db, school_id, trip_date)


@trips_router.get("/mine", response_model=list[TripSummaryRead])
def my_trips(
    from_date: date | None = None,
    to_date: date | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("pilot")),
):
    """Pilot history. The pilot identity is derived from the token's linked
    staff record only; the endpoint accepts no pilot_id that could spoof
    another pilot's trips."""
    _require_own_school(school_id, current_user)
    _validate_date_range(from_date, to_date)
    staff_id = current_user.linked_person_id
    if staff_id is None:
        return []
    return repo.list_pilot_trips(db, school_id, staff_id, from_date, to_date)


@trips_router.get("/mine/{trip_id}", response_model=PilotTripDetailRead)
def my_trip_detail(
    trip_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("pilot")),
):
    """Detail of ONE of the pilot's own trips, including the historical
    TripStudent roster/outcomes. Identity comes only from the JWT (linked staff
    row -> pilot); no pilot_id/route_id/school_id is accepted from the client.
    Another pilot's same-school trip is 403; a cross-school trip is 404, the
    same isolation used by every other transport read."""
    _require_own_school(school_id, current_user)
    detail = repo.get_pilot_trip_detail(db, school_id, trip_id, current_user)
    if detail is None:
        raise NotFoundError("Trip not found")
    return detail


@trips_router.get("/children/{student_id}", response_model=list[ParentTripRead])
def parent_child_trips(
    student_id: int,
    from_date: date | None = None,
    to_date: date | None = None,
    include_active: bool = False,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    """Parent view of one of their own children's trips. Only the requested
    child's rows are returned; siblings are filtered in SQL, and a student the
    parent does not own is refused.

    Completed-only is the default (existing clients depend on it). The
    Transport History screen passes `include_active=true` to also see In
    Progress and Cancelled journeys that the school has genuinely recorded.
    """
    _require_own_school(school_id, current_user)
    _validate_date_range(from_date, to_date)
    return repo.list_child_completed_trips(
        db,
        school_id,
        current_user.linked_person_id,
        student_id,
        from_date,
        to_date,
        include_active=include_active,
    )


@trips_router.get("/children/{student_id}/{trip_id}", response_model=ParentTripDetailRead)
def parent_child_trip_detail(
    student_id: int,
    trip_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    """One trip's detail for exactly one of the caller's own children. The
    child relationship and school are re-validated server-side; a trip outside
    that relationship is a 404."""
    _require_own_school(school_id, current_user)
    detail = repo.get_parent_trip_detail(
        db,
        school_id,
        current_user.linked_person_id,
        student_id,
        trip_id,
    )
    if detail is None:
        raise NotFoundError("Trip not found")
    return detail


@trips_router.get("/{trip_id}", response_model=AdminTripDetailRead)
def get_trip_detail(
    trip_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Admin detail for one in-school trip; any other school's trip is 404."""
    _require_own_school(school_id, current_user)
    trip = repo.get_trip_detail(db, school_id, trip_id)
    if trip is None:
        raise NotFoundError("Trip not found")
    return trip


# --- Trip lifecycle (write) ---------------------------------------------
# All transitions run through the single central matrix in the repository;
# these handlers only resolve identity and pass the payload through.

@trips_router.post("", response_model=AdminTripDetailRead, status_code=201)
def create_trip(
    payload: TripCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """Create the day's trip for a route. Snapshots (pilot, driver_name,
    vehicle) are taken from the route's own records; route students become the
    historical trip roster. A duplicate route/day/direction is a 409."""
    _require_own_school(school_id, current_user)
    return repo.create_trip(db, school_id, current_user, payload.model_dump())


@trips_router.post("/{trip_id}/start", response_model=AdminTripDetailRead)
def start_trip(
    trip_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
):
    """scheduled -> in_progress; records started_at (server time)."""
    _require_own_school(school_id, current_user)
    trip = repo.transition_trip(db, school_id, trip_id, current_user, "in_progress")
    return repo.get_trip_detail(db, school_id, trip.trip_id)


def _notify_trip_lifecycle(
    db: Session,
    trip: Trip,
    *,
    title: str,
    event_label: str,
    source_type: str,
    background_tasks: BackgroundTasks | None = None,
    reason: str | None = None,
) -> list:
    """Tell every affected family about a whole-journey event through the
    existing parent-notification infrastructure. One notification per student,
    deduplicated by the trip/student/event key on the notification row.

    Rows are created but not committed: the caller commits them together with
    the trip status change so a notification failure cannot leave an alert-less
    completed or cancelled trip behind.

    Only children snapshotted as riders of this trip's own leg are notified.
    The school check is a second boundary for legacy rows created before that
    snapshot existed: a school admin's trip never writes into another school's
    parent inbox.
    """
    student_ids = [
        row[0]
        for row in (
            db.query(TripStudent.student_id)
            .join(Student, Student.student_id == TripStudent.student_id)
            .filter(
                TripStudent.trip_id == trip.trip_id,
                TripStudent.is_rider.is_(True),
                Student.school_id == trip.school_id,
            )
            .all()
        )
    ]
    message = f"{trip.direction.capitalize()} trip on {trip.trip_date.isoformat()}: {event_label}."
    if reason:
        message = f"{message} Reason: {reason}."
    created = []
    for student_id in student_ids:
        created.extend(
            notify_parents_for_student(
                db,
                student_id,
                category="transport",
                title=title,
                message=message,
                source_module="transport",
                source_type=source_type,
                source_event_key=f"trip:{trip.trip_id}:{student_id}:{source_type}",
                deep_link="/parent/trips",
            )
        )
    return created


@trips_router.post("/{trip_id}/complete", response_model=AdminTripDetailRead)
def complete_trip(
    trip_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
    background_tasks: BackgroundTasks = None,
):
    """in_progress -> completed; records ended_at (server time). Pending
    TripStudent outcomes are left pending - finalization stays explicit."""
    _require_own_school(school_id, current_user)
    trip = repo.transition_trip(
        db, school_id, trip_id, current_user, "completed", commit=False
    )
    created = _notify_trip_lifecycle(
        db,
        trip,
        title="Journey completed",
        event_label="journey completed",
        source_type="trip_completed",
    )
    db.commit()
    db.refresh(trip)
    if created:
        schedule_deliveries(background_tasks, created)
    return repo.get_trip_detail(db, school_id, trip.trip_id)


@trips_router.post("/{trip_id}/cancel", response_model=AdminTripDetailRead)
def cancel_trip(
    trip_id: int,
    payload: TripCancel,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "pilot")),
    background_tasks: BackgroundTasks = None,
):
    """Cancel a scheduled or in-progress trip; records cancelled_at/by/reason.
    The actor is the authenticated user, never client-supplied."""
    _require_own_school(school_id, current_user)
    trip = repo.transition_trip(
        db, school_id, trip_id, current_user, "cancelled",
        reason=payload.cancellation_reason, commit=False,
    )
    created = _notify_trip_lifecycle(
        db,
        trip,
        title="Journey cancelled",
        event_label="journey cancelled",
        source_type="trip_cancelled",
        reason=payload.cancellation_reason,
    )
    db.commit()
    db.refresh(trip)
    if created:
        schedule_deliveries(background_tasks, created)
    return repo.get_trip_detail(db, school_id, trip.trip_id)


@trips_router.post("/{trip_id}/reopen", response_model=AdminTripDetailRead)
def reopen_trip(
    trip_id: int,
    payload: TripReopen,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """cancelled -> in_progress on the SAME row (the uniqueness constraint on
    route/date/direction survives). Admin-only: reopening a cancelled trip is
    a correction of an administrative decision."""
    _require_own_school(school_id, current_user)
    trip = repo.transition_trip(
        db, school_id, trip_id, current_user, "in_progress",
        reason=payload.reopen_reason, allow_pilot=False,
    )
    return repo.get_trip_detail(db, school_id, trip.trip_id)


@trips_router.patch("/{trip_id}/students/{student_id}", response_model=TripStudentRead)
def update_trip_student(
    trip_id: int,
    student_id: int,
    payload: TripStudentUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("pilot")),
    background_tasks: BackgroundTasks = None,
):
    """Record one student's boarding/drop outcome on an in-progress trip.
    Stops are validated against the trip's route; timestamps are server time."""
    _require_own_school(school_id, current_user)
    result = repo.update_trip_student(
        db, school_id, trip_id, student_id, current_user, payload.model_dump()
    )

    trip = db.query(Trip).filter(Trip.trip_id == trip_id, Trip.school_id == school_id).first()
    created = []
    boarding_labels = {
        "picked": "Student boarded successfully",
        "did_not_board": "Student did not board",
    }
    drop_labels = {
        "dropped": "Student dropped successfully",
        "drop_not_recorded": "Drop was not recorded",
    }
    if payload.boarding_status in boarding_labels:
        created.extend(
            notify_parents_for_student(
                db,
                student_id,
                category="transport",
                title=boarding_labels[payload.boarding_status],
                message=(
                    f"{trip.direction.capitalize()} trip on {trip.trip_date.isoformat()}: "
                    f"{boarding_labels[payload.boarding_status].lower()}."
                    if trip else boarding_labels[payload.boarding_status]
                ),
                source_module="transport",
                source_type="trip_boarding",
                source_event_key=(
                    f"trip:{trip_id}:{student_id}:boarding:{payload.boarding_status}"
                ),
                deep_link="/parent/trips",
            )
        )
    if payload.drop_status in drop_labels:
        created.extend(
            notify_parents_for_student(
                db,
                student_id,
                category="transport",
                title=drop_labels[payload.drop_status],
                message=(
                    f"{trip.direction.capitalize()} trip on {trip.trip_date.isoformat()}: "
                    f"{drop_labels[payload.drop_status].lower()}."
                    if trip else drop_labels[payload.drop_status]
                ),
                source_module="transport",
                source_type="trip_drop",
                source_event_key=(
                    f"trip:{trip_id}:{student_id}:drop:{payload.drop_status}"
                ),
                deep_link="/parent/trips",
            )
        )
    if created:
        db.commit()
        schedule_deliveries(background_tasks, created)
    return result
