from datetime import date, datetime, timezone

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from common.dependencies import CurrentUser
from common.authz import is_school_admin
from common.models import (
    Parent, ParentStudent, Pilot, Route, RouteStop, RouteStudent, School,
    RouteStatusHistory, RouteStopProgress, SchoolClass, Staff, Student,
    Trip, TripStopProgress, TripStudent, User, Vehicle,
)
from common.security import hash_password
from common.exceptions import (
    AppError, ConflictError, ForbiddenError, NotFoundError,
)


def list_vehicles(db: Session, school_id: int) -> list[Vehicle]:
    return (
        db.query(Vehicle)
        .filter(Vehicle.school_id == school_id, Vehicle.is_active.is_(True))
        .order_by(Vehicle.vehicle_number)
        .all()
    )


def get_vehicle(db: Session, school_id: int, vehicle_id: int) -> Vehicle | None:
    """Get an active vehicle for read operations."""
    return (
        db.query(Vehicle)
        .filter(
            Vehicle.school_id == school_id,
            Vehicle.vehicle_id == vehicle_id,
            Vehicle.is_active.is_(True),
        )
        .first()
    )


def get_vehicle_for_update(db: Session, school_id: int, vehicle_id: int) -> Vehicle | None:
    """Get a vehicle (including inactive) for update operations.
    
    This allows reactivating a previously deactivated vehicle.
    """
    return (
        db.query(Vehicle)
        .filter(
            Vehicle.school_id == school_id,
            Vehicle.vehicle_id == vehicle_id,
        )
        .first()
    )


def _vehicle_assigned_to_active_route(db: Session, school_id: int, vehicle_number: str) -> bool:
    """Check if a vehicle is currently assigned to any active route."""
    return (
        db.query(Route)
        .filter(
            Route.school_id == school_id,
            Route.vehicle == vehicle_number,
            Route.is_active.is_(True),
        )
        .first()
    ) is not None


def create_vehicle(db: Session, school_id: int, data: dict) -> Vehicle:
    # Check if an inactive vehicle with the same number exists
    existing_inactive = (
        db.query(Vehicle)
        .filter(
            Vehicle.school_id == school_id,
            Vehicle.vehicle_number == data["vehicle_number"],
            Vehicle.is_active.is_(False),
        )
        .first()
    )
    if existing_inactive:
        # Reactivate the existing vehicle instead of creating a duplicate
        for key, value in data.items():
            if value is not None:
                setattr(existing_inactive, key, value)
        existing_inactive.is_active = True
        db.commit()
        db.refresh(existing_inactive)
        return existing_inactive

    vehicle = Vehicle(school_id=school_id, **data)
    db.add(vehicle)
    db.commit()
    db.refresh(vehicle)
    return vehicle


def update_vehicle(db: Session, vehicle: Vehicle, data: dict) -> Vehicle:
    # Handle is_active change with validation
    if "is_active" in data and data["is_active"] is not None:
        new_active = data["is_active"]
        if not new_active and vehicle.is_active:
            # Deactivating: check if vehicle is assigned to an active route
            if _vehicle_assigned_to_active_route(db, vehicle.school_id, vehicle.vehicle_number):
                raise ConflictError(
                    f"Vehicle '{vehicle.vehicle_number}' is assigned to an active route. "
                    "Reassign the route to another vehicle before deactivating."
                )
    for key, value in data.items():
        if value is not None:
            setattr(vehicle, key, value)
    db.commit()
    db.refresh(vehicle)
    return vehicle


# The driver API still speaks the old pilot vocabulary; map it onto the
# unified staff columns in one place.
PILOT_TO_STAFF_FIELDS = {
    "full_name": "name",
    "email": "email",
    "phone": "phone",
    "present_address": "present_address",
    "permanent_address": "permanent_address",
    "aadhaar_number": "aadhaar_card",
    "dl_number": "driving_license",
}


def _pilot_response(pilot: Pilot, staff: Staff, user: User | None) -> dict:
    """A pilot row joined to its staff record (personal details) and login.

    The login is optional: a driver does not need an account to be listed.
    """
    return {
        "pilot_id": pilot.pilot_id,
        "staff_id": pilot.staff_id,
        "school_id": staff.school_id,
        "user_id": user.user_id if user else None,
        "role": user.role if user else "pilot",
        "username": user.username if user else None,
        "full_name": staff.name,
        "email": staff.email,
        "phone": staff.phone or "",
        "present_address": staff.present_address,
        "permanent_address": staff.permanent_address,
        "aadhaar_number": staff.aadhaar_card,
        "dl_number": staff.driving_license,
        "license_expiry": pilot.license_expiry,
        "route_id": pilot.route_id,
        "is_active": bool(pilot.is_active and staff.is_active),
    }


def _pilot_query(db: Session, school_id: int):
    return (
        db.query(Pilot, Staff, User)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .outerjoin(User, (User.role == "pilot") & (User.linked_person_id == Pilot.staff_id))
        .filter(Staff.school_id == school_id)
    )


def list_pilots(db: Session, school_id: int) -> list[dict]:
    return [
        _pilot_response(pilot, staff, user)
        for pilot, staff, user in _pilot_query(db, school_id)
        .order_by(Staff.name)
        .all()
    ]


def get_pilot(db: Session, school_id: int, pilot_id: int) -> tuple[Pilot, Staff, User | None] | None:
    return (
        _pilot_query(db, school_id)
        .filter(Pilot.pilot_id == pilot_id)
        .first()
    )


def pilot_for_route(db: Session, route_id: int) -> tuple[Pilot, Staff] | None:
    return (
        db.query(Pilot, Staff)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(Pilot.route_id == route_id)
        .first()
    )


def create_pilot(db: Session, school_id: int, data: dict) -> dict:
    """Create the driver login + staff record + thin pilots row."""
    username = data.pop("username", None)
    password = data.pop("password", None)
    license_expiry = data.pop("license_expiry", None)
    route_id = data.pop("route_id", None)

    if route_id is not None:
        _assert_route_assignable(db, school_id, route_id, None)

    # Personal details belong on the unified staff row, not the driver row.
    personal = {k: data.pop(k) for k in list(data) if k in PILOT_TO_STAFF_FIELDS}
    if not personal.get("full_name"):
        raise AppError("full_name is required to create a pilot")
    personal.setdefault("phone", "")

    staff = Staff(
        school_id=school_id,
        role="Pilot",
        role_title="Pilot",
        person_type="pilot",
        **{attr: value for key, attr in PILOT_TO_STAFF_FIELDS.items()
           if (value := personal.get(key)) is not None},
    )
    db.add(staff)
    db.flush()

    user = None
    if username and password:
        user = User(
            school_id=school_id,
            role="pilot",
            username=username,
            password_hash=hash_password(password),
        )
        db.add(user)
        db.flush()
        user.linked_person_id = staff.staff_id

    pilot = Pilot(
        staff_id=staff.staff_id,
        license_expiry=license_expiry,
        route_id=route_id,
        is_active=True,
    )
    db.add(pilot)
    db.commit()
    db.refresh(pilot)
    db.refresh(staff)
    if user is not None:
        db.refresh(user)
    return _pilot_response(pilot, staff, user)


def _assert_route_assignable(
    db: Session, school_id: int, route_id: int, exclude_pilot_id: int | None
) -> None:
    """A route has exactly one driver, so refuse to steal an assigned route."""
    taken = (
        db.query(Pilot)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(Pilot.route_id == route_id, Staff.school_id == school_id)
        .first()
    )
    if taken and taken.pilot_id != exclude_pilot_id:
        raise ConflictError("That route already has a driver")


def update_pilot(db: Session, pilot: Pilot, staff: Staff, user: User | None, data: dict) -> dict:
    password = data.pop("password", None)
    if user is not None:
        if password is not None:
            user.password_hash = hash_password(password)
        if "username" in data and data["username"]:
            user.username = data.pop("username")
    else:
        data.pop("username", None)
        password = None

    if "route_id" in data:
        route_id = data["route_id"]
        if route_id is not None:
            _assert_route_assignable(db, staff.school_id, route_id, pilot.pilot_id)
        pilot.route_id = route_id

    if "license_expiry" in data:
        pilot.license_expiry = data["license_expiry"]
    if "is_active" in data and data["is_active"] is not None:
        pilot.is_active = data["is_active"]
        staff.is_active = data["is_active"]
        if user is not None:
            user.is_active = data["is_active"]

    # Personal details live on the staff row.
    for key, attr in PILOT_TO_STAFF_FIELDS.items():
        if data.get(key) is not None:
            setattr(staff, attr, data[key])
    db.commit()
    db.refresh(pilot)
    db.refresh(staff)
    if user is not None:
        db.refresh(user)
    return _pilot_response(pilot, staff, user)


def list_routes(db: Session, school_id: int) -> list[Route]:
    return db.query(Route).filter(Route.school_id == school_id, Route.is_active.is_(True)).all()


def get_route(db: Session, school_id: int, route_id: int) -> Route | None:
    return db.query(Route).filter(Route.school_id == school_id, Route.route_id == route_id, Route.is_active.is_(True)).first()


def _set_route_driver(db: Session, school_id: int, route: Route, pilot_id: int) -> None:
    """Point a route at a driver, clearing any previous assignment."""
    pilot = (
        db.query(Pilot)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(
            Pilot.pilot_id == pilot_id,
            Staff.school_id == school_id,
            Staff.is_active.is_(True),
        )
        .first()
    )
    if not pilot:
        raise NotFoundError("Driver not found for this school")
    # A route has exactly one driver, so release the previous holder first.
    db.query(Pilot).filter(
        Pilot.route_id == route.route_id, Pilot.pilot_id != pilot.pilot_id
    ).update({Pilot.route_id: None}, synchronize_session=False)
    pilot.route_id = route.route_id


def create_route(db: Session, school_id: int, data: dict) -> Route:
    driver_pilot_id = data.pop("driver_pilot_id", None)
    route = Route(school_id=school_id, **data)
    db.add(route)
    db.flush()
    if driver_pilot_id is not None:
        _set_route_driver(db, school_id, route, driver_pilot_id)
    db.commit()
    db.refresh(route)
    return route


def update_route(db: Session, route: Route, data: dict) -> Route:
    if "driver_pilot_id" in data:
        driver_pilot_id = data.pop("driver_pilot_id")
        if driver_pilot_id is None:
            db.query(Pilot).filter(Pilot.route_id == route.route_id).update(
                {Pilot.route_id: None}, synchronize_session=False
            )
        else:
            _set_route_driver(db, route.school_id, route, driver_pilot_id)
    for k, v in data.items():
        if v is not None:
            setattr(route, k, v)
    db.commit()
    db.refresh(route)
    return route


def delete_route(db: Session, route: Route) -> None:
    route.is_active = False
    db.commit()


# ============================================================================
# JOURNEY / RUNNING STATUS MANAGEMENT (no GPS)
# ============================================================================
# All journey actions live here, in one place, so the router and the driver
# UI share one authoritative transition matrix. Timestamps are server time;
# the client never supplies them. School scope and driver authorization are
# enforced by the router; these helpers assume authorization has already
# happened and focus on the state mutation itself.

_JOURNEY_STATUSES = {
    "Scheduled", "Starting Soon", "Running", "Delayed", "At Stop",
    "Completed", "Cancelled",
}

# One-way, non-reversible terminal transitions for a completed/cancelled
# route: an admin action is required to restart (handled in restart_route).
_TERMINAL_STATUSES = {"Completed", "Cancelled"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _record_history(
    db: Session, route: Route, from_status: str | None, to_status: str,
    reason: str | None, actor: int | None, action: str,
) -> None:
    db.add(RouteStatusHistory(
        route_id=route.route_id,
        from_status=from_status,
        to_status=to_status,
        action=action,
        reason=reason,
        changed_by=actor,
    ))


def _is_driver_assigned(
    db: Session, school_id: int, route_id: int, staff_id: int,
) -> bool:
    """True when the staff member (driver) is the route's assigned pilot."""
    pilot = (
        db.query(Pilot)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(
            Pilot.route_id == route_id,
            Pilot.staff_id == staff_id,
            Pilot.is_active.is_(True),
            Staff.school_id == school_id,
            Staff.is_active.is_(True),
        )
        .first()
    )
    return pilot is not None


def _get_route_journey(
    db: Session, school_id: int, route_id: int, lock: bool = False,
) -> Route | None:
    query = (
        db.query(Route)
        .filter(
            Route.route_id == route_id,
            Route.school_id == school_id,
            Route.is_active.is_(True),
        )
    )
    if lock:
        query = query.with_for_update()
    return query.first()


def _journey_status_for(target: str) -> str:
    """Normalize an action target into a stored route status value."""
    return target


def _route_response(route: Route, db: Session) -> dict:
    """Shape a Route row as a journey-read dict (matches RouteRead)."""
    driver = (
        db.query(Pilot, Staff)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(Pilot.route_id == route.route_id)
        .first()
    )
    current_stop_name = None
    if route.current_stop_id:
        current_stop_name = (
            db.query(RouteStop.name)
            .filter(RouteStop.stop_id == route.current_stop_id)
            .scalar()
        )
    stops = (
        db.query(RouteStop)
        .filter(RouteStop.route_id == route.route_id, RouteStop.is_active.is_(True))
        .all()
    )
    progress_rows = {
        p.stop_id: p for p in db.query(RouteStopProgress).filter(
            RouteStopProgress.route_id == route.route_id,
        ).all()
    }
    # Retired stops keep their historical progress rows, but they are no longer
    # part of the route's live stop set and must not inflate completion counts.
    active_stop_ids = {stop.stop_id for stop in stops}
    stops_completed = sum(
        1 for stop_id, p in progress_rows.items()
        if stop_id in active_stop_ids and p.is_completed
    )
    return {
        "route_id": route.route_id,
        "school_id": route.school_id,
        "name": route.name,
        "vehicle": route.vehicle,
        "driver_name": driver[1].name if driver else None,
        "status": route.status,
        "current_stop_id": route.current_stop_id,
        "current_stop": current_stop_name,
        "stops_completed": stops_completed,
        "total_stops": len(stops),
        "delay_reason": route.delay_reason,
        "last_status_update": route.last_status_update,
    }


def _active_trip_for_stop(db: Session, route: Route, stop: RouteStop) -> Trip | None:
    """The day's live trip run this stop event belongs to, if one was created.

    Live route progress exists independently of Trip History, so the writer
    stays silent when no trip was scheduled. When a trip does exist, the event
    is recorded against that run rather than only the route/stop pair: the
    unique (route_id, stop_id) live row cannot survive a second run.
    """
    return (
        db.query(Trip)
        .filter(
            Trip.school_id == route.school_id,
            Trip.route_id == route.route_id,
            Trip.trip_date == date.today(),
            Trip.direction == stop.stop_type,
            Trip.status.in_(("scheduled", "in_progress")),
        )
        .order_by(Trip.trip_id.desc())
        .first()
    )


def _mark_stop_progress(
    db: Session, route: Route, stop: RouteStop,
    arrived: bool = False, pickup: bool = False, drop: bool = False,
) -> None:
    """Upsert live and trip-scoped progress; never fabricate an unacted stop."""
    now = _now()
    trip = _active_trip_for_stop(db, route, stop)

    progress = (
        db.query(RouteStopProgress)
        .filter(RouteStopProgress.route_id == route.route_id, RouteStopProgress.stop_id == stop.stop_id)
        .first()
    )
    if progress is None:
        progress = RouteStopProgress(
            route_id=route.route_id, stop_id=stop.stop_id,
            arrived_at=now if arrived else None,
            pickup_completed_at=now if pickup else None,
            drop_completed_at=now if drop else None,
        )
        db.add(progress)
    else:
        if arrived and progress.arrived_at is None:
            progress.arrived_at = now
        if pickup and progress.pickup_completed_at is None:
            progress.pickup_completed_at = now
        if drop and progress.drop_completed_at is None:
            progress.drop_completed_at = now
    # A stop is complete once its relevant leg (pickup or drop) has been
    # recorded; stops carry a single stop_type, so one action completes it.
    progress.is_completed = bool(
        progress.pickup_completed_at is not None
        or progress.drop_completed_at is not None
    )

    if trip is None:
        return
    trip_progress = (
        db.query(TripStopProgress)
        .filter(TripStopProgress.trip_id == trip.trip_id, TripStopProgress.stop_id == stop.stop_id)
        .first()
    )
    if trip_progress is None:
        trip_progress = TripStopProgress(
            trip_id=trip.trip_id,
            stop_id=stop.stop_id,
            stop_name=stop.name,
            stop_order=stop.stop_order,
            scheduled_time=stop.stop_time,
            arrived_at=now if arrived else None,
            pickup_completed_at=now if pickup else None,
            drop_completed_at=now if drop else None,
        )
        db.add(trip_progress)
    else:
        if trip_progress.stop_name is None:
            trip_progress.stop_name = stop.name
        if trip_progress.stop_order is None:
            trip_progress.stop_order = stop.stop_order
        if trip_progress.scheduled_time is None:
            trip_progress.scheduled_time = stop.stop_time
        if arrived and trip_progress.arrived_at is None:
            trip_progress.arrived_at = now
        if pickup and trip_progress.pickup_completed_at is None:
            trip_progress.pickup_completed_at = now
        if drop and trip_progress.drop_completed_at is None:
            trip_progress.drop_completed_at = now
    trip_progress.is_completed = bool(
        trip_progress.pickup_completed_at is not None
        or trip_progress.drop_completed_at is not None
    )


def _start_journey(
    db: Session, route: Route, actor: int | None, mode: str = "running",
) -> Route:
    """Scheduled -> starting_soon | running. Records actual start time."""
    if route.status in _TERMINAL_STATUSES:
        raise AppError(f"Cannot start a route that is {route.status}")
    previous = route.status
    if previous == "Scheduled":
        pass
    elif previous in {"Starting Soon", "Delayed"} and mode == "running":
        pass
    else:
        raise AppError(f"Cannot start a route that is already {route.status}")
    target = "Running" if mode == "running" else "Starting Soon"
    if previous == "Scheduled":
        db.query(RouteStudent).filter(
            RouteStudent.route_id == route.route_id,
        ).update({RouteStudent.status: "pending"}, synchronize_session=False)
    route.status = target
    action = "Resume journey" if previous == "Delayed" else (
        "Starting soon" if target == "Starting Soon" else "Start journey"
    )
    _record_history(db, route, previous, target, None, actor, action)
    route.last_status_update = _now()
    db.commit()
    db.refresh(route)
    return route


def start_route(
    db: Session, school_id: int, route_id: int, actor: int | None,
    staff_id: int | None = None, mode: str = "running",
) -> dict:
    """Driver (or admin) starts a route's journey.

    Validates driver assignment when staff_id is supplied. Only the assigned
    driver or an administrator may start a journey.
    """
    route = _get_route_journey(db, school_id, route_id, lock=True)
    if route is None:
        raise NotFoundError("Route not found")
    if staff_id is not None and not _is_driver_assigned(db, school_id, route_id, staff_id):
        raise ForbiddenError("This route is not assigned to you")
    route = _start_journey(db, route, actor, mode=mode)
    return _route_response(route, db)


def mark_arrived_at_stop(
    db: Session, school_id: int, route_id: int, actor: int | None,
    staff_id: int | None = None, stop_id: int | None = None,
) -> dict:
    """Driver arrives at a stop; sets the route's current stop."""
    route = _get_route_journey(db, school_id, route_id)
    if route is None:
        raise NotFoundError("Route not found")
    if staff_id is not None and not _is_driver_assigned(
        db, school_id, route_id, staff_id
    ):
        raise ForbiddenError("This route is not assigned to you")
    if stop_id is None:
        raise AppError("stop_id is required to mark arrival at a stop")
    stop = db.query(RouteStop).filter(
        RouteStop.stop_id == stop_id, RouteStop.route_id == route_id
    ).first()
    if stop is None:
        raise NotFoundError("Stop not found on this route")
    if route.status not in {"Running", "Delayed", "At Stop"}:
        raise AppError(f"Cannot record arrival while the route is {route.status}")
    if route.status == "At Stop" and route.current_stop_id == stop_id:
        return _route_response(route, db)
    previous = route.status
    route.status = "At Stop"
    route.current_stop_id = stop_id
    _record_history(db, route, previous, "At Stop", None, actor, "Arrive at stop")
    route.last_status_update = _now()

    _mark_stop_progress(db, route, stop, arrived=True)
    db.commit()
    db.refresh(route)
    return _route_response(route, db)


def mark_pickup_completed(
    db: Session, school_id: int, route_id: int, actor: int | None,
    staff_id: int | None = None, stop_id: int | None = None,
) -> dict:
    """Pickup completed at a stop."""
    route = _get_route_journey(db, school_id, route_id)
    if route is None:
        raise NotFoundError("Route not found")
    if staff_id is not None and not _is_driver_assigned(
        db, school_id, route_id, staff_id
    ):
        raise ForbiddenError("This route is not assigned to you")
    if stop_id is None:
        raise AppError("stop_id is required to mark pickup completed")
    stop = db.query(RouteStop).filter(
        RouteStop.stop_id == stop_id, RouteStop.route_id == route_id
    ).first()
    if stop is None:
        raise NotFoundError("Stop not found on this route")
    if route.status not in {"Running", "Delayed", "At Stop"}:
        raise AppError(f"Cannot complete pickup while the route is {route.status}")
    previous = route.status
    route.status = "Running"
    _record_history(db, route, previous, "Running", None, actor, "Complete pickup")
    route.last_status_update = _now()

    _mark_stop_progress(db, route, stop, pickup=True)
    db.commit()
    db.refresh(route)
    return _route_response(route, db)


def mark_drop_completed(
    db: Session, school_id: int, route_id: int, actor: int | None,
    staff_id: int | None = None, stop_id: int | None = None,
) -> dict:
    """Drop completed at a stop."""
    route = _get_route_journey(db, school_id, route_id)
    if route is None:
        raise NotFoundError("Route not found")
    if staff_id is not None and not _is_driver_assigned(
        db, school_id, route_id, staff_id
    ):
        raise ForbiddenError("This route is not assigned to you")
    if stop_id is None:
        raise AppError("stop_id is required to mark drop completed")
    stop = db.query(RouteStop).filter(
        RouteStop.stop_id == stop_id, RouteStop.route_id == route_id
    ).first()
    if stop is None:
        raise NotFoundError("Stop not found on this route")
    if route.status not in {"Running", "Delayed", "At Stop"}:
        raise AppError(f"Cannot complete drop while the route is {route.status}")
    previous = route.status
    route.status = "Running"
    _record_history(db, route, previous, "Running", None, actor, "Complete drop")
    route.last_status_update = _now()

    _mark_stop_progress(db, route, stop, drop=True)
    db.commit()
    db.refresh(route)
    return _route_response(route, db)


def move_to_next_stop(
    db: Session, school_id: int, route_id: int, actor: int | None,
    staff_id: int | None = None, stop_id: int | None = None,
) -> dict:
    """Driver moves to the next stop (status -> Running)."""
    route = _get_route_journey(db, school_id, route_id)
    if route is None:
        raise NotFoundError("Route not found")
    if staff_id is not None and not _is_driver_assigned(
        db, school_id, route_id, staff_id
    ):
        raise ForbiddenError("This route is not assigned to you")
    if route.status not in {"Running", "Delayed", "At Stop"}:
        raise AppError(f"Cannot move stops while the route is {route.status}")
    if stop_id is not None:
        stop = db.query(RouteStop).filter(
            RouteStop.stop_id == stop_id, RouteStop.route_id == route_id
        ).first()
        if stop is None:
            raise NotFoundError("Stop not found on this route")
        route.current_stop_id = stop_id
    previous = route.status
    route.status = "Running"
    _record_history(db, route, previous, "Running", None, actor, "Move to next stop")
    route.last_status_update = _now()
    db.commit()
    db.refresh(route)
    return _route_response(route, db)


def mark_delayed(
    db: Session, school_id: int, route_id: int, actor: int | None,
    staff_id: int | None = None, reason: str | None = None,
) -> dict:
    """Mark the journey delayed. Reason is optional but recommended."""
    route = _get_route_journey(db, school_id, route_id)
    if route is None:
        raise NotFoundError("Route not found")
    if staff_id is not None and not _is_driver_assigned(
        db, school_id, route_id, staff_id
    ):
        raise ForbiddenError("This route is not assigned to you")
    if route.status not in {"Running", "Delayed", "At Stop"}:
        raise AppError(f"Cannot mark a route delayed while it is {route.status}")
    previous = route.status
    route.status = "Delayed"
    route.delay_reason = reason
    _record_history(db, route, previous, "Delayed", reason, actor, "Mark delayed")
    route.last_status_update = _now()
    db.commit()
    db.refresh(route)
    return _route_response(route, db)


def complete_route(
    db: Session, school_id: int, route_id: int, actor: int | None,
    staff_id: int | None = None, confirm: bool = False,
) -> dict:
    """Complete the route.

    Requires explicit confirmation and that all required stops be completed.
    Terminal — needs admin restart_route to be reusable.
    """
    if not confirm:
        raise AppError("Completing a route requires explicit confirmation")
    route = _get_route_journey(db, school_id, route_id)
    if route is None:
        raise NotFoundError("Route not found")
    if staff_id is not None and not _is_driver_assigned(
        db, school_id, route_id, staff_id
    ):
        raise ForbiddenError("This route is not assigned to you")
    if route.status in _TERMINAL_STATUSES:
        raise AppError(f"Route is already {route.status}")
    if route.status not in {"Running", "Delayed", "At Stop"}:
        raise AppError(f"Cannot complete a route while it is {route.status}")
    # All stops must be completed before completing the route.
    stops = (
        db.query(RouteStop)
        .filter(RouteStop.route_id == route_id, RouteStop.is_active.is_(True))
        .all()
    )
    progress_rows = {
        p.stop_id: p for p in db.query(RouteStopProgress).filter(
            RouteStopProgress.route_id == route_id,
        ).all()
    }
    if stops and any(
        s.stop_id not in progress_rows or not progress_rows[s.stop_id].is_completed
        for s in stops
    ):
        raise AppError("Cannot complete the route: not all stops have been completed")
    # A retired stop must not keep a student's assignment pending forever.
    # remove_stop clears those assignments; also exclude them here so rows
    # retired through any other path cannot block completion.
    active_stop_ids = db.query(RouteStop.stop_id).filter(
        RouteStop.route_id == route_id,
        RouteStop.is_active.is_(True),
    )
    pending_pickups = (
        db.query(RouteStudent)
        .filter(
            RouteStudent.route_id == route_id,
            RouteStudent.pickup_stop_id.in_(active_stop_ids),
            RouteStudent.status == "pending",
        )
        .count()
    )
    pending_drops = (
        db.query(RouteStudent)
        .filter(
            RouteStudent.route_id == route_id,
            RouteStudent.drop_stop_id.in_(active_stop_ids),
            RouteStudent.status != "dropped",
        )
        .count()
    )
    if pending_pickups or pending_drops:
        raise AppError(
            f"Cannot complete the route: {pending_pickups} pickups and "
            f"{pending_drops} drops are still pending"
        )
    previous = route.status
    route.status = "Completed"
    _record_history(db, route, previous, "Completed", None, actor, "End journey")
    route.last_status_update = _now()
    db.commit()
    db.refresh(route)
    return _route_response(route, db)


def cancel_route(
    db: Session, school_id: int, route_id: int, actor: int | None,
    staff_id: int | None = None, confirm: bool = False,
    reason: str | None = None,
) -> dict:
    """Cancel the journey. Requires explicit confirmation and a reason."""
    if not confirm:
        raise AppError("Cancelling a journey requires explicit confirmation")
    if not reason:
        raise AppError("A cancellation reason is required")
    route = _get_route_journey(db, school_id, route_id)
    if route is None:
        raise NotFoundError("Route not found")
    if staff_id is not None and not _is_driver_assigned(
        db, school_id, route_id, staff_id
    ):
        raise ForbiddenError("This route is not assigned to you")
    if route.status in _TERMINAL_STATUSES:
        raise AppError(f"Route is already {route.status}")
    previous = route.status
    route.status = "Cancelled"
    route.delay_reason = reason
    _record_history(db, route, previous, "Cancelled", reason, actor, "Cancel journey")
    route.last_status_update = _now()
    db.commit()
    db.refresh(route)
    return _route_response(route, db)


def restart_route(
    db: Session, school_id: int, route_id: int, actor: int | None,
    reason: str | None = None,
) -> dict:
    """Authorized administrative restart of a completed or cancelled route.

    Resets journey state (status, current stop, delay reason, stop progress)
    back to Scheduled so the route can be run again. Admin-only.
    """
    route = _get_route_journey(db, school_id, route_id)
    if route is None:
        raise NotFoundError("Route not found")
    _assert_admin(db, actor)
    if route.status not in _TERMINAL_STATUSES:
        raise AppError("Only a completed or cancelled route can be restarted")
    previous = route.status
    route.status = "Scheduled"
    route.current_stop_id = None
    route.delay_reason = None
    route.last_status_update = _now()
    _record_history(db, route, previous, "Scheduled", reason, actor, "Administrative restart")
    # Reset stop progress so the journey can be re-run.
    db.query(RouteStopProgress).filter(
        RouteStopProgress.route_id == route_id,
    ).update({RouteStopProgress.is_completed: False}, synchronize_session=False)
    db.query(RouteStudent).filter(
        RouteStudent.route_id == route_id,
    ).update({RouteStudent.status: "pending"}, synchronize_session=False)
    db.commit()
    db.refresh(route)
    return _route_response(route, db)


def _assert_admin(db: Session, actor: int | None) -> None:
    """Restart is admin-only: verify the actor holds the admin role."""
    if actor is None:
        raise ForbiddenError("Only an administrator may restart a route")
    user = db.query(User).filter(User.user_id == actor).first()
    if user is None or not is_school_admin(user.role):
        raise ForbiddenError("Only an administrator may restart a route")


def get_route_journey_detail(
    db: Session, school_id: int, route_id: int,
) -> dict | None:
    """Full journey detail for the route details screen (vertical timeline)."""
    route = _get_route_journey(db, school_id, route_id)
    if route is None:
        return None
    stops = (
        db.query(RouteStop)
        .filter(RouteStop.route_id == route_id, RouteStop.is_active.is_(True))
        .order_by(RouteStop.stop_order, RouteStop.stop_id)
        .all()
    )
    progress_rows = {
        p.stop_id: p for p in db.query(RouteStopProgress).filter(
            RouteStopProgress.route_id == route_id,
        ).all()
    }
    history = (
        db.query(RouteStatusHistory)
        .filter(RouteStatusHistory.route_id == route_id)
        .order_by(RouteStatusHistory.changed_at.desc(), RouteStatusHistory.history_id.desc())
        .all()
    )
    history_oldest_first = list(reversed(history))
    reset_index = max(
        (index for index, item in enumerate(history_oldest_first) if item.to_status == "Scheduled"),
        default=-1,
    )
    current_run_history = history_oldest_first[reset_index + 1:]
    started_at = next(
        (
            item.changed_at for item in current_run_history
            if item.to_status == "Running"
        ),
        None,
    )
    completed_at = (
        next(
            (
                item.changed_at for item in reversed(current_run_history)
                if item.to_status == "Completed"
            ),
            None,
        )
        if route.status == "Completed"
        else None
    )
    history_actor_ids = {item.changed_by for item in history if item.changed_by is not None}
    actor_names = (
        dict(
            db.query(User.user_id, User.username)
            .filter(User.user_id.in_(history_actor_ids))
            .all()
        )
        if history_actor_ids
        else {}
    )
    driver = (
        db.query(Pilot, Staff)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(Pilot.route_id == route_id)
        .first()
    )
    driver_name = driver[1].name if driver else None
    driver_pilot_id = driver[0].pilot_id if driver else None

    # Historical rows for retired stops stay in route_stop_progress but are
    # not part of the live stop set used for journey completion.
    active_stop_ids = {stop.stop_id for stop in stops}
    stops_completed = sum(
        1 for stop_id, p in progress_rows.items()
        if stop_id in active_stop_ids and p.is_completed
    )
    total_stops = len(stops)
    progress_percent = (
        round((stops_completed / total_stops) * 100, 1) if total_stops else 0.0
    )

    stop_reads = []
    for stop in stops:
        p = progress_rows.get(stop.stop_id)
        stop_reads.append({
            "stop_id": stop.stop_id,
            "stop_name": stop.name,
            "stop_order": stop.stop_order,
            "stop_type": stop.stop_type,
            "scheduled_time": stop.stop_time,
            "arrived_at": p.arrived_at if p else None,
            "pickup_completed_at": p.pickup_completed_at if p else None,
            "drop_completed_at": p.drop_completed_at if p else None,
            "is_completed": bool(p.is_completed) if p else False,
        })

    return {
        "route_id": route.route_id,
        "school_id": route.school_id,
        "name": route.name,
        "vehicle": route.vehicle,
        "driver_name": driver_name,
        "driver_pilot_id": driver_pilot_id,
        "status": route.status,
        "current_stop": (
            db.query(RouteStop.name).filter(
                RouteStop.stop_id == route.current_stop_id
            ).scalar() if route.current_stop_id else None
        ),
        "current_stop_id": route.current_stop_id,
        "delay_reason": route.delay_reason,
        "last_status_update": route.last_status_update,
        "actual_started_at": started_at,
        "actual_completed_at": completed_at,
        "scheduled_departure": stops[0].stop_time if stops else None,
        "expected_arrival": stops[-1].stop_time if stops else None,
        "stops_completed": stops_completed,
        "total_stops": total_stops,
        "progress_percent": progress_percent,
        "stops": stop_reads,
        "history": [
            {
                "history_id": h.history_id,
                "from_status": h.from_status,
                "to_status": h.to_status,
                "action": h.action,
                "reason": h.reason,
                "changed_by": h.changed_by,
                "changed_by_name": actor_names.get(h.changed_by),
                "changed_at": h.changed_at,
            }
            for h in history
        ],
    }


def list_routes_with_journey(
    db: Session, school_id: int, staff_id: int | None = None,
) -> list[dict]:
    """Routes with journey progress for the enhanced route listing table."""
    routes = (
        db.query(Route)
        .filter(Route.school_id == school_id, Route.is_active.is_(True))
        .join(Pilot, Pilot.route_id == Route.route_id)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(
            Pilot.staff_id == staff_id,
            Pilot.is_active.is_(True),
            Staff.is_active.is_(True),
        )
        if staff_id is not None
        else db.query(Route)
        .filter(Route.school_id == school_id, Route.is_active.is_(True))
    )
    routes = (
        routes
        .order_by(Route.name)
        .all()
    )
    route_ids = {r.route_id for r in routes}
    progress_map: dict[int, dict[int, RouteStopProgress]] = {}
    if route_ids:
        rows = db.query(RouteStopProgress).filter(
            RouteStopProgress.route_id.in_(route_ids),
        ).all()
        for p in rows:
            progress_map.setdefault(p.route_id, {})[p.stop_id] = p

    result = []
    for route in routes:
        prog = progress_map.get(route.route_id, {})
        stops = (
            db.query(RouteStop)
            .filter(RouteStop.route_id == route.route_id, RouteStop.is_active.is_(True))
            .all()
        )
        total = len(stops)
        active_stop_ids = {stop.stop_id for stop in stops}
        completed = sum(
            1 for stop_id, p in prog.items()
            if stop_id in active_stop_ids and p.is_completed
        )
        current_stop_name = None
        if route.current_stop_id:
            current_stop_name = (
                db.query(RouteStop.name)
                .filter(RouteStop.stop_id == route.current_stop_id)
                .scalar()
            )
        driver = (
            db.query(Pilot, Staff)
            .join(Staff, Staff.staff_id == Pilot.staff_id)
            .filter(Pilot.route_id == route.route_id)
            .first()
        )
        driver_name = driver[1].name if driver else None
        result.append({
            "route_id": route.route_id,
            "school_id": route.school_id,
            "name": route.name,
            "vehicle": route.vehicle,
            "driver_name": driver_name,
            "status": route.status,
            "current_stop_id": route.current_stop_id,
            "current_stop": current_stop_name,
            "stops_completed": completed,
            "total_stops": total,
            "delay_reason": route.delay_reason,
            "last_status_update": route.last_status_update,
        })
    return result


def add_stop(db: Session, route_id: int, data: dict) -> dict | None:
    name = data["stop_name"]
    if data.get("pickup_time"):
        db.add(RouteStop(
            route_id=route_id,
            name=name,
            stop_time=data["pickup_time"],
            stop_type="pickup",
            stop_order=data["pickup_order"],
        ))
    if data.get("drop_time"):
        db.add(RouteStop(
            route_id=route_id,
            name=name,
            stop_time=data["drop_time"],
            stop_type="drop",
            stop_order=data["drop_order"],
        ))
    db.commit()
    return get_stop_group(db, route_id, name)


def _stop_group(stops: list[RouteStop]) -> dict:
    pickup = next((stop for stop in stops if stop.stop_type == "pickup"), None)
    drop = next((stop for stop in stops if stop.stop_type == "drop"), None)
    representative = pickup or drop
    return {
        "stop_id": representative.stop_id,
        "route_id": representative.route_id,
        "stop_name": representative.name,
        "pickup_time": pickup.stop_time if pickup else None,
        "pickup_order": pickup.stop_order if pickup else None,
        "drop_time": drop.stop_time if drop else None,
        "drop_order": drop.stop_order if drop else None,
        "pickup_stop_id": pickup.stop_id if pickup else None,
        "drop_stop_id": drop.stop_id if drop else None,
    }


def get_stop_group(db: Session, route_id: int, name: str) -> dict | None:
    stops = (
        db.query(RouteStop)
        .filter(
            RouteStop.route_id == route_id,
            RouteStop.name == name,
            RouteStop.is_active.is_(True),
        )
        .order_by(RouteStop.stop_order, RouteStop.stop_id)
        .all()
    )
    return _stop_group(stops) if stops else None


def _group_stops_by_name(stops: list[RouteStop]) -> list[dict]:
    """Collapse a route's pickup/drop stop rows into one entry per stop name."""
    groups: dict[str, list[RouteStop]] = {}
    for stop in stops:
        groups.setdefault(stop.name, []).append(stop)
    return [_stop_group(group) for group in groups.values()]


def stops_for_routes(db: Session, route_ids: set[int]) -> dict[int, list[dict]]:
    """Stop schedule for several routes in a single query.

    The parent pick/drop snapshot needs the stops for every route its children
    ride, so this batches them rather than issuing a query per child.
    """
    if not route_ids:
        return {}
    rows = (
        db.query(RouteStop)
        .filter(RouteStop.route_id.in_(route_ids), RouteStop.is_active.is_(True))
        .order_by(RouteStop.route_id, RouteStop.stop_order, RouteStop.stop_id)
        .all()
    )
    by_route: dict[int, list[RouteStop]] = {}
    for row in rows:
        by_route.setdefault(row.route_id, []).append(row)
    return {rid: _group_stops_by_name(stops) for rid, stops in by_route.items()}


def list_stops(db: Session, route_id: int) -> list[dict]:
    stops = (
        db.query(RouteStop)
        .filter(RouteStop.route_id == route_id, RouteStop.is_active.is_(True))
        .order_by(RouteStop.stop_order, RouteStop.stop_id)
        .all()
    )
    return _group_stops_by_name(stops)


def get_stop(db: Session, stop_id: int) -> RouteStop | None:
    return db.query(RouteStop).filter(
        RouteStop.stop_id == stop_id, RouteStop.is_active.is_(True)
    ).first()


def update_stop(db: Session, stop: RouteStop, data: dict) -> dict:
    stops = (
        db.query(RouteStop)
        .filter(
            RouteStop.route_id == stop.route_id,
            RouteStop.name == stop.name,
            RouteStop.is_active.is_(True),
        )
        .all()
    )
    by_type = {item.stop_type: item for item in stops}
    name = data.get("stop_name") or stop.name
    for stop_type in ("pickup", "drop"):
        time_key = f"{stop_type}_time"
        order_key = f"{stop_type}_order"
        item = by_type.get(stop_type)
        if time_key in data and data[time_key] is not None:
            stop_time = data[time_key]
            stop_order = data.get(order_key)
            if item is None:
                item = RouteStop(
                    route_id=stop.route_id,
                    name=name,
                    stop_type=stop_type,
                    stop_time=stop_time,
                    stop_order=stop_order,
                )
                db.add(item)
            else:
                item.stop_time = stop_time
                if stop_order is not None:
                    item.stop_order = stop_order
        elif item is not None and order_key in data and data[order_key] is not None:
            item.stop_order = data[order_key]
        if item is not None:
            item.name = name
    for item in stops:
        item.name = name
    db.commit()
    return get_stop_group(db, stop.route_id, name)


def remove_stop(db: Session, stop_id: int) -> None:
    """Retire a stop instead of deleting it.

    TripStopProgress rows for completed trips reference route_stops; a hard
    delete would cascade away their recorded arrival/pickup/drop timestamps.
    Student assignments to the stop are cleared to mirror the former ON DELETE
    SET NULL behavior, so retired stops cannot block route completion.
    """
    stop = db.query(RouteStop).filter(RouteStop.stop_id == stop_id).first()
    if stop:
        stop.is_active = False
        assignments = (
            db.query(RouteStudent)
            .filter(
                RouteStudent.route_id == stop.route_id,
                or_(
                    RouteStudent.pickup_stop_id == stop_id,
                    RouteStudent.drop_stop_id == stop_id,
                ),
            )
            .all()
        )
        for assignment in assignments:
            if assignment.pickup_stop_id == stop_id:
                assignment.pickup_stop_id = None
            if assignment.drop_stop_id == stop_id:
                assignment.drop_stop_id = None
        db.commit()


def route_student_response(
    route_student: RouteStudent,
    student: Student,
    parent_name: str | None = None,
    class_name: str | None = None,
    pickup_stop_name: str | None = None,
    drop_stop_name: str | None = None,
) -> dict:
    return {
        "id": route_student.id,
        "route_id": route_student.route_id,
        "student_id": route_student.student_id,
        "student_name": student.name,
        "admission_no": student.admission_no,
        "photo_url": student.photo_url,
        "parent_name": parent_name,
        "class_name": class_name,
        "status": route_student.status,
        "pickup_stop_id": route_student.pickup_stop_id,
        "drop_stop_id": route_student.drop_stop_id,
        "pickup_stop_name": pickup_stop_name,
        "drop_stop_name": drop_stop_name,
    }


def _enrich_route_students(db: Session, pairs: list) -> list[dict]:
    """Attach display fields (parent, class, stop names) to route-student rows.

    Batched in three queries so row count never drives query count. Missing
    relations stay None and the frontend renders fallbacks.
    """
    student_ids = [student.student_id for _, student in pairs]
    parent_rows = (
        db.query(ParentStudent.student_id, Parent.name)
        .join(Parent, Parent.parent_id == ParentStudent.parent_id)
        .filter(ParentStudent.student_id.in_(student_ids), Parent.is_active.is_(True))
        .order_by(ParentStudent.student_id, Parent.parent_id)
        .all()
        if student_ids
        else []
    )
    parents: dict[int, str] = {}
    for sid, name in parent_rows:
        parents.setdefault(sid, name)
    class_ids = {student.class_id for _, student in pairs if student.class_id is not None}
    classes = (
        dict(
            db.query(SchoolClass.class_id, SchoolClass.name)
            .filter(SchoolClass.class_id.in_(class_ids))
            .all()
        )
        if class_ids
        else {}
    )
    stop_names = _stop_names(
        db,
        [rs.pickup_stop_id for rs, _ in pairs] + [rs.drop_stop_id for rs, _ in pairs],
    )
    return [
        route_student_response(
            rs,
            student,
            parent_name=parents.get(student.student_id),
            class_name=classes.get(student.class_id),
            pickup_stop_name=stop_names.get(rs.pickup_stop_id),
            drop_stop_name=stop_names.get(rs.drop_stop_id),
        )
        for rs, student in pairs
    ]


def _validate_route_stop(db: Session, route_id: int, stop_id: int) -> int:
    """A stop point assigned to a student must be a stop on that route."""
    stop = db.query(RouteStop).filter(RouteStop.stop_id == stop_id).first()
    if stop is None or stop.route_id != route_id:
        raise AppError("Stop point is not on this route")
    return stop.stop_id


def add_student(
    db: Session,
    route_id: int,
    student_id: int,
    pickup_stop_id: int | None = None,
    drop_stop_id: int | None = None,
) -> dict:
    student = db.query(Student).filter(
        Student.student_id == student_id,
        Student.is_active.is_(True),
    ).first()
    if not student:
        raise ConflictError("Student not found")
    if pickup_stop_id is not None:
        pickup_stop_id = _validate_route_stop(db, route_id, pickup_stop_id)
    if drop_stop_id is not None:
        drop_stop_id = _validate_route_stop(db, route_id, drop_stop_id)
    existing = db.query(RouteStudent).filter(
        RouteStudent.route_id == route_id, RouteStudent.student_id == student_id
    ).first()
    if existing:
        if pickup_stop_id is not None:
            existing.pickup_stop_id = pickup_stop_id
        if drop_stop_id is not None:
            existing.drop_stop_id = drop_stop_id
        db.commit()
        db.refresh(existing)
        return _enrich_route_students(db, [(existing, student)])[0]
    assigned_route = (
        db.query(RouteStudent)
        .filter(RouteStudent.student_id == student_id)
        .first()
    )
    if assigned_route:
        raise ConflictError(
            "Student is already assigned to another route. Remove the student "
            "from the current route before moving them."
        )
    rs = RouteStudent(
        route_id=route_id,
        student_id=student_id,
        pickup_stop_id=pickup_stop_id,
        drop_stop_id=drop_stop_id,
    )
    db.add(rs)
    db.commit()
    db.refresh(rs)
    return _enrich_route_students(db, [(rs, student)])[0]


def remove_student(db: Session, route_id: int, student_id: int) -> None:
    db.query(RouteStudent).filter(
        RouteStudent.route_id == route_id, RouteStudent.student_id == student_id
    ).delete()
    db.commit()


def list_route_students(db: Session, route_id: int) -> list[dict]:
    rows = (
        db.query(RouteStudent, Student)
        .join(Student, Student.student_id == RouteStudent.student_id)
        .filter(RouteStudent.route_id == route_id)
        .order_by(Student.name)
        .all()
    )
    return _enrich_route_students(db, [(route_student, student) for route_student, student in rows])


def get_route_student(db: Session, route_id: int, student_id: int) -> RouteStudent | None:
    return db.query(RouteStudent).filter(
        RouteStudent.route_id == route_id,
        RouteStudent.student_id == student_id,
    ).first()


def update_student_status(
    db: Session, route_id: int, student_id: int, status: str,
    actor: int | None = None,
) -> dict | None:
    rs = db.query(RouteStudent).filter(
        RouteStudent.route_id == route_id, RouteStudent.student_id == student_id
    ).first()
    if rs:
        previous_status = rs.status
        rs.status = status
        route = db.query(Route).filter(Route.route_id == route_id).first()
        if route is not None and actor is not None and previous_status != status:
            student = db.query(Student).filter(Student.student_id == student_id).first()
            student_name = student.name if student else f"Student #{student_id}"
            route.last_status_update = _now()
            db.add(RouteStatusHistory(
                route_id=route_id,
                from_status=route.status,
                to_status=route.status,
                action="Update student pickup/drop status",
                reason=f"{student_name}: {previous_status} -> {status}",
                changed_by=actor,
            ))
        db.commit()
        db.refresh(rs)
        student = db.query(Student).filter(Student.student_id == student_id).first()
        return route_student_response(rs, student) if student else None
    return None


def list_children_pickdrop(db: Session, school_id: int, parent_id: int) -> list[dict]:
    """Pick/drop snapshot for every active child of a parent at a school.

    Students assigned to an active route get the route details plus their
    current pick/drop status; unassigned children are included with
    status "not_assigned" so the parent portal can show one row per child.
    """
    parent = db.query(Parent).filter(
        Parent.parent_id == parent_id, Parent.school_id == school_id
    ).first()
    if not parent:
        return []
    student_ids = [
        row[0]
        for row in db.query(ParentStudent.student_id)
        .filter(ParentStudent.parent_id == parent_id)
        .all()
    ]
    if not student_ids:
        return []
    assigned = {
        rs.student_id: {
            "route_id": route.route_id,
            "route_name": route.name,
            "vehicle": route.vehicle,
            "driver_name": route.driver_name,
            "status": rs.status,
        }
        for rs, route, student in (
            db.query(RouteStudent, Route, Student)
            .join(Route, Route.route_id == RouteStudent.route_id)
            .join(Student, Student.student_id == RouteStudent.student_id)
            .filter(
                RouteStudent.student_id.in_(student_ids),
                Route.school_id == school_id,
                Route.is_active.is_(True),
                Student.school_id == school_id,
                Student.is_active.is_(True),
            )
            .all()
        )
    }
    students = (
        db.query(Student)
        .filter(
            Student.student_id.in_(student_ids),
            Student.school_id == school_id,
            Student.is_active.is_(True),
        )
        .order_by(Student.name)
        .all()
    )
    stops_by_route = stops_for_routes(
        db, {info["route_id"] for info in assigned.values() if info["route_id"]}
    )
    result = []
    for student in students:
        route = assigned.get(student.student_id)
        result.append(
            {
                "student_id": student.student_id,
                "student_name": student.name,
                "admission_no": student.admission_no,
                "route_id": route["route_id"] if route else None,
                "route_name": route["route_name"] if route else None,
                "vehicle": route["vehicle"] if route else None,
                "driver_name": route["driver_name"] if route else None,
                "status": route["status"] if route else "not_assigned",
                # Empty for an unassigned child, so the client can tell "no
                # route" apart from "route with no stops configured".
                "stops": stops_by_route.get(route["route_id"], []) if route else [],
            }
        )
    return result


def get_parent_vehicle_status(
    db: Session, school_id: int, parent_id: int | None, student_id: int,
) -> dict:
    """Return one linked child's transport view without exposing route rosters."""
    if parent_id is None:
        raise ForbiddenError("User is not linked to a parent account")
    owned = (
        db.query(ParentStudent.student_id)
        .join(Parent, Parent.parent_id == ParentStudent.parent_id)
        .filter(
            ParentStudent.parent_id == parent_id,
            ParentStudent.student_id == student_id,
            Parent.school_id == school_id,
        )
        .first()
    )
    student = (
        db.query(Student)
        .filter(
            Student.student_id == student_id,
            Student.school_id == school_id,
            Student.is_active.is_(True),
        )
        .first()
    )
    if owned is None or student is None:
        raise ForbiddenError("You do not have access to this student's transport status")

    class_name = db.query(SchoolClass.name).filter(
        SchoolClass.class_id == student.class_id,
        SchoolClass.school_id == school_id,
    ).scalar()
    today = date.today()
    result = {
        "student_id": student.student_id,
        "student_name": student.name,
        "class_name": class_name,
        "journey_date": today,
        "has_transport_assignment": False,
        "status": None,
        "pickup": {
            "status": "pending", "journey_date": today,
        },
        "drop": {
            "status": "pending", "journey_date": today,
        },
        "stops": [],
    }

    assignment = (
        db.query(RouteStudent, Route)
        .join(Route, Route.route_id == RouteStudent.route_id)
        .filter(
            RouteStudent.student_id == student_id,
            Route.school_id == school_id,
            Route.is_active.is_(True),
        )
        .first()
    )
    if assignment is None:
        return result

    route_student, route = assignment
    result.update({
        "has_transport_assignment": True,
        "route_id": route.route_id,
        "route_name": route.name,
        "vehicle": route.vehicle,
        "status": (
            route.status
            if route.last_status_update and route.last_status_update.date() == today
            else "Scheduled"
        ),
        "current_stop_id": (
            route.current_stop_id
            if route.last_status_update and route.last_status_update.date() == today
            else None
        ),
        "last_updated": (
            route.last_status_update
            if route.last_status_update and route.last_status_update.date() == today
            else None
        ),
    })
    driver = (
        db.query(Pilot, Staff)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(
            Pilot.route_id == route.route_id,
            Pilot.is_active.is_(True),
            Staff.is_active.is_(True),
        )
        .first()
    )
    result["pilot_name"] = driver[1].name if driver else None

    stops = (
        db.query(RouteStop)
        .filter(RouteStop.route_id == route.route_id, RouteStop.is_active.is_(True))
        .order_by(RouteStop.stop_order, RouteStop.stop_id)
        .all()
    )
    stop_by_id = {stop.stop_id: stop for stop in stops}
    progress_by_stop = {
        progress.stop_id: progress
        for progress in db.query(RouteStopProgress)
        .filter(RouteStopProgress.route_id == route.route_id)
        .all()
        if any(
            timestamp is not None and timestamp.date() == today
            for timestamp in (
                progress.arrived_at,
                progress.pickup_completed_at,
                progress.drop_completed_at,
            )
        )
    }
    grouped = _group_stops_by_name(stops)
    stop_rows = []
    for stop in grouped:
        ids = [stop["pickup_stop_id"], stop["drop_stop_id"]]
        progress = [progress_by_stop[sid] for sid in ids if sid in progress_by_stop]
        stop_rows.append({
            "stop_id": stop["stop_id"],
            "stop_name": stop["stop_name"],
            "stop_order": min(
                order for order in (stop["pickup_order"], stop["drop_order"])
                if order is not None
            ) if stop["pickup_order"] is not None or stop["drop_order"] is not None else 0,
            "pickup_time": stop["pickup_time"],
            "drop_time": stop["drop_time"],
            "arrived_at": max(
                (item.arrived_at for item in progress if item.arrived_at is not None),
                default=None,
            ),
            "pickup_completed_at": max(
                (item.pickup_completed_at for item in progress if item.pickup_completed_at is not None),
                default=None,
            ),
            "drop_completed_at": max(
                (item.drop_completed_at for item in progress if item.drop_completed_at is not None),
                default=None,
            ),
            "is_current": (
                result["current_stop_id"] is not None
                and result["current_stop_id"] in ids
            ),
            "is_completed": any(item.is_completed for item in progress),
            "is_child_pickup": (
                route_student.pickup_stop_id is not None
                and route_student.pickup_stop_id in ids
            ),
            "is_child_drop": (
                route_student.drop_stop_id is not None
                and route_student.drop_stop_id in ids
            ),
        })
    stop_rows.sort(key=lambda item: (item["stop_order"], item["stop_id"]))
    result["stops"] = stop_rows
    completed = sum(1 for stop in stop_rows if stop["is_completed"])
    result["total_stops"] = len(stop_rows)
    result["completed_stops"] = completed
    result["progress_percent"] = round(completed / len(stop_rows) * 100) if stop_rows else 0
    current = stop_by_id.get(result["current_stop_id"])
    result["current_stop"] = current.name if current else None
    first_stop = next((stop for stop in stops if stop.stop_type == "pickup"), None)
    final_stop = max(stops, key=lambda stop: stop.stop_order, default=None)
    result["scheduled_departure"] = first_stop.stop_time if first_stop else None
    result["expected_arrival"] = final_stop.stop_time if final_stop else None
    pickup_stop = stop_by_id.get(route_student.pickup_stop_id)
    drop_stop = stop_by_id.get(route_student.drop_stop_id)
    pickup_trip = None
    drop_trip = None
    trips = (
        db.query(Trip, TripStudent)
        .join(TripStudent, TripStudent.trip_id == Trip.trip_id)
        .filter(
            Trip.school_id == school_id,
            Trip.route_id == route.route_id,
            Trip.trip_date == today,
            TripStudent.student_id == student_id,
        )
        .all()
    )
    for trip, trip_student in trips:
        if trip.direction == "pickup":
            pickup_trip = (trip, trip_student)
        elif trip.direction == "drop":
            drop_trip = (trip, trip_student)
    current_pair = max(
        (pair for pair in (pickup_trip, drop_trip) if pair),
        key=lambda pair: (
            {"in_progress": 3, "scheduled": 2, "completed": 1, "cancelled": 0}.get(pair[0].status, -1),
            pair[0].trip_id,
        ),
        default=None,
    )
    current_trip = current_pair[0] if current_pair else None
    if current_trip:
        result["status"] = {
            "scheduled": "Scheduled",
            "in_progress": (
                result["status"]
                if result["status"] in {"Starting Soon", "Delayed", "At Stop"}
                else "Running"
            ),
            "completed": "Completed",
            "cancelled": "Cancelled",
        }.get(current_trip.status, result["status"])

    def activity(stop, pair, direction):
        trip, outcome = pair if pair else (None, None)
        status = "pending"
        actual_at = None
        stop_id = stop.stop_id if stop else None
        if trip is not None and trip.status == "cancelled":
            status = "cancelled"
        elif outcome is not None and direction == "pickup":
            stop_id = outcome.boarding_stop_id or stop_id
            actual_at = outcome.boarding_at
            status = {
                "picked": "picked_up",
                "did_not_board": "missed",
            }.get(outcome.boarding_status, "pending")
        elif outcome is not None:
            stop_id = outcome.drop_stop_id or stop_id
            actual_at = outcome.drop_at
            status = {
                "dropped": "dropped",
                "drop_not_recorded": "missed",
            }.get(outcome.drop_status, "pending")
        activity_stop = stop_by_id.get(stop_id)
        return {
            "stop_id": stop_id,
            "stop_name": activity_stop.name if activity_stop else None,
            "scheduled_time": stop.stop_time if stop else None,
            "actual_at": actual_at,
            "status": status,
            "journey_date": trip.trip_date if trip else today,
        }

    result["pickup"] = activity(pickup_stop, pickup_trip, "pickup")
    result["drop"] = activity(drop_stop, drop_trip, "drop")
    result["actual_started_at"] = current_trip.started_at if current_trip else None
    result["actual_completed_at"] = current_trip.ended_at if current_trip else None
    event_times = [
        result["last_updated"],
        result["pickup"]["actual_at"],
        result["drop"]["actual_at"],
        *(
            timestamp
            for progress in progress_by_stop.values()
            for timestamp in (progress.arrived_at, progress.pickup_completed_at, progress.drop_completed_at)
        ),
    ]
    result["last_updated"] = max((value for value in event_times if value), default=None)
    return result


def _trip_summary_row(trip: Trip, route: Route) -> dict:
    """Common trip-row shape shared by admin, pilot and parent responses."""
    return {
        "trip_id": trip.trip_id,
        "trip_date": trip.trip_date,
        "route_id": trip.route_id,
        "route_name": route.name,
        "direction": trip.direction,
        "status": trip.status,
        "pilot_id": trip.pilot_id,
        "driver_name": trip.driver_name,
        "vehicle": trip.vehicle,
        "started_at": trip.started_at,
        "ended_at": trip.ended_at,
        "cancelled_at": trip.cancelled_at,
    }


def _trip_query(db: Session, school_id: int):
    """Trip joined with its route, scoped to one school. Driver name is read
    from the immutable snapshot on Trip, so no staff/pilot join is needed."""
    return (
        db.query(Trip, Route)
        .join(Route, Route.route_id == Trip.route_id)
        .filter(Trip.school_id == school_id)
    )


def _apply_date_filters(query, from_date, to_date):
    if from_date is not None:
        query = query.filter(Trip.trip_date >= from_date)
    if to_date is not None:
        query = query.filter(Trip.trip_date <= to_date)
    return query


def _ensure_filter_exists(db: Session, school_id: int, route_id: int | None, pilot_id: int | None):
    """Cross-school filter ids must not silently match other schools' rows."""
    if route_id is not None:
        route = (
            db.query(Route.route_id)
            .filter(Route.route_id == route_id, Route.school_id == school_id)
            .first()
        )
        if route is None:
            raise AppError("Route not found for this school")
    if pilot_id is not None:
        pilot = (
            db.query(Pilot.pilot_id)
            .join(Staff, Staff.staff_id == Pilot.staff_id)
            .filter(Pilot.pilot_id == pilot_id, Staff.school_id == school_id)
            .first()
        )
        if pilot is None:
            raise AppError("Pilot not found for this school")


def _outcome_summary_map(db: Session, trip_ids: list[int]) -> dict[int, str]:
    """One batched query per status axis -> deterministic per-trip summary
    strings. Keeps the admin list free of per-row N+1 badge queries."""
    if not trip_ids:
        return {}
    boarding_counts: dict[int, dict[str, int]] = {}
    for trip_id, status, count in (
        db.query(TripStudent.trip_id, TripStudent.boarding_status, func.count())
        .filter(
            TripStudent.trip_id.in_(trip_ids),
            TripStudent.boarding_status != "pending",
        )
        .group_by(TripStudent.trip_id, TripStudent.boarding_status)
        .all()
    ):
        boarding_counts.setdefault(trip_id, {})[status] = count
    drop_counts: dict[int, dict[str, int]] = {}
    for trip_id, status, count in (
        db.query(TripStudent.trip_id, TripStudent.drop_status, func.count())
        .filter(
            TripStudent.trip_id.in_(trip_ids),
            TripStudent.drop_status != "pending",
        )
        .group_by(TripStudent.trip_id, TripStudent.drop_status)
        .all()
    ):
        drop_counts.setdefault(trip_id, {})[status] = count
    result: dict[int, str] = {}
    for trip_id in trip_ids:
        counts = boarding_counts.get(trip_id, {})
        parts = []
        for key in ("picked", "did_not_board"):
            if counts.get(key):
                parts.append(f"{counts[key]} {key.replace('_', ' ')}")
        counts = drop_counts.get(trip_id, {})
        for key in ("dropped", "drop_not_recorded"):
            if counts.get(key):
                parts.append(f"{counts[key]} {key.replace('_', ' ')}")
        result[trip_id] = " · ".join(parts)
    return result


def _trip_activity_summary_map(db: Session, trip_ids: list[int]) -> dict[int, dict[str, int]]:
    if not trip_ids:
        return {}
    result: dict[int, dict[str, int]] = {}
    for trip_id, status, count in (
        db.query(TripStudent.trip_id, TripStudent.boarding_status, func.count())
        .filter(TripStudent.trip_id.in_(trip_ids))
        .group_by(TripStudent.trip_id, TripStudent.boarding_status)
        .all()
    ):
        item = result.setdefault(trip_id, {})
        item["student_count"] = item.get("student_count", 0) + count
        key = {
            "picked": "boarded_count",
            "did_not_board": "did_not_board_count",
            "pending": "pending_pickup_count",
        }[status]
        item[key] = count
    for trip_id, status, count in (
        db.query(TripStudent.trip_id, TripStudent.drop_status, func.count())
        .filter(TripStudent.trip_id.in_(trip_ids))
        .group_by(TripStudent.trip_id, TripStudent.drop_status)
        .all()
    ):
        item = result.setdefault(trip_id, {})
        item["student_count"] = max(
            item.get("student_count", 0),
            sum(item.get(key, 0) for key in (
                "boarded_count", "did_not_board_count", "pending_pickup_count",
            )),
        )
        key = {
            "dropped": "dropped_count",
            "drop_not_recorded": "drop_not_recorded_count",
            "pending": "pending_drop_count",
        }[status]
        item[key] = count
    for item in result.values():
        item.setdefault("student_count", 0)
        item.setdefault("boarded_count", 0)
        item.setdefault("did_not_board_count", 0)
        item.setdefault("dropped_count", 0)
        item.setdefault("pending_pickup_count", 0)
        item.setdefault("pending_drop_count", 0)
        item["pending_count"] = item["pending_pickup_count"] + item["pending_drop_count"]
        item.setdefault("drop_not_recorded_count", 0)
    return result


def _filtered_admin_trip_query(
    db: Session,
    school_id: int,
    route_id: int | None,
    pilot_id: int | None,
    direction: str | None,
    status: str | None,
    from_date,
    to_date,
    vehicle: str | None = None,
    search: str | None = None,
):
    _ensure_filter_exists(db, school_id, route_id, pilot_id)
    query = _trip_query(db, school_id)
    if route_id is not None:
        query = query.filter(Trip.route_id == route_id)
    if pilot_id is not None:
        query = query.filter(Trip.pilot_id == pilot_id)
    if direction is not None:
        query = query.filter(Trip.direction == direction)
    if status == "incomplete":
        has_incomplete_student_activity = db.query(TripStudent.trip_id).filter(
            TripStudent.trip_id == Trip.trip_id,
            or_(
                TripStudent.boarding_status == "pending",
                TripStudent.drop_status.in_(("pending", "drop_not_recorded")),
            ),
        ).exists().correlate(Trip)
        query = query.filter(or_(
            Trip.status.in_(("scheduled", "in_progress")),
            has_incomplete_student_activity,
        ))
    elif status is not None:
        query = query.filter(Trip.status == status)
    if vehicle:
        query = query.filter(Trip.vehicle == vehicle)
    if search:
        term = f"%{search.strip()}%"
        query = query.filter(or_(
            Route.name.ilike(term),
            Trip.vehicle.ilike(term),
            Trip.driver_name.ilike(term),
        ))
    return _apply_date_filters(query, from_date, to_date)


def list_admin_trip_history_page(
    db: Session,
    school_id: int,
    route_id: int | None,
    pilot_id: int | None,
    direction: str | None,
    status: str | None,
    from_date,
    to_date,
    vehicle: str | None,
    search: str | None,
    page: int,
    page_size: int,
    sort_by: str,
    sort_order: str,
) -> dict:
    query = _filtered_admin_trip_query(
        db, school_id, route_id, pilot_id, direction, status, from_date, to_date,
        vehicle, search,
    )
    total = query.count()
    status_counts = dict(query.with_entities(
        Trip.status, func.count(Trip.trip_id)
    ).group_by(Trip.status).all())
    direction_counts = dict(query.with_entities(
        Trip.direction, func.count(Trip.trip_id)
    ).group_by(Trip.direction).all())
    incomplete = query.outerjoin(
        TripStudent, TripStudent.trip_id == Trip.trip_id
    ).filter(or_(
        Trip.status.in_(("scheduled", "in_progress")),
        TripStudent.boarding_status == "pending",
        TripStudent.drop_status.in_(("pending", "drop_not_recorded")),
    )).with_entities(func.count(func.distinct(Trip.trip_id))).scalar() or 0

    sort_columns = {
        "date": Trip.trip_date,
        "route": Route.name,
        "pilot": Trip.driver_name,
        "status": Trip.status,
    }
    sort_column = sort_columns[sort_by]
    sort_column = sort_column.asc() if sort_order == "asc" else sort_column.desc()
    rows = (
        query.order_by(sort_column, Trip.trip_date.desc(), Trip.trip_id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    items = [_trip_summary_row(trip, route) for trip, route in rows]
    trip_ids = [item["trip_id"] for item in items]
    outcomes = _outcome_summary_map(db, trip_ids)
    activities = _trip_activity_summary_map(db, trip_ids)
    for item in items:
        item["outcome_summary"] = outcomes.get(item["trip_id"], "")
        item.update(activities.get(item["trip_id"], {
            "student_count": 0,
            "boarded_count": 0,
            "did_not_board_count": 0,
            "dropped_count": 0,
            "pending_pickup_count": 0,
            "pending_drop_count": 0,
            "pending_count": 0,
            "drop_not_recorded_count": 0,
        }))

    vehicle_options = [
        value for (value,) in db.query(Trip.vehicle)
        .filter(Trip.school_id == school_id, Trip.vehicle.isnot(None), Trip.vehicle != "")
        .distinct().order_by(Trip.vehicle).all()
    ]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
        "summary": {
            "total": total,
            "completed": status_counts.get("completed", 0),
            "incomplete": incomplete,
            "cancelled": status_counts.get("cancelled", 0),
            "pickup": direction_counts.get("pickup", 0),
            "drop": direction_counts.get("drop", 0),
        },
        "vehicle_options": vehicle_options,
    }


def list_trips(
    db: Session,
    school_id: int,
    route_id: int | None = None,
    pilot_id: int | None = None,
    direction: str | None = None,
    status: str | None = None,
    from_date=None,
    to_date=None,
) -> list[dict]:
    """Admin history list. Filters that reference another school's route/pilot
    are rejected rather than silently returning an empty/spoofed set."""
    _ensure_filter_exists(db, school_id, route_id, pilot_id)
    query = _trip_query(db, school_id)
    if route_id is not None:
        query = query.filter(Trip.route_id == route_id)
    if pilot_id is not None:
        query = query.filter(Trip.pilot_id == pilot_id)
    if direction is not None:
        query = query.filter(Trip.direction == direction)
    if status is not None:
        query = query.filter(Trip.status == status)
    query = _apply_date_filters(query, from_date, to_date)
    rows = query.order_by(Trip.trip_date.desc(), Trip.trip_id.desc()).all()
    summaries = []
    for trip, route in rows:
        summary = _trip_summary_row(trip, route)
        summaries.append(summary)
    summaries_by_id = {summary["trip_id"]: summary for summary in summaries}
    outcome_summary = _outcome_summary_map(db, [s["trip_id"] for s in summaries])
    for trip_id, text in outcome_summary.items():
        summaries_by_id[trip_id]["outcome_summary"] = text
    for summary in summaries:
        summary.setdefault("outcome_summary", "")
    return summaries


def list_vehicle_monitoring(db: Session, school_id: int, trip_date: date) -> list[dict]:
    """Build school-scoped, direction-specific monitoring rows for one date."""
    routes = (
        db.query(Route)
        .filter(
            Route.school_id == school_id,
            Route.is_active.is_(True),
            Route.vehicle.isnot(None),
            Route.vehicle != "",
        )
        .order_by(Route.name)
        .all()
    )
    if not routes:
        return []

    destination_name = db.query(School.name).filter(
        School.school_id == school_id
    ).scalar()
    route_ids = {route.route_id for route in routes}
    stops_by_route = stops_for_routes(db, route_ids)
    route_progress_by_stop = {}
    if trip_date == date.today():
        for progress in db.query(RouteStopProgress).filter(
            RouteStopProgress.route_id.in_(route_ids)
        ).all():
            route_progress_by_stop[(progress.route_id, progress.stop_id)] = progress
    roster_pairs = (
        db.query(RouteStudent, Student)
        .join(Student, Student.student_id == RouteStudent.student_id)
        .filter(RouteStudent.route_id.in_(route_ids))
        .order_by(RouteStudent.route_id, Student.name)
        .all()
    )
    roster_by_route: dict[int, list[dict]] = {}
    for roster in _enrich_route_students(db, roster_pairs):
        roster_by_route.setdefault(roster["route_id"], []).append(roster)

    trips = (
        db.query(Trip)
        .filter(Trip.school_id == school_id, Trip.route_id.in_(route_ids), Trip.trip_date == trip_date)
        .all()
    )
    trips_by_route_direction = {
        (trip.route_id, trip.direction): trip for trip in trips
    }
    trip_student_rows = (
        db.query(TripStudent, Student)
        .join(Student, Student.student_id == TripStudent.student_id)
        .filter(TripStudent.trip_id.in_([trip.trip_id for trip in trips]))
        .all()
    ) if trips else []
    outcomes_by_trip: dict[int, dict[int, dict]] = {}
    for outcome, student in trip_student_rows:
        outcomes_by_trip.setdefault(outcome.trip_id, {})[outcome.student_id] = {
            "student_name": student.name,
            "boarding_status": outcome.boarding_status,
            "boarding_at": outcome.boarding_at,
            "boarding_stop_id": outcome.boarding_stop_id,
            "drop_status": outcome.drop_status,
            "drop_at": outcome.drop_at,
            "drop_stop_id": outcome.drop_stop_id,
        }

    result = []
    for route in routes:
        grouped_stops = stops_by_route.get(route.route_id, [])
        route_roster = roster_by_route.get(route.route_id, [])
        directions = {
            direction
            for direction, stop_id_key in (
                ("pickup", "pickup_stop_id"),
                ("drop", "drop_stop_id"),
            )
            if any(stop.get(stop_id_key) is not None for stop in grouped_stops)
        }
        directions.update(
            trip.direction for trip in trips if trip.route_id == route.route_id
        )

        for direction in sorted(directions):
            is_pickup = direction == "pickup"
            stop_id_key = "pickup_stop_id" if is_pickup else "drop_stop_id"
            time_key = "pickup_time" if is_pickup else "drop_time"
            order_key = "pickup_order" if is_pickup else "drop_order"
            status_key = "boarding_status" if is_pickup else "drop_status"
            time_value_key = "boarding_at" if is_pickup else "drop_at"
            recorded_stop_key = "boarding_stop_id" if is_pickup else "drop_stop_id"
            complete_statuses = {"picked", "did_not_board"} if is_pickup else {
                "dropped", "drop_not_recorded"
            }
            trip = trips_by_route_direction.get((route.route_id, direction))
            trip_outcomes = outcomes_by_trip.get(trip.trip_id, {}) if trip else {}
            roster = [
                student for student in route_roster
                if student.get(stop_id_key) is not None
                and (trip is None or student["student_id"] in trip_outcomes)
            ]
            selected_stops = sorted(
                (stop for stop in grouped_stops if stop.get(stop_id_key) is not None),
                key=lambda stop: (stop.get(order_key) or 0, stop["stop_id"]),
            )

            stop_rows = []
            activity_times = []
            for index, stop in enumerate(selected_stops):
                assigned = [
                    student for student in roster
                    if student.get(stop_id_key) == stop[stop_id_key]
                ]
                students_at_stop = []
                for student in assigned:
                    outcome = trip_outcomes.get(student["student_id"], {})
                    activity_status = outcome.get(status_key, "pending")
                    actual_at = outcome.get(time_value_key)
                    actual_stop_id = outcome.get(recorded_stop_key)
                    students_at_stop.append({
                        "student": student,
                        "outcome": outcome,
                        "activity_status": activity_status,
                        "actual_at": actual_at,
                        "actual_stop_id": actual_stop_id,
                    })
                completed_count = sum(
                    row["activity_status"] in complete_statuses
                    for row in students_at_stop
                )
                pending_count = len(students_at_stop) - completed_count
                is_complete = (
                    bool(trip and trip.status in ("in_progress", "completed"))
                    if not students_at_stop
                    else pending_count == 0
                )
                actual_times = [
                    row["actual_at"] for row in students_at_stop if row["actual_at"]
                ]
                actual_at = min(actual_times) if actual_times else None
                route_progress = route_progress_by_stop.get(
                    (route.route_id, stop[stop_id_key])
                )
                if (
                    route_progress
                    and route_progress.arrived_at
                    and (trip is None or trip.started_at is None or route_progress.arrived_at >= trip.started_at)
                ):
                    actual_at = min(
                        [value for value in (actual_at, route_progress.arrived_at) if value]
                    )
                if actual_at:
                    activity_times.append(actual_at)
                stop_rows.append({
                    "stop_id": stop[stop_id_key],
                    "stop_name": stop["stop_name"],
                    "scheduled_time": stop.get(time_key) or "",
                    "stop_order": stop.get(order_key) or index + 1,
                    "status": "completed" if is_complete else "upcoming",
                    "actual_at": actual_at,
                    "student_count": len(students_at_stop),
                    "completed_count": completed_count,
                    "pending_count": pending_count,
                })

            completed_stops = sum(stop["status"] == "completed" for stop in stop_rows)
            if trip and trip.status == "in_progress":
                pending_indices = [
                    index for index, stop in enumerate(stop_rows)
                    if stop["status"] != "completed"
                ]
                current_index = pending_indices[0] if pending_indices else None
                latest_actual = max(activity_times) if activity_times else None
                if latest_actual:
                    latest_index = max(
                        (
                            index for index, stop in enumerate(stop_rows)
                            if stop["actual_at"] is not None
                        ),
                        key=lambda index: (stop_rows[index]["actual_at"], index),
                        default=None,
                    )
                    if latest_index is not None and stop_rows[latest_index]["status"] != "completed":
                        current_index = latest_index
                current_stop = (
                    stop_rows[current_index]["stop_name"]
                    if current_index is not None else None
                )
                for index, stop in enumerate(stop_rows):
                    if stop["status"] != "completed":
                        stop["status"] = "current" if index == current_index else "upcoming"
            else:
                current_stop = None

            students = []
            for student in roster:
                outcome = trip_outcomes.get(student["student_id"], {})
                students.append({
                    "student_id": student["student_id"],
                    "student_name": outcome.get("student_name") or student["student_name"],
                    "class_name": student.get("class_name"),
                    "pickup_route_stop_id": student.get("pickup_stop_id"),
                    "pickup_stop_name": student.get("pickup_stop_name"),
                    "drop_route_stop_id": student.get("drop_stop_id"),
                    "drop_stop_name": student.get("drop_stop_name"),
                    "boarding_status": outcome.get("boarding_status", "pending"),
                    "boarding_at": outcome.get("boarding_at"),
                    "boarding_stop_id": outcome.get("boarding_stop_id"),
                    "drop_status": outcome.get("drop_status", "pending"),
                    "drop_at": outcome.get("drop_at"),
                    "drop_stop_id": outcome.get("drop_stop_id"),
                })

            scheduled_times = [stop["scheduled_time"] for stop in stop_rows if stop["scheduled_time"]]
            pending_pickups = sum(
                student["boarding_status"] == "pending" for student in students
            )
            pending_drops = sum(
                student["drop_status"] == "pending" for student in students
            )
            status = trip.status if trip else "scheduled"
            if trip_date == date.today() and route.status == "Starting Soon":
                status = "starting_soon"
            if (
                trip
                and trip.status == "in_progress"
                and trip_date == date.today()
                and route.last_status_update
                and (trip.started_at is None or route.last_status_update >= trip.started_at)
            ):
                if route.status == "Delayed":
                    status = "delayed"
                elif route.status == "At Stop":
                    status = "at_stop"
            total_stops = len(stop_rows)
            last_updated = max(
                [
                    value for value in [
                        trip.started_at if trip else None,
                        trip.ended_at if trip else None,
                        trip.cancelled_at if trip else None,
                        trip.created_at if trip else None,
                        route.last_status_update if trip_date == date.today() else None,
                        *activity_times,
                    ] if value is not None
                ],
                default=None,
            )
            result.append({
                "trip_id": trip.trip_id if trip else None,
                "trip_date": trip_date,
                "route_id": route.route_id,
                "route_name": route.name,
                "destination_name": destination_name,
                "direction": direction,
                "status": status,
                "vehicle": trip.vehicle if trip else route.vehicle,
                "pilot_id": trip.pilot_id if trip else (
                    route.pilot.pilot_id if route.pilot is not None else None
                ),
                "pilot_name": trip.driver_name if trip else route.driver_name,
                "scheduled_departure": scheduled_times[0] if scheduled_times else None,
                "expected_arrival": scheduled_times[-1] if scheduled_times else None,
                "started_at": trip.started_at if trip else None,
                "ended_at": trip.ended_at if trip else None,
                "cancelled_at": trip.cancelled_at if trip else None,
                "cancellation_reason": trip.cancellation_reason if trip else None,
                "current_stop": current_stop,
                "total_stops": total_stops,
                "completed_stops": completed_stops,
                "progress_percent": (
                    round(completed_stops * 100 / total_stops) if total_stops else 0
                ),
                "last_updated": last_updated,
                "total_students": len(students),
                "picked_up_count": sum(
                    student["boarding_status"] == "picked" for student in students
                ),
                "dropped_count": sum(
                    student["drop_status"] == "dropped" for student in students
                ),
                "pending_pickup_count": pending_pickups,
                "pending_drop_count": pending_drops,
                "stops": stop_rows,
                "students": students,
            })
    return result


def _trip_students(db: Session, trip_id: int) -> list[dict]:
    """All of a trip's students in one joined query (no per-student N+1)."""
    rows = (
        db.query(TripStudent, Student)
        .join(Student, Student.student_id == TripStudent.student_id)
        .filter(TripStudent.trip_id == trip_id)
        .order_by(Student.name)
        .all()
    )
    return [
        {
            "student_id": trip_student.student_id,
            "student_name": student.name,
            "boarding_status": trip_student.boarding_status,
            "boarding_at": trip_student.boarding_at,
            "boarding_stop_id": trip_student.boarding_stop_id,
            "drop_status": trip_student.drop_status,
            "drop_at": trip_student.drop_at,
            "drop_stop_id": trip_student.drop_stop_id,
        }
        for trip_student, student in rows
    ]


def _trip_stop_progress(db: Session, trip_id: int, route_id: int) -> list[dict]:
    """Only this run's stop events, with stop identity snapshotted at write time.

    Name, order and schedule come from TripStopProgress so renaming, reordering
    or retiring a RouteStop cannot rewrite a completed trip. RouteStop is only
    joined for stop_type and to serve rows written before the snapshot columns
    existed (their NULL snapshots fall back to the still-referenced stop).
    """
    rows = (
        db.query(TripStopProgress, RouteStop)
        .join(RouteStop, RouteStop.stop_id == TripStopProgress.stop_id)
        .filter(
            TripStopProgress.trip_id == trip_id,
            RouteStop.route_id == route_id,
        )
        .order_by(
            func.coalesce(TripStopProgress.stop_order, RouteStop.stop_order),
            RouteStop.stop_id,
        )
        .all()
    )
    return [
        {
            "stop_id": stop.stop_id,
            "stop_name": (
                progress.stop_name if progress.stop_name is not None else stop.name
            ),
            "stop_order": (
                progress.stop_order if progress.stop_order is not None else stop.stop_order
            ),
            "stop_type": stop.stop_type,
            "scheduled_time": progress.scheduled_time,
            "arrived_at": progress.arrived_at,
            "pickup_completed_at": progress.pickup_completed_at,
            "drop_completed_at": progress.drop_completed_at,
            "is_completed": progress.is_completed,
        }
        for progress, stop in rows
    ]


def get_trip_detail(db: Session, school_id: int, trip_id: int) -> dict | None:
    """Admin detail. Returns None when the trip does not exist in this school
    (the router turns that into a 404 without leaking another school's data)."""
    row = _trip_query(db, school_id).filter(Trip.trip_id == trip_id).first()
    if row is None:
        return None
    trip, route = row
    outcome_summary = _outcome_summary_map(db, [trip_id])[trip_id]
    detail = _trip_summary_row(trip, route)
    detail["outcome_summary"] = outcome_summary
    detail.update(
        {
            "cancelled_by": trip.cancelled_by,
            "cancellation_reason": trip.cancellation_reason,
            "reopened_at": trip.reopened_at,
            "reopened_by": trip.reopened_by,
            "reopen_reason": trip.reopen_reason,
            "students": _trip_students(db, trip_id),
            "stop_progress": _trip_stop_progress(db, trip_id, trip.route_id),
        }
    )
    return detail


def list_pilot_trips(
    db: Session,
    school_id: int,
    staff_id: int | None,
    from_date=None,
    to_date=None,
) -> list[dict]:
    """Pilot history. Identity comes only from the caller's linked staff row;
    the pilot_id broadcast never filters anything, so a pilot can never list
    another pilot's trips by passing the id of a route they do not drive."""
    if staff_id is None:
        return []
    pilot = (
        db.query(Pilot)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(Pilot.staff_id == staff_id, Staff.school_id == school_id, Pilot.is_active.is_(True))
        .first()
    )
    if pilot is None:
        return []
    query = _trip_query(db, school_id).filter(Trip.pilot_id == pilot.pilot_id)
    query = _apply_date_filters(query, from_date, to_date)
    rows = query.order_by(Trip.trip_date.desc(), Trip.trip_id.desc()).all()
    return [_trip_summary_row(trip, route) for trip, route in rows]


def _trip_students_with_stop_names(db: Session, trip_id: int) -> list[dict]:
    """The trip's historical roster (already joined to Student in one query)
    plus batch-resolved stop names. No per-student or per-stop N+1."""
    students = _trip_students(db, trip_id)
    stop_names = _stop_names(
        db,
        [row.get("boarding_stop_id") for row in students]
        + [row.get("drop_stop_id") for row in students],
    )
    for row in students:
        row["boarding_stop_name"] = stop_names.get(row.get("boarding_stop_id"))
        row["drop_stop_name"] = stop_names.get(row.get("drop_stop_id"))
    return students


def get_pilot_trip_detail(
    db: Session,
    school_id: int,
    trip_id: int,
    current_user: CurrentUser,
) -> dict | None:
    """Detail of ONE of the pilot's OWN trips, roster and all.

    The same isolation as every other transport read: a trip outside the
    caller's school is 404 (does not exist here), while a same-school trip the
    pilot does not currently drive is refused by the shared authorization
    helper. Identity is derived only from the caller's linked staff record.
    """
    trip = _get_trip(db, school_id, trip_id)
    if trip is None:
        return None
    _authorize_trip(db, trip, current_user)
    route = db.query(Route).filter(Route.route_id == trip.route_id).first()
    detail = _trip_summary_row(trip, route)
    detail.update(
        {
            "cancellation_reason": trip.cancellation_reason,
            "reopened_at": trip.reopened_at,
            "reopen_reason": trip.reopen_reason,
            "students": _trip_students_with_stop_names(db, trip.trip_id),
        }
    )
    return detail


def _stop_names(db: Session, stop_ids) -> dict[int, str]:
    stop_ids = {sid for sid in stop_ids if sid is not None}
    if not stop_ids:
        return {}
    rows = db.query(RouteStop).filter(RouteStop.stop_id.in_(stop_ids)).all()
    return {stop.stop_id: stop.name for stop in rows}


def _require_parent_child(db: Session, school_id: int, parent_id: int | None, student_id: int) -> Student:
    """Every parent transport read starts here: the caller must be linked to the
    child AND the child must belong to the caller's school. Both checks are
    server-side; the frontend's child selector is never trusted."""
    if parent_id is None:
        raise AppError("User is not linked to a parent account")
    owned = (
        db.query(ParentStudent.parent_id)
        .filter(
            ParentStudent.parent_id == parent_id,
            ParentStudent.student_id == student_id,
        )
        .first()
    )
    if owned is None:
        raise ForbiddenError("You do not have access to this student's trips")
    student = (
        db.query(Student)
        .filter(Student.student_id == student_id, Student.school_id == school_id)
        .first()
    )
    if student is None:
        raise ForbiddenError("You do not have access to this student's trips")
    return student


def _route_direction_times(db: Session, route_id: int, direction: str) -> tuple[str | None, str | None]:
    """First and last scheduled stop time for one leg of a route. The values are
    the route's stored `stop_time` strings; a route without stops for this leg
    returns (None, None) so callers can render "Not recorded"."""
    rows = (
        db.query(RouteStop.stop_time)
        .filter(RouteStop.route_id == route_id, RouteStop.stop_type == direction)
        .order_by(RouteStop.stop_order, RouteStop.stop_id)
        .all()
    )
    times = [row[0] for row in rows if row[0]]
    if not times:
        return None, None
    return times[0], times[-1]


def _scheduled_time_for_child(trip_student: TripStudent) -> str | None:
    """The child's stop time snapshotted at trip creation.

    Older trips with no snapshot return None rather than silently inheriting a
    later timetable change; the recorded outcome timestamps remain authoritative.
    """
    return trip_student.scheduled_time


def list_child_completed_trips(
    db: Session,
    school_id: int,
    parent_id: int | None,
    student_id: int,
    from_date=None,
    to_date=None,
    include_active: bool = False,
) -> list[dict]:
    """Parent history. Two hard invariants: only the requested child's own
    TripStudent snapshot (parents never see siblings' boarding/drop rows), and
    only completed trips unless `include_active` is explicitly requested.

    `include_active` is opt-in so existing callers keep the completed-only
    contract; the Transport History screen opts in to show In Progress and
    Cancelled journeys that are genuinely recorded.
    """
    _require_parent_child(db, school_id, parent_id, student_id)
    query = (
        db.query(Trip, Route, TripStudent)
        .join(Route, Route.route_id == Trip.route_id)
        .join(TripStudent, TripStudent.trip_id == Trip.trip_id)
        .filter(
            Trip.school_id == school_id,
            TripStudent.student_id == student_id,
        )
    )
    if not include_active:
        query = query.filter(Trip.status == "completed")
    query = _apply_date_filters(query, from_date, to_date)
    rows = query.order_by(Trip.trip_date.desc(), Trip.trip_id.desc()).all()

    stop_ids = set()
    for trip, route, trip_student in rows:
        stop_ids.add(trip_student.boarding_stop_id)
        stop_ids.add(trip_student.drop_stop_id)
    stop_rows = (
        db.query(RouteStop).filter(RouteStop.stop_id.in_(stop_ids)).all()
        if stop_ids
        else []
    )
    names = {stop.stop_id: stop.name for stop in stop_rows}

    result = []
    for trip, route, trip_student in rows:
        row = _trip_summary_row(trip, route)
        row.update(
            {
                "boarding_status": trip_student.boarding_status,
                "boarding_at": trip_student.boarding_at,
                "boarding_stop_id": trip_student.boarding_stop_id,
                "boarding_stop_name": names.get(trip_student.boarding_stop_id),
                "drop_status": trip_student.drop_status,
                "drop_at": trip_student.drop_at,
                "drop_stop_id": trip_student.drop_stop_id,
                "drop_stop_name": names.get(trip_student.drop_stop_id),
                "scheduled_start": trip.scheduled_start,
                "scheduled_end": trip.scheduled_end,
                "scheduled_time": _scheduled_time_for_child(trip_student),
            }
        )
        result.append(row)
    return result


def get_parent_trip_detail(
    db: Session,
    school_id: int,
    parent_id: int | None,
    student_id: int,
    trip_id: int,
) -> dict | None:
    """Detail of one trip for one of the caller's own children.

    The trip must be on the child's own TripStudent roster; a trip outside the
    parent's school/child relationship returns None (the router turns that into
    a 404 without revealing another family's record). Student and school
    identity come from the database, never from the request.
    """
    student = _require_parent_child(db, school_id, parent_id, student_id)
    row = (
        db.query(Trip, Route, TripStudent)
        .join(Route, Route.route_id == Trip.route_id)
        .join(TripStudent, TripStudent.trip_id == Trip.trip_id)
        .filter(
            Trip.school_id == school_id,
            Trip.trip_id == trip_id,
            TripStudent.student_id == student_id,
        )
        .first()
    )
    if row is None:
        return None
    trip, route, trip_student = row

    stop_rows = (
        db.query(RouteStop)
        .filter(
            RouteStop.stop_id.in_(
                [
                    stop_id
                    for stop_id in (
                        trip_student.boarding_stop_id,
                        trip_student.drop_stop_id,
                    )
                    if stop_id is not None
                ]
            )
        )
        .all()
    )
    stop_names = {stop.stop_id: stop.name for stop in stop_rows}

    school = db.query(School).filter(School.school_id == school_id).first()
    school_class = (
        db.query(SchoolClass)
        .filter(SchoolClass.class_id == student.class_id)
        .first()
    )

    detail = _trip_summary_row(trip, route)
    detail.update(
        {
            "boarding_status": trip_student.boarding_status,
            "boarding_at": trip_student.boarding_at,
            "boarding_stop_id": trip_student.boarding_stop_id,
            "boarding_stop_name": stop_names.get(trip_student.boarding_stop_id),
            "drop_status": trip_student.drop_status,
            "drop_at": trip_student.drop_at,
            "drop_stop_id": trip_student.drop_stop_id,
            "drop_stop_name": stop_names.get(trip_student.drop_stop_id),
            "scheduled_start": trip.scheduled_start,
            "scheduled_end": trip.scheduled_end,
            "scheduled_time": _scheduled_time_for_child(trip_student),
            "student": {
                "student_id": student.student_id,
                "name": student.name,
                "class_name": school_class.name if school_class else None,
                "photo_url": student.photo_url,
                "admission_no": student.admission_no,
                "school_name": school.name if school else None,
            },
            "cancellation_reason": trip.cancellation_reason,
            "reopened_at": trip.reopened_at,
            "stop_progress": _trip_stop_progress(db, trip.trip_id, trip.route_id),
        }
    )
    return detail


# ============================================================================
# TRIP LIFECYCLE (WRITE) — Phase 3
# ============================================================================
#
# The trip lifecycle mirrors a real-day run (see the Trip model docstring):
#
#     scheduled ──► in_progress ──► completed
#        │              │
#        │              ▼
#        └──► cancelled ◄── (reopened/admin, returns to in_progress)
#
# Implemented centrally in `apply_transition` so routers never duplicate the
# state checks. All timestamps are server time; the client cannot supply them.
# ============================================================================

# The one authoritative transition matrix.
_LIFECYCLE_TRANSITIONS = {
    "scheduled": {"in_progress", "cancelled"},   # start / cancel a planned run
    "in_progress": {"completed", "cancelled"},   # finish / abort a live run
    "cancelled": {"in_progress"},                # reopen (admin only)
    "completed": set(),
}

# Migration matrix for the two legs of a TripStudent row. A child's boarding is
# fixed once recorded: pending -> picked / did_not_board, and nothing further.
_BOARDING_TRANSITIONS = {"pending": {"picked", "did_not_board"}}
_DROP_TRANSITIONS = {"pending": {"dropped", "drop_not_recorded"}}


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _get_trip(db: Session, school_id: int, trip_id: int) -> Trip | None:
    return (
        db.query(Trip)
        .filter(Trip.school_id == school_id, Trip.trip_id == trip_id)
        .first()
    )


def resolve_pilot(db: Session, school_id: int, staff_id: int | None) -> Pilot | None:
    """JWT linked_person_id -> Staff -> Pilot, scoped to one school and active only."""
    if staff_id is None:
        return None
    return (
        db.query(Pilot)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(
            Staff.school_id == school_id,
            Pilot.staff_id == staff_id,
            Pilot.is_active.is_(True),
            Staff.is_active.is_(True),
        )
        .first()
    )


def _authorize_trip(db: Session, trip: Trip, current_user: CurrentUser, allow_pilot: bool = True) -> None:
    """Admin may act on any in-school trip; a pilot only on a trip of their own
    currently-assigned route. Ownership checks BOTH the snapshot pilot_id (who
    was driving when the trip was created) and the live route assignment, so a
    reassigned driver cannot touch an old trip."""
    if current_user.school_id != trip.school_id:
        raise ForbiddenError("You can only access journeys belonging to your school")
    if is_school_admin(current_user.role):
        return
    if current_user.role == "pilot" and allow_pilot:
        pilot = resolve_pilot(db, trip.school_id, current_user.linked_person_id)
        if pilot is not None and trip.pilot_id == pilot.pilot_id and trip.route_id == pilot.route_id:
            return
        raise ForbiddenError("This trip is not assigned to you")
    raise ForbiddenError(f"Role '{current_user.role}' cannot operate this trip")


def create_trip(db: Session, school_id: int, current_user, data: dict) -> dict:
    """Create the day's trip for a route and snapshot its current roster.

    Snapshots are drawn from the route's own trusted records. The client does
    not supply school_id, pilot identity, driver_name or vehicle. RouteStudent
    membership at this moment becomes the historical TripStudent roster.
    """
    route_id = data["route_id"]
    trip_date = data["trip_date"]
    direction = data.get("direction", "pickup")

    if current_user.school_id != school_id:
        raise ForbiddenError("You can only create journeys for your school")
    if not is_school_admin(current_user.role) and current_user.role != "pilot":
        raise ForbiddenError(f"Role '{current_user.role}' cannot create trips")

    route = (
        db.query(Route)
        .filter(
            Route.route_id == route_id,
            Route.school_id == school_id,
            Route.is_active.is_(True),
        )
        .first()
    )
    if route is None:
        raise NotFoundError("Route not found")

    if current_user.role == "pilot":
        pilot = resolve_pilot(db, school_id, current_user.linked_person_id)
        if pilot is None or route.route_id != pilot.route_id:
            raise ForbiddenError("This route is not assigned to you")
        snapshot_pilot_id = pilot.pilot_id
    else:
        snapshot_pilot_id = route.pilot.pilot_id if route.pilot is not None else None

    duplicate = (
        db.query(Trip.trip_id)
        .filter(
            Trip.route_id == route_id,
            Trip.trip_date == trip_date,
            Trip.direction == direction,
        )
        .first()
    )
    if duplicate is not None:
        raise ConflictError("A trip already exists for this route on this day and direction")

    scheduled_start, scheduled_end = _route_direction_times(db, route_id, direction)
    trip = Trip(
        school_id=school_id,
        route_id=route_id,
        trip_date=trip_date,
        direction=direction,
        status="scheduled",
        pilot_id=snapshot_pilot_id,
        driver_name=route.driver_name,
        vehicle=route.vehicle,
        scheduled_start=scheduled_start,
        scheduled_end=scheduled_end,
    )
    db.add(trip)
    db.flush()

    # Snapshot the leg's participants and their scheduled stop time. A child
    # assigned only to the other leg is not a rider for this trip, and a later
    # route reassignment must not change who receives lifecycle alerts.
    assigned_stop_column = (
        RouteStudent.pickup_stop_id if direction == "pickup" else RouteStudent.drop_stop_id
    )
    roster = (
        db.query(RouteStudent.student_id, RouteStop.stop_id, RouteStop.stop_time)
        .join(Student, Student.student_id == RouteStudent.student_id)
        .outerjoin(
            RouteStop,
            and_(
                RouteStop.stop_id == assigned_stop_column,
                RouteStop.route_id == route_id,
                RouteStop.stop_type == direction,
            ),
        )
        .filter(RouteStudent.route_id == route_id, Student.school_id == school_id)
        .all()
    )
    for student_id, stop_id, stop_time in roster:
        db.add(TripStudent(
            trip_id=trip.trip_id,
            student_id=student_id,
            is_rider=stop_id is not None,
            scheduled_stop_id=stop_id,
            scheduled_time=stop_time,
        ))

    db.commit()
    db.refresh(trip)
    return get_trip_detail(db, school_id, trip.trip_id)


def apply_transition(
    db: Session,
    trip: Trip,
    target: str,
    actor: int,
    reason: str | None = None,
    commit: bool = True,
) -> Trip:
    """The single place a trip changes status.

    Enforces the lifecycle matrix and stamps the appropriate audit/time/reason
    fields. `actor` is the authenticated user's user_id, never client-supplied.
    Lifecycle routes pass ``commit=False`` so the status and its parent
    notifications commit together (or roll back together).
    """
    previous = trip.status
    allowed = _LIFECYCLE_TRANSITIONS.get(previous, set())
    if target not in allowed:
        raise AppError(f"Cannot move trip from '{previous}' to '{target}'")
    trip.status = target
    if target == "in_progress":
        if previous == "scheduled":
            trip.started_at = utcnow()
        else:  # reopened from cancelled
            trip.reopened_at = utcnow()
            trip.reopened_by = actor
            trip.reopen_reason = reason
    elif target == "completed":
        trip.ended_at = utcnow()
    elif target == "cancelled":
        trip.cancelled_at = utcnow()
        trip.cancelled_by = actor
        trip.cancellation_reason = reason
    if commit:
        db.commit()
        db.refresh(trip)
    return trip


def transition_trip(
    db: Session,
    school_id: int,
    trip_id: int,
    current_user: CurrentUser,
    target: str,
    reason: str | None = None,
    allow_pilot: bool = True,
    commit: bool = True,
) -> Trip:
    """Resolve, authorize and apply a status transition in one step."""
    trip = _get_trip(db, school_id, trip_id)
    if trip is None:
        raise NotFoundError("Trip not found")
    _authorize_trip(db, trip, current_user, allow_pilot=allow_pilot)
    if target == "completed":
        status_column = (
            TripStudent.boarding_status
            if trip.direction == "pickup"
            else TripStudent.drop_status
        )
        # The trip snapshot decides who must be recorded. A live route
        # assignment added or removed after creation cannot change the rule.
        pending = (
            db.query(TripStudent.student_id)
            .filter(
                TripStudent.trip_id == trip.trip_id,
                TripStudent.is_rider.is_(True),
                status_column == "pending",
            )
            .first()
        )
        if pending is not None:
            activity = "pickup" if trip.direction == "pickup" else "drop"
            raise AppError(f"Cannot complete trip while required {activity} activities are pending")
    return apply_transition(
        db, trip, target, current_user.user_id, reason=reason, commit=commit
    )


def _validate_stop_for_trip(db: Session, trip: Trip, stop_id: int, required_type: str) -> int:
    """A stop is only valid if it belongs to this trip's route AND matches the
    leg being recorded: pickup-type stops for boarding, drop-type for dropping.
    Nothing is ever derived automatically from the route's schedule."""
    stop = db.query(RouteStop).filter(RouteStop.stop_id == stop_id).first()
    if stop is None or stop.route_id != trip.route_id or stop.stop_type != required_type:
        raise AppError(f"Stop is not a valid {required_type} stop on this trip's route")
    return stop.stop_id


def _apply_boarding(ts: TripStudent, status: str) -> None:
    allowed = _BOARDING_TRANSITIONS.get(ts.boarding_status, set())
    if status not in allowed:
        raise AppError(f"Cannot set boarding status to '{status}' from '{ts.boarding_status}'")
    ts.boarding_status = status
    if status != "pending":
        ts.boarding_at = utcnow()


def _apply_drop(ts: TripStudent, status: str) -> None:
    allowed = _DROP_TRANSITIONS.get(ts.drop_status, set())
    if status not in allowed:
        raise AppError(f"Cannot set drop status to '{status}' from '{ts.drop_status}'")
    ts.drop_status = status
    if status != "pending":
        ts.drop_at = utcnow()


def update_trip_student(
    db: Session,
    school_id: int,
    trip_id: int,
    student_id: int,
    current_user: CurrentUser,
    data: dict,
) -> dict:
    """Record one student's boarding/drop outcome on an in-progress trip.

    The row is located by (trip_id, student_id) so a TripStudent row that does
    not belong to the requested trip or student cannot be reached (a student
    must be on the trip's snapshot roster first). Timestamps are server time.
    """
    trip = _get_trip(db, school_id, trip_id)
    if trip is None:
        raise NotFoundError("Trip not found")
    if current_user.role != "pilot":
        raise ForbiddenError("Only the assigned Pilot may record student activities")
    _authorize_trip(db, trip, current_user)
    if trip.status != "in_progress":
        raise AppError("Student outcomes can only be recorded while the trip is in progress")

    row = (
        db.query(TripStudent)
        .filter(TripStudent.trip_id == trip_id, TripStudent.student_id == student_id)
        .first()
    )
    if row is None:
        raise NotFoundError("Student is not on this trip")

    if data.get("boarding_status") is not None:
        _apply_boarding(row, data["boarding_status"])
    if data.get("drop_status") is not None:
        _apply_drop(row, data["drop_status"])
    if data.get("boarding_stop_id") is not None:
        row.boarding_stop_id = _validate_stop_for_trip(db, trip, data["boarding_stop_id"], "pickup")
    if data.get("drop_stop_id") is not None:
        row.drop_stop_id = _validate_stop_for_trip(db, trip, data["drop_stop_id"], "drop")

    student = db.query(Student).filter(Student.student_id == student_id).first()
    db.commit()
    db.refresh(row)
    return {
        "student_id": row.student_id,
        "student_name": student.name if student else "",
        "boarding_status": row.boarding_status,
        "boarding_at": row.boarding_at,
        "boarding_stop_id": row.boarding_stop_id,
        "drop_status": row.drop_status,
        "drop_at": row.drop_at,
        "drop_stop_id": row.drop_stop_id,
    }
