"""Idempotent six-month Transport trip-history fixtures for Teresa Convent School.

Scope: Teresa convent School (school_id=4), 18 June 2026 .. 18 December 2026.
Reuses existing routes, stops, vehicles, pilots and route students.  Creates
ONLY Trip / TripStudent / TripStopProgress rows, plus a scoped correction of
RouteStudent stop assignments and current-day persisted route journey updates
through the existing transport repository functions (never GPS, never invented
statuses).

CLI (registered in seed/run.py):
    python -m seed.run transport-trips --school "Teresa convent School" --dry-run
    ALLOW_TRANSPORT_SEED=true python -m seed.run transport-trips --school "Teresa convent School"
    python -m seed.run transport-trips --school "Teresa convent School" --verify
    ALLOW_TRANSPORT_SEED=true python -m seed.run transport-trips --cleanup <run_id>

Ownership is tracked in a JSON manifest under seed/manifests/ so cleanup only
removes rows (and restores master rows) owned by that run.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import random
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import bindparam, create_engine, delete, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.dependencies import CurrentUser  # noqa: E402
from common.models import (  # noqa: E402
    AcademicYear,
    Holiday,
    Pilot,
    Route,
    RouteStatusHistory,
    RouteStop,
    RouteStopProgress,
    RouteStudent,
    School,
    Staff,
    Student,
    Trip,
    TripStopProgress,
    TripStudent,
    User,
    Vehicle,
)
from services.transport_service import repository as transport_repo  # noqa: E402

SCHOOL_NAME = "Teresa convent School"
START_DATE = dt.date(2026, 6, 18)
END_DATE = dt.date(2026, 12, 18)
CANCELLATION_RATE = 0.08
RANDOM_SEED = 20260618
MANIFEST_DIR = ROOT / "seed" / "manifests"
REASON_CHOICES = (
    "Pilot unavailable",
    "Vehicle maintenance",
    "Heavy rain",
    "School event - transport suspended",
    "Driver on leave",
)
# Current-day scenarios keyed by route name and direction.
TODAY_SCENARIOS = {
    "Route 1 - North": {"pickup": "completed", "drop": "in_progress_at_stop"},
    "Route 2 - South": {"pickup": "completed", "drop": "in_progress_delayed"},
    "Route 3 - East": {"pickup": "scheduled", "drop": "cancelled"},
    "Route 4 - West": {"pickup": "scheduled", "drop": "completed"},
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[transport-seed] {msg}", flush=True)


def _require_seed_gate() -> None:
    from common.config import settings
    if (
        os.environ.get("NODE_ENV") == "production"
        or os.environ.get("ENV") == "production"
        or settings.ENV.lower() == "production"
    ):
        raise SystemExit("Refusing: environment reports production.")
    if os.environ.get("ALLOW_TRANSPORT_SEED") != "true":
        raise SystemExit(
            "Refusing to write. Set ALLOW_TRANSPORT_SEED=true to confirm this "
            "local/development seed run."
        )


def manifest_path(run_id: str) -> Path:
    if not re.match(r"^tr-[A-Za-z0-9-]+$", run_id or ""):
        raise SystemExit(f"Invalid run_id: {run_id!r}")
    return MANIFEST_DIR / f"{run_id}.json"


def _new_run_id(school_id: int, stamp: dt.datetime) -> str:
    digest = hashlib.sha256(
        f"{school_id}:{stamp.isoformat()}:{os.getpid()}".encode()
    ).hexdigest()[:6]
    return f"tr-{stamp.strftime('%Y%m%d-%H%M%S')}-{digest}"


def _hash_int(*parts) -> int:
    raw = "|".join(str(p) for p in parts).encode()
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big")


def _trip_rng(*parts) -> random.Random:
    return random.Random(_hash_int(*parts))


def _parse_stop_time(value: str, day: dt.date) -> dt.datetime:
    for fmt in ("%H:%M", "%I:%M %p", "%H:%M:%S"):
        try:
            parsed = dt.datetime.strptime(str(value).strip(), fmt).time()
            return dt.datetime.combine(day, parsed)
        except ValueError:
            continue
    raise ValueError(f"Unsupported stop_time format: {value!r}")


def _operating_days(holidays: set[dt.date]) -> list[dt.date]:
    days: list[dt.date] = []
    cursor = START_DATE
    while cursor <= END_DATE:
        if cursor.weekday() < 5 and cursor not in holidays:
            days.append(cursor)
        cursor += dt.timedelta(days=1)
    return days


def _now_local() -> dt.datetime:
    return dt.datetime.now().replace(microsecond=0)


def _local_utc_offset() -> dt.timedelta:
    """Current local wall-clock offset from UTC, without tzinfo."""
    local_now = dt.datetime.now()
    utc_now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    return local_now - utc_now


def _make_engine(url: str):
    """Engine with a UTC session timezone.

    The transport repository writes aware UTC "now" values for route journey
    events and naive UTC values for trip student updates.  Pinning the seed
    session to UTC keeps those two clocks aligned (the PostgreSQL server's
    session timezone would otherwise shift the aware ones) and matches the
    approved naive timestamp convention for the seeded rows.  The startup
    option (rather than a transactional SET) survives connection reuse.
    """
    parsed = make_url(url)
    if parsed.get_backend_name() == "postgresql":
        query = dict(parsed.query)
        options = query.get("options", "").strip()
        if "timezone=" not in options:
            options = f"{options} -c timezone=UTC".strip()
        query["options"] = options
        parsed = parsed.set(query=query)
    return create_engine(parsed, pool_pre_ping=True, future=True)


# ---------------------------------------------------------------------------
# context loading
# ---------------------------------------------------------------------------

def _load_context(engine, school_name: str) -> dict:
    SessionLocal = sessionmaker(bind=engine)
    with SessionLocal() as db:
        school = (
            db.query(School)
            .filter(School.name == school_name, School.is_active.is_(True))
            .order_by(School.school_id)
            .first()
        )
        if school is None:
            raise SystemExit(f"Active school not found: {school_name!r}")
        routes = (
            db.query(Route)
            .filter(Route.school_id == school.school_id, Route.is_active.is_(True))
            .order_by(Route.route_id)
            .all()
        )
        if not routes:
            raise SystemExit(f"No active routes found for school {school_name!r}")
        route_ids = [route.route_id for route in routes]
        stops = (
            db.query(RouteStop)
            .filter(
                RouteStop.route_id.in_(route_ids),
                RouteStop.is_active.is_(True),
            )
            .order_by(RouteStop.route_id, RouteStop.stop_type, RouteStop.stop_order, RouteStop.stop_id)
            .all()
        )
        stops_by_route: dict[int, dict[str, list[RouteStop]]] = defaultdict(lambda: {"pickup": [], "drop": []})
        for stop in stops:
            stops_by_route[stop.route_id][stop.stop_type].append(stop)

        pilot_rows = (
            db.query(Pilot, Staff)
            .join(Staff, Staff.staff_id == Pilot.staff_id)
            .filter(
                Staff.school_id == school.school_id,
                Pilot.route_id.in_(route_ids),
                Pilot.is_active.is_(True),
            )
            .all()
        )
        pilots_by_route: dict[int, dict] = {}
        for pilot, staff in pilot_rows:
            pilot_user = (
                db.query(User)
                .filter(
                    User.school_id == school.school_id,
                    User.role == "pilot",
                    User.linked_person_id == staff.staff_id,
                    User.is_active.is_(True),
                )
                .order_by(User.user_id)
                .first()
            )
            pilots_by_route[pilot.route_id] = {
                "pilot_id": pilot.pilot_id,
                "staff_id": staff.staff_id,
                "driver_name": staff.name,
                "user_id": pilot_user.user_id if pilot_user else None,
            }

        route_student_rows = (
            db.query(RouteStudent, Student)
            .join(Student, Student.student_id == RouteStudent.student_id)
            .filter(
                RouteStudent.route_id.in_(route_ids),
                Student.school_id == school.school_id,
                Student.is_active.is_(True),
            )
            .order_by(RouteStudent.route_id, RouteStudent.student_id)
            .all()
        )
        students_by_route: dict[int, list[dict]] = defaultdict(list)
        for rs, student in route_student_rows:
            students_by_route[rs.route_id].append({
                "id": rs.id,
                "route_id": rs.route_id,
                "student_id": rs.student_id,
                "student_name": student.name,
                "pickup_stop_id": rs.pickup_stop_id,
                "drop_stop_id": rs.drop_stop_id,
            })

        admin_user = (
            db.query(User)
            .filter(
                User.school_id == school.school_id,
                User.role == "admin",
                User.is_active.is_(True),
            )
            .order_by(User.user_id)
            .first()
        )
        if admin_user is None:
            raise SystemExit(f"No active admin user for school {school_name!r}")

        holidays = {
            row[0]
            for row in db.query(Holiday.holiday_date)
            .filter(
                Holiday.school_id == school.school_id,
                Holiday.holiday_date >= START_DATE,
                Holiday.holiday_date <= END_DATE,
            )
            .all()
        }
        academic_year = (
            db.query(AcademicYear)
            .filter(
                AcademicYear.school_id == school.school_id,
                AcademicYear.start_date <= START_DATE,
                AcademicYear.end_date >= END_DATE,
            )
            .order_by(AcademicYear.year_id)
            .first()
        )
        vehicles = (
            db.query(Vehicle)
            .filter(
                Vehicle.school_id == school.school_id,
                Vehicle.is_active.is_(True),
            )
            .all()
        )
        route_vehicles = {
            route.vehicle for route in routes if route.vehicle
        }
        return {
            "school_id": school.school_id,
            "school_name": school.name,
            "routes": routes,
            "route_by_name": {route.name: route for route in routes},
            "route_by_id": {route.route_id: route for route in routes},
            "route_ids": route_ids,
            "stops_by_route": stops_by_route,
            "pilots_by_route": pilots_by_route,
            "students_by_route": students_by_route,
            "admin_user_id": admin_user.user_id,
            "holidays": holidays,
            "academic_year": academic_year,
            "route_student_count": len(route_student_rows),
            "vehicle_count": len(vehicles),
            "route_vehicle_count": len(route_vehicles),
        }


# ---------------------------------------------------------------------------
# master-data stop correction + redistribution (approved decisions 2 & 3)
# ---------------------------------------------------------------------------

def _plan_student_assignments(ctx: dict) -> list[dict]:
    """Assign every route student evenly across the route's configured stops.

    Pickup and drop stops are paired by stop_order so each child has a valid
    pickup-type pickup stop and drop-type drop stop.  Records the old values so
    cleanup can restore them.
    """
    changes: list[dict] = []
    for route in ctx["routes"]:
        pickup_stops = sorted(
            ctx["stops_by_route"][route.route_id]["pickup"],
            key=lambda s: (s.stop_order, s.stop_id),
        )
        drop_stops = sorted(
            ctx["stops_by_route"][route.route_id]["drop"],
            key=lambda s: (s.stop_order, s.stop_id),
        )
        pickup_orders = [stop.stop_order for stop in pickup_stops]
        drop_orders = [stop.stop_order for stop in drop_stops]
        if (
            not pickup_stops
            or len(pickup_stops) != len(drop_stops)
            or len(set(pickup_orders)) != len(pickup_orders)
            or len(set(drop_orders)) != len(drop_orders)
            or set(pickup_orders) != set(drop_orders)
        ):
            raise SystemExit(
                f"Route {route.route_id} ({route.name}) must have matching pickup/drop stops"
            )
        drop_by_order = {s.stop_order: s for s in drop_stops}
        paired = [
            (stop, drop_by_order[stop.stop_order])
            for stop in pickup_stops
            if stop.stop_order in drop_by_order
        ]
        if not paired:
            raise SystemExit(f"Route {route.route_id} ({route.name}) has no paired stops")
        students = sorted(
            ctx["students_by_route"][route.route_id],
            key=lambda row: row["student_id"],
        )
        for index, row in enumerate(students):
            pickup_stop, drop_stop = paired[index % len(paired)]
            old_pickup = row["pickup_stop_id"]
            old_drop = row["drop_stop_id"]
            if old_pickup == pickup_stop.stop_id and old_drop == drop_stop.stop_id:
                continue
            changes.append({
                "id": row["id"],
                "route_id": row["route_id"],
                "student_id": row["student_id"],
                "old_pickup_stop_id": old_pickup,
                "old_drop_stop_id": old_drop,
                "new_pickup_stop_id": pickup_stop.stop_id,
                "new_drop_stop_id": drop_stop.stop_id,
            })
    return changes


def _target_stop_map(ctx: dict, changes: list[dict]) -> tuple[dict, dict]:
    """Return (route_id -> students with target stop ids, stop lookup map)."""
    change_by_rs = {change["id"]: change for change in changes}
    students_after: dict[int, list[dict]] = {}
    for route in ctx["routes"]:
        rows = []
        for row in sorted(
            ctx["students_by_route"][route.route_id],
            key=lambda item: item["student_id"],
        ):
            change = change_by_rs.get(row["id"])
            rows.append({
                **row,
                "pickup_stop_id": change["new_pickup_stop_id"] if change else row["pickup_stop_id"],
                "drop_stop_id": change["new_drop_stop_id"] if change else row["drop_stop_id"],
            })
        students_after[route.route_id] = rows
    stop_lookup: dict[int, RouteStop] = {}
    for groups in ctx["stops_by_route"].values():
        for stop in groups["pickup"] + groups["drop"]:
            stop_lookup[stop.stop_id] = stop
    return students_after, stop_lookup


# ---------------------------------------------------------------------------
# trip planning / row generation
# ---------------------------------------------------------------------------

def _plan_trip_specs(ctx: dict, operating_days: list[dt.date], today: dt.date) -> list[dict]:
    historical_days = [day for day in operating_days if day < today]
    today_operating = today in operating_days
    specs: list[dict] = []
    directions = ("pickup", "drop")

    keys = [
        (day, route.route_id, direction)
        for day in historical_days
        for route in ctx["routes"]
        for direction in directions
    ]
    rng = random.Random(RANDOM_SEED)
    cancel_count = round(len(keys) * CANCELLATION_RATE)
    cancel_indices = set(rng.sample(range(len(keys)), cancel_count))
    for route in ctx["routes"]:
        route_indices = [i for i, (_, rid, _) in enumerate(keys) if rid == route.route_id]
        if route_indices and not (set(route_indices) & cancel_indices):
            cancel_indices.add(route_indices[-1])

    for index, (day, route_id, direction) in enumerate(keys):
        if index in cancel_indices:
            mode = (
                "cancel_before_start"
                if _hash_int("cancel-mode", day, route_id, direction) % 100 < 40
                else "cancel_mid"
            )
            kind = mode
        else:
            kind = "completed"
        specs.append({
            "trip_date": day,
            "route_id": route_id,
            "direction": direction,
            "kind": kind,
        })

    if today_operating:
        for route in ctx["routes"]:
            scenario = TODAY_SCENARIOS.get(route.name)
            if scenario is None:
                continue
            for direction in directions:
                specs.append({
                    "trip_date": today,
                    "route_id": route.route_id,
                    "direction": direction,
                    "kind": scenario[direction],
                })
    return specs


def _stop_events(rng: random.Random, stops: list[RouteStop], day: dt.date) -> tuple[dt.datetime, list[dict], dt.datetime]:
    """Deterministic arrival/completion times for each stop of one direction."""
    base_delay = rng.choice([0, 0, 1, 2, 3])
    first_sched = _parse_stop_time(stops[0].stop_time, day)
    started_at = first_sched + dt.timedelta(minutes=base_delay)
    events = []
    prev_completed = None
    for index, stop in enumerate(stops):
        sched = _parse_stop_time(stop.stop_time, day)
        drift = base_delay + (0 if index == 0 else rng.choice([0, 1, 2]))
        arrived = sched + dt.timedelta(minutes=drift)
        if index == 0:
            arrived = max(arrived, started_at)
        else:
            arrived = max(
                arrived,
                prev_completed + dt.timedelta(minutes=rng.choice([1, 2, 2])),
            )
        completed = arrived + dt.timedelta(minutes=rng.choice([1, 2, 2, 3]))
        events.append({
            "stop": stop,
            "arrived": arrived,
            "completed": completed,
        })
        prev_completed = completed
    ended_at = prev_completed + dt.timedelta(minutes=rng.choice([1, 2, 3, 4]))
    return started_at, events, ended_at


def _student_activity_time(arrived: dt.datetime, completed: dt.datetime, position: int, total: int) -> dt.datetime:
    span_seconds = max(1, int((completed - arrived).total_seconds()))
    step = max(1, span_seconds // (total + 1))
    return arrived + dt.timedelta(seconds=min(step * (position + 1), span_seconds))


def _build_rows(ctx: dict, students_after: dict, stop_lookup: dict, specs: list[dict]) -> dict:
    trips: list[dict] = []
    trip_students: list[dict] = []
    trip_progress: list[dict] = []

    for spec in specs:
        day = spec["trip_date"]
        route_id = spec["route_id"]
        direction = spec["direction"]
        kind = spec["kind"]
        route = ctx["route_by_id"][route_id]
        pilot = ctx["pilots_by_route"].get(route_id)
        stops = sorted(
            ctx["stops_by_route"][route_id][direction],
            key=lambda s: (s.stop_order, s.stop_id),
        )
        if not stops:
            raise SystemExit(f"Route {route_id} has no {direction} stops")
        rng = _trip_rng("trip", day.isoformat(), route_id, direction)
        created_at = dt.datetime.combine(day, dt.time(5, 45)) + dt.timedelta(
            minutes=rng.randint(0, 15)
        )
        started_at, events, ended_at = _stop_events(rng, stops, day)

        status = {
            "completed": "completed",
            "cancel_mid": "cancelled",
            "cancel_before_start": "cancelled",
            "scheduled": "scheduled",
            "cancelled": "cancelled",
            "in_progress_at_stop": "in_progress",
            "in_progress_delayed": "in_progress",
        }[kind]
        trip_row = {
            "school_id": ctx["school_id"],
            "route_id": route_id,
            "trip_date": day,
            "direction": direction,
            "pilot_id": pilot["pilot_id"] if pilot else None,
            "driver_name": pilot["driver_name"] if pilot else None,
            "vehicle": route.vehicle,
            "scheduled_start": stops[0].stop_time,
            "scheduled_end": stops[-1].stop_time,
            "status": status,
            "created_at": created_at,
            "created_by": ctx["admin_user_id"],
            "modified_at": created_at,
            "modified_by": None,
            "started_at": None,
            "ended_at": None,
            "cancelled_at": None,
            "cancelled_by": None,
            "cancellation_reason": None,
            "reopened_at": None,
            "reopened_by": None,
            "reopen_reason": None,
        }
        completed_stop_indexes: list[int] = []
        if kind == "completed":
            trip_row["started_at"] = started_at
            trip_row["ended_at"] = ended_at
            trip_row["modified_at"] = ended_at
            completed_stop_indexes = list(range(len(events)))
        elif kind == "cancel_before_start":
            cancelled_at = created_at + dt.timedelta(minutes=rng.randint(5, 45))
            trip_row["cancelled_at"] = cancelled_at
            trip_row["cancelled_by"] = ctx["admin_user_id"]
            trip_row["cancellation_reason"] = rng.choice(REASON_CHOICES)
            trip_row["modified_at"] = cancelled_at
        elif kind in ("cancelled", "cancel_mid"):
            if kind == "cancelled":
                cancelled_at = created_at + dt.timedelta(minutes=rng.randint(5, 45))
                trip_row["cancelled_at"] = cancelled_at
                trip_row["cancelled_by"] = ctx["admin_user_id"]
                trip_row["cancellation_reason"] = rng.choice(REASON_CHOICES)
                trip_row["modified_at"] = cancelled_at
            else:
                prefix = rng.choice([1, 1, 2])
                completed_stop_indexes = list(range(min(prefix, len(events))))
                last_event = events[completed_stop_indexes[-1]]["completed"]
                cancelled_at = last_event + dt.timedelta(minutes=rng.randint(2, 10))
                trip_row["started_at"] = started_at
                trip_row["cancelled_at"] = cancelled_at
                trip_row["cancelled_by"] = ctx["admin_user_id"]
                trip_row["cancellation_reason"] = rng.choice(REASON_CHOICES)
                trip_row["modified_at"] = cancelled_at
        elif kind in ("in_progress_at_stop", "in_progress_delayed"):
            # Live updates below are written by the transport repository using
            # naive UTC ("utcnow()" / aware-UTC under the UTC session).  Store
            # the in-progress run's start on the same clock so the repository's
            # persisted route status update sorts after started_at and the
            # monitoring overlay/stop timeline stays chronological.
            live_started_at = started_at - _local_utc_offset()
            trip_row["started_at"] = live_started_at
            trip_row["modified_at"] = live_started_at
        elif kind == "scheduled":
            pass

        trips.append(trip_row)
        owner_key = (route_id, day, direction)

        for index in completed_stop_indexes:
            event = events[index]
            stop = event["stop"]
            is_pickup = direction == "pickup"
            trip_progress.append({
                "_owner_key": owner_key,
                "stop_id": stop.stop_id,
                "stop_name": stop.name,
                "stop_order": stop.stop_order,
                "scheduled_time": stop.stop_time,
                "arrived_at": event["arrived"],
                "pickup_completed_at": event["completed"] if is_pickup else None,
                "drop_completed_at": None if is_pickup else event["completed"],
                "is_completed": True,
                "created_at": created_at,
                "modified_at": event["completed"],
                "modified_by": None,
            })

        stop_index_by_id = {stop.stop_id: index for index, stop in enumerate(stops)}
        students = students_after[route_id]
        students_by_stop: dict[int, list[dict]] = defaultdict(list)
        for student in students:
            stop_id = student["pickup_stop_id"] if direction == "pickup" else student["drop_stop_id"]
            if stop_id is None or stop_id not in stop_index_by_id:
                raise SystemExit(
                    f"Route {route_id} student {student['student_id']} has no valid {direction} stop"
                )
            students_by_stop[stop_id].append(student)

        time_by_student: dict[int, dt.datetime] = {}
        for stop_id, group in students_by_stop.items():
            index = stop_index_by_id[stop_id]
            event = events[index]
            ordered = sorted(group, key=lambda s: s["student_id"])
            for position, student in enumerate(ordered):
                time_by_student[student["student_id"]] = _student_activity_time(
                    event["arrived"], event["completed"], position, len(ordered)
                )

        for student in students:
            stop_id = student["pickup_stop_id"] if direction == "pickup" else student["drop_stop_id"]
            stop = stop_lookup[stop_id]
            index = stop_index_by_id[stop_id]
            row = {
                "_owner_key": owner_key,
                "student_id": student["student_id"],
                "boarding_status": "pending",
                "boarding_at": None,
                "boarding_stop_id": None,
                "drop_status": "pending",
                "drop_at": None,
                "drop_stop_id": None,
                "is_rider": True,
                "scheduled_stop_id": stop_id,
                "scheduled_time": stop.stop_time,
                "created_at": created_at,
                "modified_at": created_at,
                "modified_by": None,
            }
            if index in completed_stop_indexes:
                active_time = time_by_student[student["student_id"]]
                exception = _hash_int(
                    "student-exception", day.isoformat(), route_id, direction, student["student_id"]
                ) % 100 < 2
                if direction == "pickup":
                    row["boarding_status"] = "did_not_board" if exception else "picked"
                    row["boarding_at"] = active_time
                    row["boarding_stop_id"] = stop_id
                else:
                    row["drop_status"] = "drop_not_recorded" if exception else "dropped"
                    row["drop_at"] = active_time
                    row["drop_stop_id"] = stop_id
                row["modified_at"] = active_time
            trip_students.append(row)

    return {"trips": trips, "trip_students": trip_students, "trip_progress": trip_progress}


# ---------------------------------------------------------------------------
# persistence
# ---------------------------------------------------------------------------

def _chunked(rows: list[dict], size: int = 2000):
    for start in range(0, len(rows), size):
        yield rows[start:start + size]


def _persist_built(
    engine, ctx: dict, built: dict, changes: list[dict],
    manifest_path: Path | None = None, manifest: dict | None = None,
) -> dict:
    school_id = ctx["school_id"]
    admin_user_id = ctx["admin_user_id"]
    trip_map = {
        (row["route_id"], row["trip_date"], row["direction"]): row
        for row in built["trips"]
    }
    with engine.begin() as conn:
        existing = conn.execute(
            select(Trip.trip_id, Trip.route_id, Trip.trip_date, Trip.direction).where(
                Trip.school_id == school_id,
                Trip.trip_date >= START_DATE,
                Trip.trip_date <= END_DATE,
            )
        ).all()
        existing_map = {(row.route_id, row.trip_date, row.direction): row.trip_id for row in existing}
        new_trip_keys = [key for key in trip_map if key not in existing_map]
        skipped_keys = [key for key in trip_map if key in existing_map]

        if changes:
            table = RouteStudent.__table__
            now = _now_local()
            stmt = (
                update(table)
                .where(table.c.id == bindparam("b_id"))
                .values(
                    pickup_stop_id=bindparam("b_pickup"),
                    drop_stop_id=bindparam("b_drop"),
                    modified_at=bindparam("b_mod"),
                    modified_by=bindparam("b_by"),
                )
            )
            conn.execute(stmt, [
                {
                    "b_id": change["id"],
                    "b_pickup": change["new_pickup_stop_id"],
                    "b_drop": change["new_drop_stop_id"],
                    "b_mod": now,
                    "b_by": admin_user_id,
                }
                for change in changes
            ])

        trip_rows = [trip_map[key] for key in new_trip_keys]
        if trip_rows:
            conn.execute(Trip.__table__.insert(), trip_rows)

        id_rows = conn.execute(
            select(Trip.trip_id, Trip.route_id, Trip.trip_date, Trip.direction).where(
                Trip.school_id == school_id,
                Trip.trip_date >= START_DATE,
                Trip.trip_date <= END_DATE,
            )
        ).all()
        id_map = {(row.route_id, row.trip_date, row.direction): row.trip_id for row in id_rows}
        created_key_to_id = {key: id_map[key] for key in new_trip_keys}

        ts_final = []
        for row in built["trip_students"]:
            key = row["_owner_key"]
            if key not in created_key_to_id:
                continue
            final = {k: v for k, v in row.items() if k != "_owner_key"}
            final["trip_id"] = created_key_to_id[key]
            ts_final.append(final)
        tsp_final = []
        for row in built["trip_progress"]:
            key = row["_owner_key"]
            if key not in created_key_to_id:
                continue
            final = {k: v for k, v in row.items() if k != "_owner_key"}
            final["trip_id"] = created_key_to_id[key]
            tsp_final.append(final)

        for chunk in _chunked(ts_final):
            conn.execute(TripStudent.__table__.insert(), chunk)
        for chunk in _chunked(tsp_final):
            conn.execute(TripStopProgress.__table__.insert(), chunk)

        if manifest_path is not None and manifest is not None:
            manifest["master_changes"] = {"route_students": list(changes)}
            manifest["created"] = {
                "trip_ids": sorted(created_key_to_id.values()),
                "trip_count": len(created_key_to_id),
                "trip_student_count": len(ts_final),
                "trip_stop_progress_count": len(tsp_final),
            }
            manifest_path.write_text(json.dumps(manifest, indent=2, default=str))

    return {
        "created_trip_keys": list(created_key_to_id.keys()),
        "created_trip_ids": sorted(created_key_to_id.values()),
        "skipped_trip_keys": skipped_keys,
        "trip_count": len(created_key_to_id),
        "trip_student_count": len(ts_final),
        "trip_stop_progress_count": len(tsp_final),
        "applied_changes": list(changes),
    }


# ---------------------------------------------------------------------------
# current-day persisted pilot updates via existing repository functions
# ---------------------------------------------------------------------------

def _apply_live_current_day(engine, ctx: dict, created_keys: list[tuple], today: dt.date) -> dict:
    if today not in set(_operating_days(ctx["holidays"])):
        return {"applied": False, "reason": "today is not an operating day"}
    created_set = set(created_keys)
    in_progress_routes = []
    for route_name, scenario in TODAY_SCENARIOS.items():
        route = ctx["route_by_name"].get(route_name)
        if route is None:
            continue
        for direction in ("pickup", "drop"):
            if scenario[direction].startswith("in_progress") and (route.route_id, today, direction) in created_set:
                in_progress_routes.append((route, direction, scenario[direction]))
    if not in_progress_routes:
        return {"applied": False, "reason": "no new current-day in-progress trips"}

    SessionLocal = sessionmaker(bind=engine)
    affected_route_ids = [route.route_id for route, _, _ in in_progress_routes]
    with SessionLocal() as db:
        max_history = db.query(func.coalesce(func.max(RouteStatusHistory.history_id), 0)).scalar() or 0
        max_progress = db.query(func.coalesce(func.max(RouteStopProgress.progress_id), 0)).scalar() or 0
        routes_before = []
        for route in db.query(Route).filter(Route.route_id.in_(affected_route_ids)).order_by(Route.route_id).all():
            routes_before.append({
                "route_id": route.route_id,
                "status": route.status,
                "current_stop_id": route.current_stop_id,
                "delay_reason": route.delay_reason,
                "last_status_update": route.last_status_update.isoformat() if route.last_status_update else None,
            })
        db.commit()

    for route, direction, kind in in_progress_routes:
        with SessionLocal() as db:
            pilot = ctx["pilots_by_route"].get(route.route_id)
            if pilot is None or pilot["user_id"] is None:
                raise RuntimeError(f"Route {route.route_id} has no active pilot login for live updates")
            stops = sorted(
                ctx["stops_by_route"][route.route_id][direction],
                key=lambda s: (s.stop_order, s.stop_id),
            )
            if len(stops) < 2:
                log(f"Skipping live progress for one-stop route {route.route_id}")
                continue
            trip = (
                db.query(Trip)
                .filter(
                    Trip.school_id == ctx["school_id"],
                    Trip.route_id == route.route_id,
                    Trip.trip_date == today,
                    Trip.direction == direction,
                )
                .first()
            )
            if trip is None:
                continue
            pilot_user = CurrentUser(
                user_id=pilot["user_id"],
                role="pilot",
                school_id=ctx["school_id"],
                linked_person_id=pilot["staff_id"],
            )
            admin_actor = ctx["admin_user_id"]
            transport_repo.start_route(db, ctx["school_id"], route.route_id, admin_actor, mode="running")
            db.expire_all()
            stop1, stop2 = stops[0], stops[1]
            transport_repo.mark_arrived_at_stop(
                db, ctx["school_id"], route.route_id, admin_actor, stop_id=stop1.stop_id
            )
            db.expire_all()
            if direction == "pickup":
                transport_repo.mark_pickup_completed(
                    db, ctx["school_id"], route.route_id, admin_actor, stop_id=stop1.stop_id
                )
            else:
                transport_repo.mark_drop_completed(
                    db, ctx["school_id"], route.route_id, admin_actor, stop_id=stop1.stop_id
                )
            db.expire_all()
            student_stop_col = (
                RouteStudent.pickup_stop_id if direction == "pickup" else RouteStudent.drop_stop_id
            )
            roster_stop1 = (
                db.query(Student.student_id)
                .join(RouteStudent, RouteStudent.student_id == Student.student_id)
                .filter(RouteStudent.route_id == route.route_id, student_stop_col == stop1.stop_id)
                .order_by(Student.student_id)
                .all()
            )
            for (student_id,) in roster_stop1:
                payload = (
                    {"boarding_status": "picked", "boarding_stop_id": stop1.stop_id}
                    if direction == "pickup"
                    else {"drop_status": "dropped", "drop_stop_id": stop1.stop_id}
                )
                transport_repo.update_trip_student(db, ctx["school_id"], trip.trip_id, student_id, pilot_user, payload)
            roster_stop2 = (
                db.query(Student.student_id)
                .join(RouteStudent, RouteStudent.student_id == Student.student_id)
                .filter(RouteStudent.route_id == route.route_id, student_stop_col == stop2.stop_id)
                .order_by(Student.student_id)
                .all()
            )
            if kind == "in_progress_at_stop":
                transport_repo.mark_arrived_at_stop(
                    db, ctx["school_id"], route.route_id, admin_actor, stop_id=stop2.stop_id
                )
                db.expire_all()
                for (student_id,) in roster_stop2[:2]:
                    payload = (
                        {"boarding_status": "picked", "boarding_stop_id": stop2.stop_id}
                        if direction == "pickup"
                        else {"drop_status": "dropped", "drop_stop_id": stop2.stop_id}
                    )
                    transport_repo.update_trip_student(
                        db, ctx["school_id"], trip.trip_id, student_id, pilot_user, payload
                    )
            elif kind == "in_progress_delayed":
                transport_repo.mark_delayed(
                    db, ctx["school_id"], route.route_id, admin_actor,
                    reason="Heavy traffic at Koramangala 5th Block",
                )
            db.expire_all()

    with SessionLocal() as db:
        created_history_ids = [
            row[0]
            for row in db.query(RouteStatusHistory.history_id)
            .filter(
                RouteStatusHistory.route_id.in_(affected_route_ids),
                RouteStatusHistory.history_id > max_history,
            )
            .order_by(RouteStatusHistory.history_id)
            .all()
        ]
        created_progress_ids = [
            row[0]
            for row in db.query(RouteStopProgress.progress_id)
            .filter(
                RouteStopProgress.route_id.in_(affected_route_ids),
                RouteStopProgress.progress_id > max_progress,
            )
            .order_by(RouteStopProgress.progress_id)
            .all()
        ]
        routes_after = []
        for route in db.query(Route).filter(Route.route_id.in_(affected_route_ids)).order_by(Route.route_id).all():
            routes_after.append({
                "route_id": route.route_id,
                "status": route.status,
                "current_stop_id": route.current_stop_id,
                "delay_reason": route.delay_reason,
                "last_status_update": route.last_status_update.isoformat() if route.last_status_update else None,
            })
    return {
        "applied": True,
        "routes_before": routes_before,
        "routes_after": routes_after,
        "route_status_history_ids": created_history_ids,
        "route_stop_progress_ids": created_progress_ids,
    }


# ---------------------------------------------------------------------------
# run / dry-run / manifest
# ---------------------------------------------------------------------------

def _summarize_db(session, trip_ids: list[int]) -> dict:
    if not trip_ids:
        return {}
    trips = session.query(Trip).filter(Trip.trip_id.in_(trip_ids)).all()
    status_counts = Counter(trip.status for trip in trips)
    direction_counts = Counter(trip.direction for trip in trips)
    ts_count = session.query(func.count(TripStudent.trip_student_id)).filter(
        TripStudent.trip_id.in_(trip_ids)
    ).scalar() or 0
    tsp_count = session.query(func.count(TripStopProgress.progress_id)).filter(
        TripStopProgress.trip_id.in_(trip_ids)
    ).scalar() or 0
    return {
        "trips": len(trips),
        "statuses": dict(status_counts),
        "directions": dict(direction_counts),
        "trip_students": ts_count,
        "trip_stop_progress": tsp_count,
    }


def run(dry_run: bool = False, school_name: str = SCHOOL_NAME, database_url: str | None = None) -> dict:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings
        url = settings.DATABASE_URL
    engine = _make_engine(url)
    today = dt.date.today()
    ctx = _load_context(engine, school_name)
    operating_days = _operating_days(ctx["holidays"])
    changes = _plan_student_assignments(ctx)
    specs = _plan_trip_specs(ctx, operating_days, today)
    status_plan = Counter(spec["kind"] for spec in specs)
    log(f"School: {ctx['school_name']} (school_id={ctx['school_id']})")
    log(
        f"Operating days {START_DATE}..{END_DATE}: {len(operating_days)} "
        f"(today {today}: {'operating' if today in operating_days else 'non-operating'})"
    )
    log(
        f"Master reuse: routes={len(ctx['routes'])}, "
        f"stops={sum(len(v['pickup']) + len(v['drop']) for v in ctx['stops_by_route'].values())}, "
        f"vehicles={ctx['route_vehicle_count']}/{ctx['vehicle_count']} (assigned/catalog), "
        f"pilots={len(ctx['pilots_by_route'])}, "
        f"route_students={ctx['route_student_count']}, "
        f"academic_year={ctx['academic_year'].name if ctx['academic_year'] else None}"
    )
    log(f"Planned trips={len(specs)} kinds={dict(status_plan)} route_student_changes={len(changes)}")
    planned_ts = sum(len(ctx["students_by_route"][spec["route_id"]]) for spec in specs)
    log(f"Planned trip_students={planned_ts}")

    if dry_run:
        log("DRY RUN: nothing written.")
        return {
            "dry_run": True,
            "school_id": ctx["school_id"],
            "operating_days": len(operating_days),
            "planned_trips": len(specs),
            "planned_kinds": dict(status_plan),
            "planned_master_changes": len(changes),
            "planned_trip_students": planned_ts,
        }

    _require_seed_gate()
    stamp = dt.datetime.now()
    run_id = _new_run_id(ctx["school_id"], stamp)
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    path = manifest_path(run_id)
    provisional_manifest = {
        "run_id": run_id,
        "school_id": ctx["school_id"],
        "school_name": ctx["school_name"],
        "executed_at": stamp.isoformat(timespec="seconds"),
        "created": {"trip_ids": [], "trip_count": 0},
        "master_changes": {"route_students": []},
    }
    path.write_text(json.dumps(provisional_manifest, indent=2, default=str))
    students_after, stop_lookup = _target_stop_map(ctx, changes)
    built = _build_rows(ctx, students_after, stop_lookup, specs)
    persisted = _persist_built(engine, ctx, built, changes, path, provisional_manifest)
    log(
        f"Run {run_id}: created trips={persisted['trip_count']}, "
        f"skipped existing={len(persisted['skipped_trip_keys'])}, "
        f"trip_students={persisted['trip_student_count']}, "
        f"trip_stop_progress={persisted['trip_stop_progress_count']}, "
        f"route_student updates={len(persisted['applied_changes'])}"
    )

    manifest = {
        "run_id": run_id,
        "school_id": ctx["school_id"],
        "school_name": ctx["school_name"],
        "executed_at": stamp.isoformat(timespec="seconds"),
        "date_range": [START_DATE.isoformat(), END_DATE.isoformat()],
        "operating_days": len(operating_days),
        "master_reused": {
            "routes": len(ctx["routes"]),
            "stops": sum(len(v["pickup"]) + len(v["drop"]) for v in ctx["stops_by_route"].values()),
            "route_vehicles": ctx["route_vehicle_count"],
            "vehicles": ctx["vehicle_count"],
            "pilots": len(ctx["pilots_by_route"]),
            "students": ctx["route_student_count"],
            "transport_assignments": ctx["route_student_count"],
        },
        "master_changes": {"route_students": persisted["applied_changes"]},
        "created": {
            "trip_ids": persisted["created_trip_ids"],
            "trip_count": persisted["trip_count"],
            "trip_student_count": persisted["trip_student_count"],
            "trip_stop_progress_count": persisted["trip_stop_progress_count"],
        },
        "skipped_existing_trips": [
            {"route_id": key[0], "trip_date": key[1].isoformat(), "direction": key[2]}
            for key in persisted["skipped_trip_keys"]
        ],
        "live_current_day": {"applied": False, "reason": "not started"},
    }
    path.write_text(json.dumps(manifest, indent=2, default=str))

    if persisted["created_trip_ids"]:
        manifest["live_current_day"] = _apply_live_current_day(
            engine, ctx, persisted["created_trip_keys"], today
        )
    manifest["live_current_day"]["scenario_date"] = today.isoformat()
    path.write_text(json.dumps(manifest, indent=2, default=str))

    SessionLocal = sessionmaker(bind=engine)
    with SessionLocal() as db:
        manifest["summary"] = _summarize_db(db, persisted["created_trip_ids"])
    path.write_text(json.dumps(manifest, indent=2, default=str))
    log(f"Manifest: {path}")
    log(f"Summary: {json.dumps(manifest['summary'], default=str)}")
    log(f"Cleanup: ALLOW_TRANSPORT_SEED=true python -m seed.run transport-trips --cleanup {run_id}")
    return manifest


# ---------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------

def _latest_manifest(school_id: int | None = None) -> dict:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    candidates = []
    for path in MANIFEST_DIR.glob("tr-*.json"):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        if school_id is not None and data.get("school_id") != school_id:
            continue
        if data.get("cleaned_at"):
            continue
        if not data.get("created", {}).get("trip_ids"):
            continue
        candidates.append((data.get("executed_at", ""), path, data))
    if not candidates:
        raise SystemExit("No active transport seed manifest found.")
    candidates.sort(key=lambda item: item[0])
    return candidates[-1][2]


def _live_scenario_applied(live_info: dict) -> bool:
    return bool(live_info.get("applied"))


def verify(database_url: str | None = None, school_name: str = SCHOOL_NAME) -> bool:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings
        url = settings.DATABASE_URL
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)
    ctx = _load_context(engine, school_name)
    school_id = ctx["school_id"]
    manifest = _latest_manifest(school_id)
    trip_ids = manifest["created"]["trip_ids"]
    results: list[tuple[str, bool, str]] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        results.append((name, bool(condition), detail))

    with SessionLocal() as db:
        trips = db.query(Trip).filter(Trip.trip_id.in_(trip_ids)).all() if trip_ids else []
        check("created trips exist", len(trips) == len(trip_ids), f"{len(trips)}/{len(trip_ids)}")
        dup = db.execute(
            select(Trip.route_id, Trip.trip_date, Trip.direction, func.count())
            .where(Trip.school_id == school_id)
            .group_by(Trip.route_id, Trip.trip_date, Trip.direction)
            .having(func.count() > 1)
        ).all()
        check("no duplicate (route,date,direction)", not dup, f"{len(dup)} duplicates")
        bad_days = [t for t in trips if t.trip_date.weekday() >= 5 or t.trip_date in ctx["holidays"]]
        check("no weekend/holiday trips", not bad_days, f"{len(bad_days)} bad")
        out_of_range = [t for t in trips if not (START_DATE <= t.trip_date <= END_DATE)]
        check("trips inside approved range", not out_of_range, f"{len(out_of_range)} outside")

        status_counts = Counter(t.status for t in trips)
        direction_counts = Counter(t.direction for t in trips)
        expected_summary = manifest.get("summary", {})
        check("status counts match manifest", dict(status_counts) == expected_summary.get("statuses", {}),
              f"{dict(status_counts)} vs {expected_summary.get('statuses', {})}")
        check("direction counts match manifest", dict(direction_counts) == expected_summary.get("directions", {}),
              f"{dict(direction_counts)}")

        now = _now_local()
        ts_by_trip: dict[int, list[TripStudent]] = defaultdict(list)
        tsp_by_trip: dict[int, list[TripStopProgress]] = defaultdict(list)
        if trip_ids:
            for row in db.query(TripStudent).filter(TripStudent.trip_id.in_(trip_ids)).all():
                ts_by_trip[row.trip_id].append(row)
            for row in db.query(TripStopProgress).filter(TripStopProgress.trip_id.in_(trip_ids)).all():
                tsp_by_trip[row.trip_id].append(row)

        future = []
        chrono_bad = []
        activity_bad = []
        progress_bad = []
        stop_meta_bad = []
        for trip in trips:
            student_rows = ts_by_trip.get(trip.trip_id, [])
            progress_rows = tsp_by_trip.get(trip.trip_id, [])
            stops = sorted(
                ctx["stops_by_route"][trip.route_id][trip.direction],
                key=lambda s: (s.stop_order, s.stop_id),
            )
            stop_by_id = {stop.stop_id: stop for stop in stops}
            timestamps = [
                trip.created_at, trip.started_at, trip.ended_at, trip.cancelled_at,
                trip.reopened_at, trip.modified_at,
            ]
            timestamps += [r.boarding_at for r in student_rows]
            timestamps += [r.drop_at for r in student_rows]
            timestamps += [r.arrived_at for r in progress_rows]
            timestamps += [r.pickup_completed_at for r in progress_rows]
            timestamps += [r.drop_completed_at for r in progress_rows]
            for ts in timestamps:
                if ts is not None and ts > now + dt.timedelta(minutes=1):
                    future.append((trip.trip_id, ts))
                    break
            for ts in timestamps:
                if ts is not None and ts.date() != trip.trip_date:
                    chrono_bad.append((trip.trip_id, "timestamp date mismatch", ts))
                    break

            if trip.created_at and trip.started_at and trip.created_at > trip.started_at:
                chrono_bad.append((trip.trip_id, "created after start"))
            if trip.started_at and trip.ended_at and trip.started_at > trip.ended_at:
                chrono_bad.append((trip.trip_id, "start after end"))
            if trip.status == "completed":
                if trip.ended_at is None:
                    chrono_bad.append((trip.trip_id, "completed without ended_at"))
                active_pending = [
                    r for r in student_rows
                    if r.is_rider and (
                        (trip.direction == "pickup" and r.boarding_status == "pending")
                        or (trip.direction == "drop" and r.drop_status == "pending")
                    )
                ]
                if active_pending:
                    activity_bad.append((trip.trip_id, "completed with pending active riders", len(active_pending)))
                if len(progress_rows) != len(stops) or not all(r.is_completed for r in progress_rows):
                    progress_bad.append((trip.trip_id, "completed trip missing/incomplete progress"))
            elif trip.status == "cancelled":
                if trip.ended_at is not None:
                    chrono_bad.append((trip.trip_id, "cancelled with ended_at"))
                if trip.cancelled_at is None or not (trip.cancellation_reason or "").strip():
                    chrono_bad.append((trip.trip_id, "cancelled missing metadata"))
                if trip.started_at and trip.cancelled_at and trip.cancelled_at < trip.started_at:
                    chrono_bad.append((trip.trip_id, "cancelled before started"))
            elif trip.status == "scheduled":
                if trip.started_at is not None or trip.ended_at is not None:
                    chrono_bad.append((trip.trip_id, "scheduled with lifecycle timestamps"))
            elif trip.status == "in_progress":
                if trip.started_at is None or trip.ended_at is not None:
                    chrono_bad.append((trip.trip_id, "in_progress invalid timestamps"))

            for row in student_rows:
                active_stop = row.boarding_stop_id if trip.direction == "pickup" else row.drop_stop_id
                active_time = row.boarding_at if trip.direction == "pickup" else row.drop_at
                active_status = row.boarding_status if trip.direction == "pickup" else row.drop_status
                if active_status != "pending":
                    if active_stop is None or active_stop not in stop_by_id or active_time is None:
                        activity_bad.append((trip.trip_id, row.student_id, "non-pending without valid stop/time"))
                    if active_time and (active_time.date() != trip.trip_date or active_time < trip.created_at):
                        chrono_bad.append((trip.trip_id, row.student_id, "activity time out of range"))
                    if trip.started_at and active_time and active_time < trip.started_at:
                        chrono_bad.append((trip.trip_id, row.student_id, "activity before trip start"))
                    if trip.ended_at and active_time and active_time > trip.ended_at:
                        chrono_bad.append((trip.trip_id, row.student_id, "activity after ended_at"))
                if row.scheduled_stop_id not in stop_by_id:
                    stop_meta_bad.append((trip.trip_id, row.student_id, "scheduled stop invalid"))
                else:
                    if row.scheduled_time != stop_by_id[row.scheduled_stop_id].stop_time:
                        stop_meta_bad.append((trip.trip_id, row.student_id, "scheduled time mismatch"))
                if active_status != "pending" and active_stop in stop_by_id:
                    expected_type = "pickup" if trip.direction == "pickup" else "drop"
                    if stop_by_id[active_stop].stop_type != expected_type:
                        activity_bad.append((trip.trip_id, row.student_id, "activity stop wrong type"))

            for row in progress_rows:
                if row.stop_id not in stop_by_id:
                    stop_meta_bad.append((trip.trip_id, row.stop_id, "progress stop invalid"))
                    continue
                stop = stop_by_id[row.stop_id]
                expected_completed = row.pickup_completed_at if trip.direction == "pickup" else row.drop_completed_at
                other_leg = row.drop_completed_at if trip.direction == "pickup" else row.pickup_completed_at
                if other_leg is not None:
                    progress_bad.append((trip.trip_id, row.stop_id, "other leg completion set"))
                if row.arrived_at is None:
                    progress_bad.append((trip.trip_id, row.stop_id, "arrival missing"))
                must_be_complete = row.is_completed or trip.status == "completed"
                if must_be_complete and expected_completed is None:
                    progress_bad.append((trip.trip_id, row.stop_id, "completion missing"))
                elif expected_completed is not None:
                    if row.arrived_at is None or row.arrived_at > expected_completed:
                        progress_bad.append((trip.trip_id, row.stop_id, "arrival/completion invalid"))
                    if not row.is_completed:
                        progress_bad.append((trip.trip_id, row.stop_id, "completion not marked complete"))
                if trip.started_at and row.arrived_at and row.arrived_at < trip.started_at:
                    progress_bad.append((trip.trip_id, row.stop_id, "stop arrival before trip start"))
                if trip.started_at and expected_completed and expected_completed < trip.started_at:
                    progress_bad.append((trip.trip_id, row.stop_id, "stop completion before trip start"))
                if row.scheduled_time != stop.stop_time or row.stop_name != stop.name or row.stop_order != stop.stop_order:
                    stop_meta_bad.append((trip.trip_id, row.stop_id, "progress snapshot mismatch"))
                if trip.ended_at and expected_completed and expected_completed > trip.ended_at:
                    progress_bad.append((trip.trip_id, row.stop_id, "stop completion after trip end"))

        check("no future timestamps", not future, f"{len(future)} future")
        check("chronology valid", not chrono_bad, f"{len(chrono_bad)} issues: {chrono_bad[:3]}")
        check("student activity valid", not activity_bad, f"{len(activity_bad)} issues: {activity_bad[:3]}")
        check("stop progress valid", not progress_bad, f"{len(progress_bad)} issues: {progress_bad[:3]}")
        check("stop snapshot metadata valid", not stop_meta_bad, f"{len(stop_meta_bad)} issues: {stop_meta_bad[:3]}")

        bad_students = db.query(TripStudent).join(Student, Student.student_id == TripStudent.student_id).filter(
            TripStudent.trip_id.in_(trip_ids), Student.school_id != school_id
        ).count() if trip_ids else 0
        check("all trip students in school", bad_students == 0, f"{bad_students} foreign")
        no_route = 0
        for trip in trips:
            route_student_ids = {
                row[0] for row in db.query(RouteStudent.student_id).filter(RouteStudent.route_id == trip.route_id).all()
            }
            for row in ts_by_trip.get(trip.trip_id, []):
                if row.student_id not in route_student_ids:
                    no_route += 1
        check("every trip student assigned to that route", no_route == 0, f"{no_route} unassigned")

        stop_lookup_all = {}
        for groups in ctx["stops_by_route"].values():
            for stop in groups["pickup"] + groups["drop"]:
                stop_lookup_all[stop.stop_id] = stop
        bad_assign = 0
        for rs in db.query(RouteStudent).filter(RouteStudent.route_id.in_(ctx["route_ids"])).all():
            p = stop_lookup_all.get(rs.pickup_stop_id)
            d = stop_lookup_all.get(rs.drop_stop_id)
            if p is None or p.stop_type != "pickup" or p.route_id != rs.route_id:
                bad_assign += 1
            if d is None or d.stop_type != "drop" or d.route_id != rs.route_id:
                bad_assign += 1
        check("route_students pickup/drop stop types valid", bad_assign == 0, f"{bad_assign} invalid")

        live_info = manifest.get("live_current_day", {})
        today_is_seeded = _live_scenario_applied(live_info)
        today = dt.date.fromisoformat(live_info["scenario_date"]) if live_info.get("scenario_date") else dt.date.today()
        monitoring = transport_repo.list_vehicle_monitoring(db, school_id, today)
        check("monitoring returns 8 current-day journeys", not today_is_seeded or len(monitoring) == 8, f"{len(monitoring)}")
        status_list = sorted(row["status"] for row in monitoring)
        check(
            "monitoring covers persisted statuses",
            not today_is_seeded or {"completed", "scheduled", "cancelled", "delayed", "at_stop"}.issubset(set(status_list)),
            f"{status_list}",
        )
        actual_monitoring = {
            (row["route_name"], row["direction"]): row["status"] for row in monitoring
        }
        expected_monitoring = {
            ("Route 1 - North", "pickup"): "completed",
            ("Route 1 - North", "drop"): "at_stop",
            ("Route 2 - South", "pickup"): "completed",
            ("Route 2 - South", "drop"): "delayed",
            ("Route 3 - East", "pickup"): "scheduled",
            ("Route 3 - East", "drop"): "cancelled",
            ("Route 4 - West", "pickup"): "scheduled",
            ("Route 4 - West", "drop"): "completed",
        }
        check("monitoring matches today's scenarios", not today_is_seeded or actual_monitoring == expected_monitoring,
              f"{actual_monitoring}")
        live_rows = {
            (row["route_name"], row["direction"]): row for row in monitoring
        }
        route1_drop = live_rows.get(("Route 1 - North", "drop"), {})
        check(
            "at-stop journey reports partial stop progress",
            not today_is_seeded or (route1_drop.get("completed_stops") == 1
            and route1_drop.get("current_stop") == "Sector 14 Market"
            and route1_drop.get("total_students") == 45
            and route1_drop.get("dropped_count") == 17),
            f"completed={route1_drop.get('completed_stops')} current={route1_drop.get('current_stop')} "
            f"dropped={route1_drop.get('dropped_count')}/{route1_drop.get('total_students')}",
        )
        route2_drop = live_rows.get(("Route 2 - South", "drop"), {})
        check(
            "delayed journey reports delay reason and stop progress",
            not today_is_seeded or (route2_drop.get("completed_stops") == 1
            and route2_drop.get("current_stop") == "Koramangala 5th Block"
            and route2_drop.get("total_students") == 30
            and route2_drop.get("dropped_count") == 10),
            f"completed={route2_drop.get('completed_stops')} current={route2_drop.get('current_stop')} "
            f"dropped={route2_drop.get('dropped_count')}/{route2_drop.get('total_students')}",
        )
        page = transport_repo.list_admin_trip_history_page(
            db, school_id, None, None, None, None, START_DATE, END_DATE, None, None,
            1, 20, "date", "desc",
        )
        check("trip history paginated total matches", page["total"] == len(trip_ids),
              f"{page['total']} vs {len(trip_ids)}")
        check("trip history summary completed matches",
              page["summary"]["completed"] == status_counts.get("completed", 0),
              f"{page['summary']['completed']} vs {status_counts.get('completed', 0)}")
        check("trip history summary cancelled matches",
              page["summary"]["cancelled"] == status_counts.get("cancelled", 0),
              f"{page['summary']['cancelled']} vs {status_counts.get('cancelled', 0)}")
        check("trip history pickup/drop split matches",
              page["summary"]["pickup"] == direction_counts.get("pickup", 0)
              and page["summary"]["drop"] == direction_counts.get("drop", 0),
              f"{page['summary']}")
        detail = transport_repo.get_trip_detail(db, school_id, trip_ids[0]) if trip_ids else None
        check("trip detail loads with roster/progress", bool(detail and detail.get("students") and detail.get("stop_progress")))

        other = transport_repo.list_vehicle_monitoring(db, 1, today)
        check("cross-school monitoring isolated",
              all(row["route_id"] not in set(ctx["route_ids"]) for row in other),
              f"{len(other)} rows for school 1")

    width = max(len(name) for name, _, _ in results)
    failed = 0
    for name, ok, detail in results:
        if not ok:
            failed += 1
        print(f"  [{'PASS' if ok else 'FAIL'}] {name:<{width}} {detail}")
    print(f"Transport verify: {len(results) - failed}/{len(results)} passed; manifest={manifest['run_id']}")
    if failed:
        raise SystemExit(1)
    return True


# ---------------------------------------------------------------------------
# cleanup (scoped to one run manifest)
# ---------------------------------------------------------------------------

def cleanup(run_id: str, database_url: str | None = None) -> dict:
    _require_seed_gate()
    path = manifest_path(run_id)
    if not path.exists():
        raise SystemExit(f"Manifest not found for run_id={run_id}: {path}")
    manifest = json.loads(path.read_text())
    if manifest.get("cleaned_at"):
        raise SystemExit(
            f"Run {run_id} was already cleaned at {manifest['cleaned_at']}; nothing to do."
        )
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings
        url = settings.DATABASE_URL
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)
    school_id = manifest["school_id"]
    trip_ids = manifest.get("created", {}).get("trip_ids", [])
    summary = {"run_id": run_id, "deleted": {}, "restored": {}, "warnings": []}

    with SessionLocal() as db:
        school = db.query(School).filter(School.school_id == school_id).first()
        if school is None:
            raise SystemExit(f"School {school_id} not found; aborting cleanup.")
        log(f"Cleaning run {run_id} for {school.name!r} (school_id={school_id})")
        if trip_ids:
            foreign = db.query(Trip.trip_id).filter(
                Trip.trip_id.in_(trip_ids), Trip.school_id != school_id
            ).count()
            if foreign:
                raise SystemExit("Manifest contains trip ids from another school; aborting.")
        db.commit()

    live = manifest.get("live_current_day", {})
    with engine.begin() as conn:
        history_ids = live.get("route_status_history_ids") or []
        progress_ids = live.get("route_stop_progress_ids") or []
        if history_ids:
            res = conn.execute(delete(RouteStatusHistory.__table__).where(RouteStatusHistory.history_id.in_(history_ids)))
            summary["deleted"]["route_status_history"] = res.rowcount
        if progress_ids:
            res = conn.execute(delete(RouteStopProgress.__table__).where(RouteStopProgress.progress_id.in_(progress_ids)))
            summary["deleted"]["route_stop_progress"] = res.rowcount

        before_by_route = {row["route_id"]: row for row in (live.get("routes_before") or [])}
        for row in live.get("routes_after") or []:
            route_id = row["route_id"]
            current = conn.execute(
                select(Route.__table__).where(Route.route_id == route_id)
            ).mappings().first()
            if current is None:
                continue
            matches = (
                current["status"] == row["status"]
                and current["current_stop_id"] == row["current_stop_id"]
                and current["delay_reason"] == row["delay_reason"]
                and current["last_status_update"]
                == (dt.datetime.fromisoformat(row["last_status_update"]) if row.get("last_status_update") else None)
            )
            if not matches:
                summary["warnings"].append(f"route {route_id} changed after seed; left as-is")
                continue
            before = before_by_route[route_id]
            last_update = dt.datetime.fromisoformat(before["last_status_update"]) if before.get("last_status_update") else None
            restore_result = conn.execute(
                update(Route.__table__)
                .where(
                    Route.route_id == route_id,
                    Route.status == current["status"],
                    Route.current_stop_id == current["current_stop_id"],
                    Route.delay_reason == current["delay_reason"],
                    Route.last_status_update == current["last_status_update"],
                )
                .values(
                    status=before["status"],
                    current_stop_id=before["current_stop_id"],
                    delay_reason=before["delay_reason"],
                    last_status_update=last_update,
                    modified_at=_now_local(),
                )
            )
            if restore_result.rowcount != 1:
                summary["warnings"].append(f"route {route_id} changed during cleanup; left as-is")
                continue
            summary["restored"]["routes"] = summary["restored"].get("routes", 0) + 1

        if trip_ids:
            res = conn.execute(
                delete(Trip.__table__).where(
                    Trip.trip_id.in_(trip_ids), Trip.school_id == school_id
                )
            )
            summary["deleted"]["trips"] = res.rowcount

        restored_rs = 0
        for change in manifest.get("master_changes", {}).get("route_students", []):
            res = conn.execute(
                update(RouteStudent.__table__)
                .where(
                    RouteStudent.id == change["id"],
                    RouteStudent.pickup_stop_id == change["new_pickup_stop_id"],
                    RouteStudent.drop_stop_id == change["new_drop_stop_id"],
                )
                .values(
                    pickup_stop_id=change["old_pickup_stop_id"],
                    drop_stop_id=change["old_drop_stop_id"],
                    modified_at=_now_local(),
                )
            )
            restored_rs += res.rowcount
        summary["restored"]["route_students"] = restored_rs

    summary["cleaned_at"] = _now_local().isoformat(timespec="seconds")
    manifest["cleaned_at"] = summary["cleaned_at"]
    manifest["cleanup_summary"] = summary
    path.write_text(json.dumps(manifest, indent=2, default=str))
    log(f"Cleanup summary: {json.dumps(summary, default=str)}")
    return summary
