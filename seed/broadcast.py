"""Idempotent broadcast fixtures for Teresa Convent School (school_id=4).

Scope: Teresa Convent School only. Historical period 19 Dec 2025 .. 19 Dec 2026,
plus advance scheduled-draft period 20 Dec 2026 .. 19 Jan 2027.

Creates ONLY broadcasts rows with explicit created_at values via a raw SQL
INSERT. A BEFORE UPDATE trigger on broadcasts (broadcasts_set_created_at_ist)
overwrites created_at on any ORM UPDATE, so the ORM create_broadcast path
cannot preserve historical timestamps. The raw INSERT bypasses that and then
calls notify_announcement_published to generate parent notifications and
deliveries exactly as the production publish path does. No master data is
created or changed.

Advance scheduling: the system has NO scheduled_at, no pending/scheduled status,
and no scheduler. Advance broadcasts are seeded as `draft` with a title prefix
"[SCHEDULED YYYY-MM-DD]" (Approach A from the Phase 1 audit). They are visible
to creators only until someone publishes them manually.

CLI (registered in seed/run.py):
    python -m seed.run broadcast --school "Teresa convent School" --dry-run
    ALLOW_BROADCAST_SEED=true python -m seed.run broadcast --school "Teresa convent School"
    python -m seed.run broadcast --school "Teresa convent School" --verify
    ALLOW_BROADCAST_SEED=true python -m seed.run broadcast --cleanup <run_id>
"""
from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

from sqlalchemy import and_, create_engine, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.audit import set_current_actor  # noqa: E402
from common.dependencies import CurrentUser  # noqa: E402
from common.models import (  # noqa: E402
    AcademicYear,
    Broadcast,
    BroadcastAttachment,
    GradeLevel,
    Parent,
    ParentNotification,
    ParentNotificationDelivery,
    ParentStudent,
    Route,
    RouteStudent,
    School,
    SchoolClass,
    Staff,
    Student,
    TeacherClassSubject,
    User,
)
from common.parent_notifications import notify_parents_for_parent_ids
from services.communication_service.repository import (  # noqa: E402
    _notifiable_broadcast,
    _now,
    announcement_recipient_parent_ids,
    create_broadcast,
    notify_announcement_published,
)

SCHOOL_NAME = "Teresa convent School"
TARGET_SCHOOL_ID = 4
HIST_START = dt.date(2025, 12, 19)
HIST_END = dt.date(2026, 12, 19)
ADVANCE_START = dt.date(2026, 12, 20)
ADVANCE_END = dt.date(2027, 1, 19)
HIST_START_TS = dt.datetime(2025, 12, 19, 8, 0)
TARGET_TOTAL_HIST = 190
TARGET_TOTAL_ADVANCE = 20
RUN_PREFIX = "bc-"
MANIFEST_DIR = ROOT / "seed" / "manifests"

CATEGORIES = (
    "general", "academic", "events", "holidays", "transport", "administration",
)
PRIORITIES = ("normal", "important", "urgent")
STATUS_DIST = (
    ("published", 65),
    ("draft", 15),
    ("expired", 10),
    ("archived", 10),
)
SCOPE_DIST = (
    ("school", 35),
    ("class", 30),
    ("route", 20),
    ("pilot", 15),
)
ROLE_DIST = (
    ("admin", 20),
    ("subadmin", 10),
    ("staff", 15),
    ("teacher", 40),
    ("pilot", 15),
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[broadcast-seed] {msg}", flush=True)


def _require_seed_gate(url: str) -> None:
    from common.config import settings
    if (
        os.environ.get("NODE_ENV") == "production"
        or os.environ.get("ENV") == "production"
        or settings.ENV.lower() == "production"
    ):
        raise SystemExit("Refusing: environment reports production.")
    parsed = make_url(url)
    host = parsed.host or "localhost"
    if host not in {"localhost", "127.0.0.1", "::1"}:
        raise SystemExit(f"Refusing: database host {host!r} is not local.")
    if os.environ.get("ALLOW_BROADCAST_SEED") != "true":
        raise SystemExit(
            "Refusing to write. Set ALLOW_BROADCAST_SEED=true to confirm this "
            "local/development seed run."
        )


def manifest_path(run_id: str) -> Path:
    if not re.match(r"^bc-[A-Za-z0-9-]+$", run_id or ""):
        raise SystemExit(f"Invalid run_id: {run_id!r}")
    return MANIFEST_DIR / f"{run_id}.json"


def _new_run_id(school_id: int, stamp: dt.datetime) -> str:
    digest = hashlib.sha256(
        f"{school_id}:{stamp.isoformat()}:{os.getpid()}".encode()
    ).hexdigest()[:6]
    return f"bc-{stamp.strftime('%Y%m%d-%H%M%S')}-{digest}"


def _make_engine(url: str):
    parsed = make_url(url)
    if parsed.get_backend_name() == "postgresql":
        query = dict(parsed.query)
        options = query.get("options", "").strip()
        if "timezone=" not in options:
            options = f"{options} -c timezone=UTC".strip()
        query["options"] = options
        parsed = parsed.set(query=query)
    return create_engine(parsed, pool_pre_ping=True, future=True)


def _hash_int(*parts) -> int:
    raw = "|".join(str(part) for part in parts).encode()
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big")


def _shuffle_det(values: list, salt: str) -> list:
    indexed = list(enumerate(values))
    indexed.sort(key=lambda pair: _hash_int(salt, pair[0], pair[1]))
    return [value for _, value in indexed]


def _weighted_choice(options, h: int, salt: str = "choice") -> str:
    """Deterministic weighted pick. The salt is part of the hash so every
    decision slot is independent -- using h % total alone correlates draws
    (role and scope share the same modulo and would never vary together)."""
    # options is either a list of (value, weight) tuples or a flat list/tuple of values
    if options and isinstance(options[0], tuple):
        total = sum(weight for _, weight in options)
        position = _hash_int(salt, h) % total
        for value, weight in options:
            if position < weight:
                return value
            position -= weight
        return options[-1][0]
    flat = list(options)
    return flat[_hash_int(f"{salt}-flat", h) % len(flat)]


def _month_bounds(year: int, month: int) -> tuple[dt.date, dt.date]:
    first = dt.date(year, month, 1)
    last = dt.date(year, month, calendar.monthrange(year, month)[1])
    return first, last


# Message templates by category, scoped to Teresa Convent School (id=4).
MESSAGES_BY_CATEGORY: dict[str, tuple[str, ...]] = {
    "general": (
        "Reminder: school reopens tomorrow at 8:00 AM sharp. Please ensure your ward comes in full uniform.",
        "Important: Parent-Teacher Meeting scheduled for this Saturday, 9:00 AM to 12:00 PM in the auditorium.",
        "Notice: school office will remain closed on Saturday for annual stock verification.",
        "Reminder: please submit the signed consent form for the upcoming field trip by Friday.",
        "Announcement: the school library will host a book fair from 20th to 25th December.",
    ),
    "academic": (
        "Mid-term exam timetable is now published on the parent portal. Kindly download and keep a copy.",
        "Result declaration for Class 9 and 10 will be on 20th December. Report cards can be collected from class teachers.",
        "Reminder: syllabus completion review is scheduled for next week. Please ensure all pending assignments are submitted.",
        "Announcement: extra remedial classes for mathematics begin next Monday, 3:30 PM to 4:30 PM.",
        "Notice: science project submissions are due on 15th January. Late entries will not be accepted.",
    ),
    "events": (
        "Sports Day 2026 will be held on 5th January at the school ground. Parents are welcome to attend.",
        "Annual Day rehearsals begin next week. Participants should report to the auditorium after school hours.",
        "Reminder: Inter-house debate competition is on 10th January. Registration closes on 3rd January.",
        "Notice: Christmas celebration assembly on 23rd December at 10:00 AM. All students may wear festive attire.",
        "Announcement: art and craft exhibition on 8th January. Student work will be displayed in the main hall.",
    ),
    "holidays": (
        "Notice: school will be closed on 25th December for Christmas. Classes resume on 26th December.",
        "Reminder: winter vacation begins on 30th December. School reopens on 5th January 2027.",
        "Notice: school closed on 14th January for Makar Sankranti. Regular schedule resumes on 15th January.",
        "Announcement: school will remain closed on 26th January for Republic Day. Flag hoisting at 8:30 AM.",
        "Reminder: holiday on 1st January for New Year. Offices will also remain closed.",
    ),
    "transport": (
        "Notice: Route 2 (South) will run 15 minutes late tomorrow due to road work near the market.",
        "Reminder: Route 4 (West) bus schedule changes from Monday. New pickup times shared on the parent app.",
        "Announcement: Route 3 (East) driver change effective next week. New driver: Mr. Rajesh Narayan.",
        "Notice: Route 1 (North) will not operate on 31st December due to vehicle maintenance.",
        "Announcement: all route buses will have GPS tracking enabled from 10th January. Parents can track live location.",
    ),
    "administration": (
        "Reminder: second-term fee installment is due by 31st December. Please clear dues to avoid late fees.",
        "Notice: school office hours change from 2nd January: 9:00 AM to 4:00 PM, Monday to Saturday.",
        "Announcement: new admission enquiries for 2027-28 academic year open from 5th January.",
        "Reminder: updated school transport policy is now available on the website and parent portal.",
        "Notice: staff meeting on 30th December. School will close for students at 12:30 PM that day.",
    ),
}

ADVANCE_MESSAGES = (
    "[SCHEDULED 2026-12-24] Christmas holiday notice - school closed from 25th Dec to 1st Jan.",
    "[SCHEDULED 2026-12-30] Winter vacation reminder - classes resume on 5th January 2027.",
    "[SCHEDULED 2027-01-05] School reopens after winter break. Regular timetable resumes.",
    "[SCHEDULED 2027-01-10] Inter-house debate competition registration opens tomorrow.",
    "[SCHEDULED 2027-01-15] Makar Sankranti holiday - school closed.",
    "[SCHEDULED 2027-01-19] Fee installment reminder - final due date is 31st January.",
)


def _message_for(category: str, salt: str, index: int) -> str:
    pool = MESSAGES_BY_CATEGORY.get(category, MESSAGES_BY_CATEGORY["general"])
    return pool[_hash_int(salt, index) % len(pool)]


# ---------------------------------------------------------------------------
# context loading
# ---------------------------------------------------------------------------

def _load_context(db, school_name: str) -> dict:
    school = (
        db.query(School)
        .filter(School.name == school_name, School.is_active.is_(True))
        .order_by(School.school_id)
        .first()
    )
    if school is None:
        raise SystemExit(f"Active school not found: {school_name!r}")
    if school.school_id != TARGET_SCHOOL_ID:
        raise SystemExit(
            f"Refusing: {school_name!r} resolved to school_id={school.school_id}, "
            f"expected Teresa Convent school_id={TARGET_SCHOOL_ID}."
        )
    school_id = school.school_id

    # Admin user (may or may not have linked staff)
    admin_user = (
        db.query(User)
        .filter(
            User.school_id == school_id,
            User.role == "admin",
            User.is_active.is_(True),
        )
        .order_by(User.user_id)
        .first()
    )
    if admin_user is None:
        raise SystemExit("No active admin user found for Teresa Convent School.")

    # Subadmin user linked to staff
    subadmin_user = (
        db.query(User)
        .filter(
            User.school_id == school_id,
            User.role == "subadmin",
            User.linked_person_id.is_not(None),
            User.is_active.is_(True),
        )
        .order_by(User.user_id)
        .first()
    )
    if subadmin_user is None:
        raise SystemExit("No active linked subadmin user found for Teresa Convent School.")
    subadmin_staff = (
        db.query(Staff)
        .filter(
            Staff.school_id == school_id,
            Staff.staff_id == subadmin_user.linked_person_id,
            Staff.is_active.is_(True),
        )
        .first()
    )
    if subadmin_staff is None:
        raise SystemExit("Subadmin login is not linked to an active staff row.")

    def _roster(user_role: str, person_type: str, requester_type: str) -> list[dict]:
        rows = (
            db.query(Staff, User)
            .join(
                User,
                and_(
                    User.linked_person_id == Staff.staff_id,
                    User.school_id == school_id,
                    User.role == user_role,
                    User.is_active.is_(True),
                ),
            )
            .filter(
                Staff.school_id == school_id,
                Staff.is_active.is_(True),
                Staff.person_type == person_type,
            )
            .order_by(Staff.staff_id)
            .all()
        )
        seen: set[int] = set()
        roster = []
        for staff, user in rows:
            if staff.staff_id in seen:
                continue
            seen.add(staff.staff_id)
            roster.append(
                {
                    "staff_id": staff.staff_id,
                    "name": staff.name,
                    "user_id": user.user_id,
                    "username": user.username,
                    "user_role": user_role,
                    "requester_type": requester_type,
                }
            )
        return roster

    teachers = _roster("teacher", "teacher", "Teacher")
    staff_members = _roster("staff", "staff", "Staff")
    pilots = _roster("pilot", "pilot", "Pilot")

    if not teachers or not staff_members:
        raise SystemExit("Missing linked active teacher/staff roster for Teresa Convent School.")
    if not pilots:
        raise SystemExit("Missing linked active pilot roster for Teresa Convent School.")
    if admin_user.linked_person_id is None:
        admin_name = "School Admin"
    else:
        admin_staff = (
            db.query(Staff)
            .filter(Staff.staff_id == admin_user.linked_person_id, Staff.is_active.is_(True))
            .first()
        )
        admin_name = admin_staff.name if admin_staff else "School Admin"

    # Classes (all active, with teacher assignments for scope validation)
    all_classes = (
        db.query(SchoolClass)
        .filter(SchoolClass.school_id == school_id, SchoolClass.is_active.is_(True))
        .order_by(SchoolClass.class_id)
        .all()
    )
    if not all_classes:
        raise SystemExit("No active classes found for Teresa Convent School.")

    # Routes (all active)
    all_routes = (
        db.query(Route)
        .filter(Route.school_id == school_id, Route.is_active.is_(True))
        .order_by(Route.route_id)
        .all()
    )
    if not all_routes:
        raise SystemExit("No active routes found for Teresa Convent School.")

    # Active academic year
    active_year = (
        db.query(AcademicYear)
        .filter(AcademicYear.school_id == school_id, AcademicYear.is_active.is_(True))
        .order_by(AcademicYear.year_id)
        .first()
    )
    if active_year is None:
        raise SystemExit("No active academic year found for Teresa Convent School.")

    # Parent-student links for recipient targeting
    parent_links = (
        db.query(ParentStudent, Student, Parent, User)
        .join(Student, Student.student_id == ParentStudent.student_id)
        .join(Parent, Parent.parent_id == ParentStudent.parent_id)
        .join(User, User.linked_person_id == Parent.parent_id)
        .filter(
            Parent.school_id == school_id,
            Parent.is_active.is_(True),
            Student.school_id == school_id,
            Student.is_active.is_(True),
            User.role == "parent",
            User.is_active.is_(True),
        )
        .all()
    )
    parent_by_user: dict[int, tuple[Parent, User, int]] = {}
    student_classes: dict[int, int] = {}
    student_routes: dict[int, list[int]] = {}
    for ps, student, parent, user in parent_links:
        parent_by_user[user.user_id] = (parent, parent.parent_id, student.student_id)
        student_classes[student.student_id] = student.class_id

    route_students = (
        db.query(RouteStudent.student_id, RouteStudent.route_id)
        .join(Student, Student.student_id == RouteStudent.student_id)
        .filter(Student.school_id == school_id, Student.is_active.is_(True))
        .all()
    )
    for student_id, route_id in route_students:
        student_routes.setdefault(student_id, []).append(route_id)

    # Teacher class assignments for scope validation
    teacher_classes: dict[int, list[int]] = {}
    tcs_rows = (
        db.query(TeacherClassSubject.staff_id, TeacherClassSubject.class_id)
        .join(
            SchoolClass,
            and_(
                SchoolClass.class_id == TeacherClassSubject.class_id,
                SchoolClass.school_id == school_id,
            ),
        )
        .filter(TeacherClassSubject.is_active.is_(True))
        .all()
    )
    for staff_id, class_id in tcs_rows:
        teacher_classes.setdefault(staff_id, []).append(class_id)

    baseline = {
        "broadcasts": db.query(func.count(Broadcast.broadcast_id))
        .filter(Broadcast.school_id == school_id)
        .scalar()
        or 0,
        "parent_notifications": db.query(func.count(ParentNotification.notification_id))
        .filter(ParentNotification.school_id == school_id)
        .scalar()
        or 0,
        "deliveries": db.query(func.count(ParentNotificationDelivery.delivery_id))
        .join(ParentNotification, ParentNotification.notification_id == ParentNotificationDelivery.notification_id)
        .filter(ParentNotification.school_id == school_id)
        .scalar()
        or 0,
    }

    return {
        "school_id": school_id,
        "school_name": school.name,
        "admin_user": {
            "user_id": admin_user.user_id,
            "user_role": "admin",
            "role": "admin",
            "linked_person_id": admin_user.linked_person_id,
            "username": admin_user.username,
            "name": admin_name,
        },
        "subadmin_user": {
            "user_id": subadmin_user.user_id,
            "user_role": "subadmin",
            "role": "subadmin",
            "linked_person_id": subadmin_user.linked_person_id,
            "username": subadmin_user.username,
            "staff_name": subadmin_staff.name,
        },
        "teachers": teachers,
        "staff_members": staff_members,
        "pilots": pilots,
        "classes": [{"class_id": c.class_id, "name": c.name} for c in all_classes],
        "routes": [{"route_id": r.route_id, "name": r.name} for r in all_routes],
        "active_year": {
            "year_id": active_year.year_id,
            "name": active_year.name,
            "start_date": active_year.start_date,
            "end_date": active_year.end_date,
        },
        "parent_by_user": parent_by_user,
        "student_classes": student_classes,
        "student_routes": student_routes,
        "teacher_classes": teacher_classes,
        "baseline": baseline,
        "reviewer_names": {
            admin_user.user_id: admin_name,
            subadmin_user.user_id: subadmin_staff.name,
        },
    }


def _allowed_scopes(role: str) -> tuple[str, ...]:
    """Audiences a role may address (mirrors repository.ALLOWED_BROADCAST_SCOPES)."""
    if role in ("admin", "subadmin", "staff"):
        return ("school", "class", "route", "pilot")
    if role == "teacher":
        return ("school", "class")
    return ("school", "route")


def _audience_for_scope(ctx: dict, scope: str, creator: dict, h: int) -> dict:
    """Pick class_id/route_id for a broadcast based on scope and creator role."""
    result: dict = {}
    if scope == "class":
        classes = ctx["classes"]
        if creator["user_role"] == "teacher":
            allowed = ctx["teacher_classes"].get(creator["staff_id"], [])
            if not allowed:
                # Teacher with no assignments: fall back to school scope
                result["scope"] = "school"
                return result
            class_id = _shuffle_det(allowed, f"class-{creator['staff_id']}-{h}")[0]
        else:
            class_id = _shuffle_det(classes, f"class-all-{h}")[0]["class_id"]
        result["scope"] = "class"
        result["class_id"] = class_id
    elif scope == "route":
        result["scope"] = "route"
        result["route_id"] = _shuffle_det(ctx["routes"], f"route-all-{h}")[0]["route_id"]
    elif scope == "pilot":
        result["scope"] = "pilot"
    else:
        result["scope"] = "school"
    return result


def _choose_creator(ctx: dict, h: int) -> dict:
    role = _weighted_choice(ROLE_DIST, h, "role")
    if role == "admin":
        return ctx["admin_user"]
    if role == "subadmin":
        return ctx["subadmin_user"]
    if role == "staff":
        staff = _shuffle_det(ctx["staff_members"], f"staff-{h}")[0]
        return staff
    if role == "teacher":
        teacher = _shuffle_det(ctx["teachers"], f"teacher-{h}")[0]
        return teacher
    pilot = _shuffle_det(ctx["pilots"], f"pilot-{h}")[0]
    return pilot


def _historical_ts(h: int, span_days: int) -> dt.datetime:
    """Deterministic historical timestamp within the historical window."""
    offset = _hash_int("ts", h) % span_days
    hour = 8 + (_hash_int("hour", h) % 10)
    minute = _hash_int("minute", h) % 60
    second = _hash_int("second", h) % 60
    return HIST_START_TS + dt.timedelta(days=offset, hours=hour, minutes=minute, seconds=second)


def _advance_ts(h: int) -> dt.datetime:
    """Deterministic timestamp within the advance draft window."""
    span = (ADVANCE_END - ADVANCE_START).days
    offset = _hash_int("advance-ts", h) % span
    hour = 9 + (_hash_int("advance-hour", h) % 8)
    minute = _hash_int("advance-minute", h) % 60
    return dt.datetime(ADVANCE_START.year, ADVANCE_START.month, ADVANCE_START.day, hour, minute) + dt.timedelta(days=offset)


def build_plan(ctx: dict) -> list[dict]:
    """Build a deterministic plan of broadcasts across historical + advance windows."""
    plan: list[dict] = []
    span_days = (HIST_END - HIST_START).days

    # Historical broadcasts (19 Dec 2025 .. 19 Dec 2026)
    for h in range(TARGET_TOTAL_HIST):
        ts = _historical_ts(h, span_days)
        creator = _choose_creator(ctx, h)
        category = _weighted_choice(CATEGORIES, h + 1000, "category")
        priority = _weighted_choice(PRIORITIES, h + 2000, "priority")
        status = _weighted_choice(STATUS_DIST, h + 3000, "status")
        # Draw the audience only from scopes the creator's role may address
        # (repository.ALLOWED_BROADCAST_SCOPES), so no slot is wasted on a
        # role/scope mismatch and no post-hoc conversion changes the plan.
        allowed = _allowed_scopes(creator["user_role"])
        eligible = [(scope, weight) for scope, weight in SCOPE_DIST if scope in allowed]
        scope = _weighted_choice(eligible, h + 4000, "scope")
        audience = _audience_for_scope(ctx, scope, creator, h)

        plan.append({
            "slot_id": f"hist-{h:04d}",
            "period": "historical",
            "creator": creator,
            "scope": audience["scope"],
            "class_id": audience.get("class_id"),
            "route_id": audience.get("route_id"),
            "category": category,
            "priority": priority,
            "publication_status": status,
            "created_at": ts,
            "message": _message_for(category, f"hist-{h}", h),
            "acknowledgement_required": priority in ("important", "urgent") and (_hash_int("ack", h) % 3 == 0),
        })

    # Advance scheduled drafts (20 Dec 2026 .. 19 Jan 2027) — Approach A
    for h in range(TARGET_TOTAL_ADVANCE):
        ts = _advance_ts(h)
        creator = _choose_creator(ctx, h + 5000)
        category = "general"
        priority = "normal"
        status = "draft"
        allowed = _allowed_scopes(creator["user_role"])
        eligible = [(scope, weight) for scope, weight in SCOPE_DIST if scope in allowed]
        scope = _weighted_choice(eligible, h + 6000, "scope-adv")
        audience = _audience_for_scope(ctx, scope, creator, h + 6000)

        scheduled_date = ADVANCE_START + dt.timedelta(days=_hash_int("advance-date", h) % 31)
        title = f"[SCHEDULED {scheduled_date.isoformat()}] " + _message_for(category, f"adv-{h}", h)

        plan.append({
            "slot_id": f"adv-{h:04d}",
            "period": "advance",
            "creator": creator,
            "scope": audience["scope"],
            "class_id": audience.get("class_id"),
            "route_id": audience.get("route_id"),
            "category": category,
            "priority": priority,
            "publication_status": status,
            "created_at": ts,
            "message": title,
            "acknowledgement_required": False,
        })

    return plan


def _natural_key(item: dict) -> str:
    creator = item["creator"]
    date_bucket = item["created_at"].date().isoformat()
    return "|".join([
        str(creator["user_id"]),
        item["scope"],
        str(item.get("class_id") or ""),
        str(item.get("route_id") or ""),
        item["message"][:80],
        date_bucket,
    ])


def _existing_by_key(db, school_id: int) -> dict:
    rows = (
        db.query(Broadcast)
        .filter(Broadcast.school_id == school_id)
        .all()
    )
    by_key: dict[str, list] = {}
    for row in rows:
        key = _row_natural_key(row)
        if key:
            by_key.setdefault(key, []).append(row)
    return by_key


def _row_natural_key(row: Broadcast) -> str | None:
    if not row.title or not row.message:
        return None
    date_bucket = row.created_at.date().isoformat() if row.created_at else ""
    return "|".join([
        str(row.sender_user_id or ""),
        row.scope,
        str(row.class_id or ""),
        str(row.route_id or ""),
        row.title[:80],
        date_bucket,
    ])


def _sender_identity(db, ctx: dict, creator: dict) -> tuple[str, str]:
    """Resolve (role_name, sender_name) like the real router does."""
    role = creator["user_role"]
    if role == "admin":
        if creator.get("linked_person_id") is not None:
            return "Admin", ctx["admin_user"]["name"]
        return "Admin", "Admin"
    if role == "subadmin":
        return "Sub-Admin", ctx["subadmin_user"]["staff_name"]
    if role == "teacher":
        staff = next(
            (s for s in ctx["teachers"] if s["staff_id"] == creator["staff_id"]),
            None,
        )
        return "Teacher", staff["name"] if staff else "Teacher"
    if role == "staff":
        staff = next(
            (s for s in ctx["staff_members"] if s["staff_id"] == creator["staff_id"]),
            None,
        )
        return "Staff", staff["name"] if staff else "Staff"
    if role == "pilot":
        staff = next(
            (s for s in ctx["pilots"] if s["staff_id"] == creator["staff_id"]),
            None,
        )
        return "Pilot", staff["name"] if staff else "Pilot"
    return "Admin", "Admin"


def _create_one(db, ctx: dict, item: dict) -> tuple[int, list[int], list[int]]:
    """Create one broadcast with explicit created_at, and generate parent
    notifications when applicable. Returns (broadcast_id, notification_ids, delivery_ids)."""
    creator = item["creator"]
    role_name, sender_name = _sender_identity(db, ctx, creator)
    # A BEFORE UPDATE trigger on broadcasts (broadcasts_set_created_at_ist)
    # overwrites created_at with now() on any ORM UPDATE, and the ORM
    # construction path does not reliably carry created_at through
    # create_broadcast. Use a raw INSERT so created_at lands exactly.
    from sqlalchemy import text as _text

    title, _description = item["message"], item["message"]
    published_at = (
        item["created_at"] if item["publication_status"] == "published" else None
    )
    stmt = _text(
        """
        INSERT INTO broadcasts (
            school_id, class_id, route_id, scope, role_name, sender_name,
            sender_user_id, title, description, message, category, priority,
            publication_status, acknowledgement_required, created_at,
            modified_at, modified_by, published_at
        ) VALUES (
            :school_id, :class_id, :route_id, :scope, :role_name, :sender_name,
            :sender_user_id, :title, :description, :message, :category, :priority,
            :publication_status, :acknowledgement_required, :created_at,
            :modified_at, :modified_by, :published_at
        ) RETURNING broadcast_id
        """
    )
    result = db.execute(
        stmt,
        {
            "school_id": ctx["school_id"],
            "class_id": item.get("class_id"),
            "route_id": item.get("route_id"),
            "scope": item["scope"],
            "role_name": role_name,
            "sender_name": sender_name,
            "sender_user_id": creator["user_id"],
            "title": title[:500],
            "description": item["message"],
            "message": item["message"],
            "category": item["category"],
            "priority": item["priority"],
            "publication_status": item["publication_status"],
            "acknowledgement_required": item["acknowledgement_required"],
            "created_at": item["created_at"],
            "modified_at": item["created_at"],
            "modified_by": creator["user_id"],
            "published_at": published_at,
        },
    )
    broadcast_id = result.scalar_one()
    broadcast = db.query(Broadcast).filter(Broadcast.broadcast_id == broadcast_id).first()

    notification_ids: list[int] = []
    delivery_ids: list[int] = []

    # Generate parent notifications for published + important/urgent + not expired.
    if _notifiable_broadcast(broadcast):
        notes = notify_announcement_published(db, broadcast)
        for note in notes:
            notification_ids.append(note.notification_id)
            in_app_deliveries = (
                db.query(ParentNotificationDelivery)
                .filter(
                    ParentNotificationDelivery.notification_id == note.notification_id,
                    ParentNotificationDelivery.channel == "in_app",
                )
                .all()
            )
            delivery_ids.extend(delivery.delivery_id for delivery in in_app_deliveries)
            # Seed notifications are examples for the in-app UI only. Never
            # enqueue fixture notices for delivery to real parent email addresses.
            db.query(ParentNotificationDelivery).filter(
                ParentNotificationDelivery.notification_id == note.notification_id,
                ParentNotificationDelivery.channel == "email",
                ParentNotificationDelivery.status == "queued",
            ).delete(synchronize_session=False)

    return broadcast.broadcast_id, notification_ids, delivery_ids


# ---------------------------------------------------------------------------
# seed run
# ---------------------------------------------------------------------------

def run(
    dry_run: bool = False,
    school_name: str = SCHOOL_NAME,
    database_url: str | None = None,
) -> dict:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings

        url = settings.DATABASE_URL
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)

    with SessionLocal() as db:
        ctx = _load_context(db, school_name)
        school_id = ctx["school_id"]
        plan = build_plan(ctx)
        summary = _plan_summary(plan)
        existing = _existing_by_key(db, school_id)
        planned_new = []
        reused = []
        duplicates = []
        for item in plan:
            key = _natural_key(item)
            matches = existing.get(key, [])
            if not matches:
                planned_new.append(item)
                continue
            reused.append(
                {
                    "broadcast_id": matches[0].broadcast_id,
                    "slot_id": item["slot_id"],
                    "natural_key": key,
                    "status": matches[0].publication_status,
                }
            )
            for extra in matches[1:]:
                duplicates.append(
                    {
                        "broadcast_id": extra.broadcast_id,
                        "slot_id": item["slot_id"],
                        "natural_key": key,
                    }
                )

        log(f"School: {ctx['school_name']} (school_id={school_id})")
        log(
            f"Master reuse: admin={ctx['admin_user']['username']}, "
            f"subadmin={ctx['subadmin_user']['username']}, "
            f"teachers={len(ctx['teachers'])}, staff={len(ctx['staff_members'])}, "
            f"pilots={len(ctx['pilots'])}, "
            f"classes={len(ctx['classes'])}, routes={len(ctx['routes'])}"
        )
        log(
            f"Plan: total={summary['total']} historical={summary['historical']} "
            f"advance={summary['advance']} roles={summary['by_role']} "
            f"statuses={summary['by_status']} scopes={summary['by_scope']}"
        )
        log(
            f"Idempotency check: planned_new={len(planned_new)} reused={len(reused)} "
            f"duplicate_existing={len(duplicates)}"
        )
        for duplicate in duplicates[:5]:
            log(f"  duplicate existing natural key: {duplicate['broadcast_id']} {duplicate['slot_id']}")

        if dry_run:
            log("DRY RUN: nothing written.")
            return {
                "dry_run": True,
                "school_id": school_id,
                "planned": summary,
                "planned_new": len(planned_new),
                "reused_existing": len(reused),
                "duplicate_existing": len(duplicates),
            }

        _require_seed_gate(url)
        stamp = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        run_id = _new_run_id(school_id, stamp)
        manifest = {
            "run_id": run_id,
            "school_id": school_id,
            "school_name": ctx["school_name"],
            "executed_at": stamp.isoformat(timespec="seconds"),
            "date_range": {
                "historical": [HIST_START.isoformat(), HIST_END.isoformat()],
                "advance": [ADVANCE_START.isoformat(), ADVANCE_END.isoformat()],
            },
            "seed_gate": "ALLOW_BROADCAST_SEED",
            "planned": summary,
            "baseline": {
                "school4": ctx["baseline"],
            },
            "master_reused": {
                "admin_user_id": ctx["admin_user"]["user_id"],
                "subadmin_user_id": ctx["subadmin_user"]["user_id"],
                "teachers": len(ctx["teachers"]),
                "staff": len(ctx["staff_members"]),
                "pilots": len(ctx["pilots"]),
                "classes": [c["name"] for c in ctx["classes"]],
                "routes": [r["name"] for r in ctx["routes"]],
                "active_year": ctx["active_year"],
            },
            "created": {
                "broadcast_ids": [],
                "broadcast_count": 0,
                "items": [],
                "notification_ids": [],
                "notification_count": 0,
                "delivery_ids": [],
                "delivery_count": 0,
            },
            "reused_existing": reused,
            "duplicate_existing": duplicates,
            "skipped": [],
            "failed": [],
        }
        MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
        path = manifest_path(run_id)
        _write_manifest(path, manifest)

        created_items: dict[int, dict] = {}
        notification_ids_all: list[int] = []
        delivery_ids_all: list[int] = []

        def _sync_created_arrays() -> None:
            ordered_items = list(created_items.values())
            broadcast_ids = [int(entry["broadcast_id"]) for entry in ordered_items]
            manifest["created"] = {
                "broadcast_ids": broadcast_ids,
                "broadcast_count": len(broadcast_ids),
                "items": ordered_items,
                "notification_ids": sorted(set(notification_ids_all)),
                "notification_count": len(set(notification_ids_all)),
                "delivery_ids": sorted(set(delivery_ids_all)),
                "delivery_count": len(set(delivery_ids_all)),
            }

        try:
            for item in planned_new:
                created_broadcast_id = None
                snapshot = None
                try:
                    created_broadcast_id, note_ids, delivery_ids = _create_one(db, ctx, item)
                    snapshot = _item_snapshot(item, created_broadcast_id)
                    snapshot["notification_ids"] = note_ids
                    snapshot["delivery_ids"] = delivery_ids
                    created_items[created_broadcast_id] = snapshot
                    notification_ids_all.extend(note_ids)
                    delivery_ids_all.extend(delivery_ids)
                    _sync_created_arrays()
                    _write_manifest(path, manifest)
                    db.commit()
                    log(
                        f"  created broadcast_id={created_broadcast_id} "
                        f"{item['period']} {item['creator']['user_role']} "
                        f"{item['creator']['username']} {item['scope']} "
                        f"{item['publication_status']} note_ids={note_ids}"
                    )
                except BaseException as error:
                    db.rollback()
                    manifest["failed"].append(
                        {
                            "slot_id": item["slot_id"],
                            "natural_key": _natural_key(item),
                            "broadcast_id": created_broadcast_id,
                            "error": f"{type(error).__name__}: {error}",
                        }
                    )
                    if created_broadcast_id is not None and snapshot is not None:
                        created_items.setdefault(created_broadcast_id, snapshot)
                    _sync_created_arrays()
                    _write_manifest(path, manifest)
                    raise
        finally:
            set_current_actor(None)

        school4_total = (
            db.query(func.count(Broadcast.broadcast_id))
            .filter(Broadcast.school_id == school_id)
            .scalar()
            or 0
        )
        manifest["summary"] = {
            "created": len(created_items),
            "reused_existing": len(reused),
            "duplicate_existing": len(duplicates),
            "skipped": len(manifest["skipped"]),
            "failed": len(manifest["failed"]),
            "school4_broadcasts_before": ctx["baseline"]["broadcasts"],
            "school4_broadcasts_after": school4_total,
            "notifications_created": len(set(notification_ids_all)),
            "deliveries_created": len(set(delivery_ids_all)),
        }
        _sync_created_arrays()
        _write_manifest(path, manifest)

    log(
        f"Run {run_id}: created={manifest['summary']['created']}, "
        f"reused={manifest['summary']['reused_existing']}, "
        f"failed={manifest['summary']['failed']}, "
        f"school4_broadcast_total={manifest['summary']['school4_broadcasts_after']}"
    )
    log(f"Manifest: {path}")
    log(f"Summary: {json.dumps(manifest['summary'], default=str)}")
    log(f"Cleanup: ALLOW_BROADCAST_SEED=true python -m seed.run broadcast --cleanup {run_id}")
    return manifest


def _item_snapshot(item: dict, broadcast_id: int) -> dict:
    creator = item["creator"]
    return {
        "broadcast_id": broadcast_id,
        "slot_id": item["slot_id"],
        "period": item["period"],
        "natural_key": _natural_key(item),
        "creator_user_id": creator["user_id"],
        "creator_username": creator["username"],
        "creator_role": creator["user_role"],
        "creator_name": creator.get("name", creator.get("staff_name", "")),
        "scope": item["scope"],
        "class_id": item.get("class_id"),
        "route_id": item.get("route_id"),
        "category": item["category"],
        "priority": item["priority"],
        "publication_status": item["publication_status"],
        "message": item["message"],
        "acknowledgement_required": item["acknowledgement_required"],
        "created_at": item["created_at"].isoformat(timespec="seconds"),
        "notification_ids": [],
        "delivery_ids": [],
    }


def _write_manifest(path: Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2, default=str))


def _plan_summary(plan: list[dict]) -> dict:
    by_role = Counter(item["creator"]["user_role"] for item in plan)
    by_status = Counter(item["publication_status"] for item in plan)
    by_scope = Counter(item["scope"] for item in plan)
    by_period = Counter(item["period"] for item in plan)
    by_category = Counter(item["category"] for item in plan)
    by_priority = Counter(item["priority"] for item in plan)
    return {
        "total": len(plan),
        "historical": by_period.get("historical", 0),
        "advance": by_period.get("advance", 0),
        "by_role": dict(by_role),
        "by_status": dict(by_status),
        "by_scope": dict(by_scope),
        "by_category": dict(by_category),
        "by_priority": dict(by_priority),
    }


# ---------------------------------------------------------------------------
# cleanup
# ---------------------------------------------------------------------------

def cleanup(run_id: str, database_url: str | None = None) -> dict:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings

        url = settings.DATABASE_URL
    _require_seed_gate(url)
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)

    with SessionLocal() as db:
        manifest = _load_manifest(run_id)
        school_id = manifest["school_id"]
        broadcast_ids = [int(bid) for bid in manifest.get("created", {}).get("broadcast_ids", [])]

        # FK-safe delete order: deliveries -> notifications -> attachments -> broadcasts
        delivery_ids = [int(did) for did in manifest.get("created", {}).get("delivery_ids", [])]
        notification_ids = [int(nid) for nid in manifest.get("created", {}).get("notification_ids", [])]

        deleted_deliveries = 0
        deleted_notifications = 0
        deleted_attachments = 0
        deleted_broadcasts = 0

        if delivery_ids:
            deleted_deliveries = (
                db.query(ParentNotificationDelivery)
                .filter(ParentNotificationDelivery.delivery_id.in_(delivery_ids))
                .delete(synchronize_session=False)
            )
        if notification_ids:
            deleted_notifications = (
                db.query(ParentNotification)
                .filter(ParentNotification.notification_id.in_(notification_ids))
                .delete(synchronize_session=False)
            )
        if broadcast_ids:
            deleted_attachments = (
                db.query(BroadcastAttachment)
                .filter(BroadcastAttachment.broadcast_id.in_(broadcast_ids))
                .delete(synchronize_session=False)
            )
            deleted_broadcasts = (
                db.query(Broadcast)
                .filter(Broadcast.broadcast_id.in_(broadcast_ids))
                .filter(Broadcast.school_id == school_id)
                .delete(synchronize_session=False)
            )

        db.commit()

        manifest["cleaned_at"] = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
        manifest["cleanup_summary"] = {
            "deliveries_deleted": deleted_deliveries,
            "notifications_deleted": deleted_notifications,
            "attachments_deleted": deleted_attachments,
            "broadcasts_deleted": deleted_broadcasts,
        }
        path = manifest_path(run_id)
        _write_manifest(path, manifest)

    log(
        f"Cleanup {run_id}: broadcasts={deleted_broadcasts}, "
        f"notifications={deleted_notifications}, deliveries={deleted_deliveries}, "
        f"attachments={deleted_attachments}"
    )
    return manifest


def _load_manifest(run_id: str) -> dict:
    path = manifest_path(run_id)
    if not path.exists():
        raise SystemExit(f"Manifest not found: {path}")
    try:
        return json.loads(path.read_text())
    except Exception as error:
        raise SystemExit(f"Invalid manifest {path}: {error}")


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------

def verify(database_url: str | None = None, school_name: str = SCHOOL_NAME) -> bool:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings

        url = settings.DATABASE_URL
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)

    with SessionLocal() as db:
        ctx = _load_context(db, school_name)
        school_id = ctx["school_id"]
        manifest = _latest_manifest(school_id)
        created = manifest.get("created", {})
        broadcast_ids = [int(value) for value in created.get("broadcast_ids", [])]
        items_by_id = {int(item["broadcast_id"]): item for item in created.get("items", [])}
        results: list[tuple[str, bool, str]] = []

        def check(name: str, condition: bool, detail: str = "") -> None:
            results.append((name, bool(condition), detail))

        rows = (
            db.query(Broadcast)
            .filter(Broadcast.broadcast_id.in_(broadcast_ids))
            .order_by(Broadcast.broadcast_id)
            .all()
            if broadcast_ids
            else []
        )
        rows_by_id = {row.broadcast_id: row for row in rows}
        check("created broadcast rows exist", len(rows) == len(broadcast_ids), f"{len(rows)}/{len(broadcast_ids)}")
        foreign = [row.broadcast_id for row in rows if row.school_id != school_id]
        check("created broadcast rows belong to school 4", not foreign, f"{len(foreign)} foreign")

        total_school4 = (
            db.query(func.count(Broadcast.broadcast_id))
            .filter(Broadcast.school_id == school_id)
            .scalar()
            or 0
        )
        baseline_count = manifest.get("baseline", {}).get("school4", {}).get("broadcasts", 0)
        check(
            "school 4 broadcast total equals baseline + created",
            total_school4 == baseline_count + len(broadcast_ids),
            f"{total_school4} = {baseline_count} + {len(broadcast_ids)}",
        )

        status_counts = Counter(row.publication_status for row in rows)
        check(
            "all statuses in {draft, published, expired, archived}",
            all(s in ("draft", "published", "expired", "archived") for s in status_counts),
            f"{dict(status_counts)}",
        )
        scope_counts = Counter(row.scope for row in rows)
        check(
            "all scopes in {school, class, route, pilot}",
            all(s in ("school", "class", "route", "pilot") for s in scope_counts),
            f"{dict(scope_counts)}",
        )
        category_counts = Counter(row.category for row in rows)
        check(
            "all categories valid",
            all(c in CATEGORIES for c in category_counts),
            f"{dict(category_counts)}",
        )
        priority_counts = Counter(row.priority for row in rows)
        check(
            "all priorities valid",
            all(p in PRIORITIES for p in priority_counts),
            f"{dict(priority_counts)}",
        )

        # Historical rows must fall inside the historical window.
        bad_hist_dates = [
            row.broadcast_id for row in rows
            if items_by_id.get(row.broadcast_id, {}).get("period") == "historical"
            and not (HIST_START <= row.created_at.date() <= HIST_END)
        ]
        check("historical dates within 19 Dec 2025 - 19 Dec 2026", not bad_hist_dates, f"{len(bad_hist_dates)} invalid")

        # Advance rows must be drafts inside the advance window.
        bad_advance = [
            row.broadcast_id for row in rows
            if items_by_id.get(row.broadcast_id, {}).get("period") == "advance"
            and (
                row.publication_status != "draft"
                or not row.title or not row.title.startswith("[SCHEDULED ")
                or not (ADVANCE_START <= row.created_at.date() <= ADVANCE_END)
            )
        ]
        check("advance rows are drafts with [SCHEDULED] prefix in advance window", not bad_advance, f"{len(bad_advance)} invalid")

        # No broadcast should have a sender_user_id that doesn't match its creator.
        bad_sender = [
            row.broadcast_id for row in rows
            if row.sender_user_id != items_by_id.get(row.broadcast_id, {}).get("creator_user_id")
        ]
        check("sender_user_id matches creator for all rows", not bad_sender, f"{len(bad_sender)} invalid")

        # Check notifications match _notifiable_broadcast for published rows.
        notification_checks = []
        for broadcast_row in rows:
            expected_parents = set()
            if broadcast_row.scope != "pilot" and _notifiable_broadcast(broadcast_row):
                expected_parents = set(announcement_recipient_parent_ids(db, broadcast_row))
            event_key = f"broadcast:{broadcast_row.broadcast_id}:published"
            actual_parents = {
                notification.parent_id
                for notification in db.query(ParentNotification)
                .filter(
                    ParentNotification.school_id == school_id,
                    ParentNotification.source_type == "broadcast",
                    ParentNotification.source_event_key == event_key,
                )
                .all()
            }
            notification_checks.append(actual_parents == expected_parents)
        check(
            "fixture notifications match each broadcast event and audience",
            all(notification_checks),
            f"checked={len(notification_checks)} broadcasts",
        )

        print(f"\nBroadcast seed verification for {ctx['school_name']} (school_id={school_id}):")
        for name, ok, detail in results:
            flag = "PASS" if ok else "FAIL"
            print(f"  [{flag}] {name}: {detail}")
        all_pass = all(ok for _, ok, _ in results)
        print(f"\nOverall: {'ALL PASS' if all_pass else 'SOME CHECKS FAILED'}")
        return all_pass


def _latest_manifest(school_id: int | None = None) -> dict:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    candidates = []
    for path in MANIFEST_DIR.glob(f"{RUN_PREFIX}*.json"):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        if school_id is not None and data.get("school_id") != school_id:
            continue
        if data.get("cleaned_at"):
            continue
        if not data.get("created", {}).get("broadcast_ids"):
            continue
        candidates.append((data.get("executed_at", ""), str(path), data))
    if not candidates:
        raise SystemExit("No active broadcast seed manifest found.")
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]



