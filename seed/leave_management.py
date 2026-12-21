"""Idempotent six-month leave-management fixtures for Teresa Convent School.

Scope: Teresa convent School (school_id=4), 19 June 2026 .. 19 December 2026.
Creates ONLY leave_requests rows (60 staff: 42 Teacher + 18 Staff; 120 Student)
through the real leave service workflow (`POST /leave`, `PATCH /leave/{id}/
approve|reject` handlers and repository functions), preserving staff_id /
student_id binding, audit actors, review remarks and parent notifications.
No master data (users, staff, students, parents, classes, enrollments,
holidays, leave types) and no attendance rows are created or changed.
Unsupported features are intentionally excluded: no Pilot rows, no Cancelled
status, no half-day rows, no balance/entitlement rows, no academic-year/class
snapshot on leave, and no leave-type master rows.

CLI (registered in seed/run.py):
    python -m seed.run leave-management --school "Teresa convent School" --dry-run
    ALLOW_LEAVE_SEED=true python -m seed.run leave-management --school "Teresa convent School"
    python -m seed.run leave-management --school "Teresa convent School" --verify
    ALLOW_LEAVE_SEED=true python -m seed.run leave-management --cleanup <run_id>

After each request is created (and reviewed, where applicable) through the real
workflow, its created_at / modified_at timestamps are aligned on the manifest-
owned leave row only so the six-month application/review chronology is
realistic.  Ownership is tracked in a JSON manifest under seed/manifests/ so
cleanup removes only that run's rows and their parent-notification dependents
in FK-safe order.
"""
from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import importlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import and_, create_engine, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.audit import set_current_actor  # noqa: E402
from common.authz import role_allowed  # noqa: E402
from common.dependencies import CurrentUser  # noqa: E402
from common.models import (  # noqa: E402
    Attendance,
    Holiday,
    LeaveRequest,
    Parent,
    ParentNotification,
    ParentNotificationDelivery,
    ParentStudent,
    School,
    SchoolClass,
    Staff,
    StaffAttendance,
    Student,
    User,
)

SCHOOL_NAME = "Teresa convent School"
TARGET_SCHOOL_ID = 4
START_DATE = dt.date(2026, 6, 19)
END_DATE = dt.date(2026, 12, 19)
START_TS = dt.datetime(2026, 6, 19, 0, 0)
MAX_APPLIED_TS = dt.datetime(2026, 12, 18, 12, 0)
MAX_REVIEW_TS = dt.datetime(2026, 12, 18, 17, 0)
TARGET_STAFF = 60
TARGET_STUDENT = 120
TARGET_TOTAL = 180
STUDENTS_PER_CLASS = 8
MANIFEST_DIR = ROOT / "seed" / "manifests"
RUN_PREFIX = "lv-"

MONTHS = (
    "2026-06",
    "2026-07",
    "2026-08",
    "2026-09",
    "2026-10",
    "2026-11",
    "2026-12",
)
STAFF_MONTHLY_COUNTS = {
    "2026-06": 6,
    "2026-07": 10,
    "2026-08": 11,
    "2026-09": 10,
    "2026-10": 9,
    "2026-11": 8,
    "2026-12": 6,
}
STUDENT_MONTHLY_COUNTS = {
    "2026-06": 12,
    "2026-07": 20,
    "2026-08": 22,
    "2026-09": 20,
    "2026-10": 18,
    "2026-11": 16,
    "2026-12": 12,
}
STAFF_TEACHER_MONTHLY = {
    "2026-06": 4,
    "2026-07": 7,
    "2026-08": 8,
    "2026-09": 7,
    "2026-10": 6,
    "2026-11": 6,
    "2026-12": 4,
}
STAFF_MEMBER_MONTHLY = {
    "2026-06": 2,
    "2026-07": 3,
    "2026-08": 3,
    "2026-09": 3,
    "2026-10": 3,
    "2026-11": 2,
    "2026-12": 2,
}
STAFF_STATUS_MONTHLY = {
    "2026-06": {"Approved": 5, "Rejected": 1, "Pending": 0},
    "2026-07": {"Approved": 8, "Rejected": 2, "Pending": 0},
    "2026-08": {"Approved": 8, "Rejected": 3, "Pending": 0},
    "2026-09": {"Approved": 8, "Rejected": 2, "Pending": 0},
    "2026-10": {"Approved": 4, "Rejected": 2, "Pending": 3},
    "2026-11": {"Approved": 2, "Rejected": 1, "Pending": 5},
    "2026-12": {"Approved": 1, "Rejected": 1, "Pending": 4},
}
STUDENT_STATUS_MONTHLY = {
    "2026-06": {"Approved": 10, "Rejected": 2, "Pending": 0},
    "2026-07": {"Approved": 16, "Rejected": 4, "Pending": 0},
    "2026-08": {"Approved": 17, "Rejected": 5, "Pending": 0},
    "2026-09": {"Approved": 16, "Rejected": 4, "Pending": 0},
    "2026-10": {"Approved": 9, "Rejected": 3, "Pending": 6},
    "2026-11": {"Approved": 3, "Rejected": 3, "Pending": 10},
    "2026-12": {"Approved": 1, "Rejected": 3, "Pending": 8},
}
EXPECTED_STAFF_STATUS = {"Approved": 36, "Rejected": 12, "Pending": 12}
EXPECTED_STUDENT_STATUS = {"Approved": 72, "Rejected": 24, "Pending": 24}
EXPECTED_OVERALL_STATUS = {"Approved": 108, "Rejected": 36, "Pending": 36}
EXPECTED_ROLE_COUNTS = {
    "Teacher": 42,
    "Staff": 18,
    "Student": 120,
}

LEAVE_TYPE_WEIGHTS = {
    "student": (
        ("Sick Leave", 30),
        ("Casual Leave", 20),
        ("Medical Leave", 15),
        ("Personal Leave", 15),
        ("Family Function", 10),
        ("Emergency Leave", 5),
        ("Other", 5),
    ),
    "staff": (
        ("Personal Leave", 25),
        ("Casual Leave", 25),
        ("Sick Leave", 20),
        ("Medical Leave", 10),
        ("Family Function", 10),
        ("Emergency Leave", 5),
        ("Other", 5),
    ),
}

REASONS_BY_TYPE = {
    "Sick Leave": (
        "Viral fever and body ache; doctor advised rest.",
        "Severe cold and throat infection; unable to attend school.",
        "Stomach infection; advised bed rest for two days.",
    ),
    "Medical Leave": (
        "Scheduled follow-up consultation with the family doctor.",
        "Physiotherapy session for a recurring knee problem.",
        "Dental procedure and post-treatment rest.",
    ),
    "Personal Leave": (
        "Personal errand at the bank and registrar office.",
        "Family paperwork that needs my presence during the day.",
        "Moving house; need to supervise the shifting.",
    ),
    "Casual Leave": (
        "Family function out of town.",
        "Attending a close relative's engagement ceremony.",
        "Visiting parents who are travelling from another city.",
    ),
    "Family Function": (
        "Cousin's wedding ceremony and family gathering.",
        "Grandparents' golden wedding anniversary celebration.",
        "Family religious ceremony at home.",
    ),
    "Emergency Leave": (
        "Sudden family emergency; travelling immediately.",
        "Grandparent hospitalised; need to be at the hospital.",
        "Urgent repair issue at home requiring my presence.",
    ),
    "Other": (
        "Personal commitment during school hours.",
        "Documentation work that could not be scheduled after school.",
        "Prior appointment that requires a full day.",
    ),
}

APPROVAL_REMARKS = (
    "Approved. Please arrange for substitute coverage and share the day's plan.",
    "Approved. Kindly complete pending work before the leave begins.",
    "Approved. Please inform the class teacher and collect missed notes.",
    "Approved. Wishing a speedy recovery and rest.",
    "Approved. The requested dates are clear; please update the class diary.",
)
REJECTION_REMARKS = (
    "Rejected. The requested dates overlap with scheduled assessments; please reapply.",
    "Rejected. Insufficient advance notice; please apply at least a week earlier.",
    "Rejected. Attendance is already low for the requested period.",
    "Rejected. The reason is not specific enough; please submit supporting details.",
    "Rejected. Key school event scheduled on these dates; please choose alternate dates.",
)

ALLOWED_LEAVE_TYPES = frozenset(reason[0] for reason in LEAVE_TYPE_WEIGHTS["student"]) | frozenset(
    reason[0] for reason in LEAVE_TYPE_WEIGHTS["staff"]
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[leave-seed] {msg}", flush=True)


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
    if os.environ.get("ALLOW_LEAVE_SEED") != "true":
        raise SystemExit(
            "Refusing to write. Set ALLOW_LEAVE_SEED=true to confirm this "
            "local/development seed run."
        )


def manifest_path(run_id: str) -> Path:
    if not re.match(r"^lv-[A-Za-z0-9-]+$", run_id or ""):
        raise SystemExit(f"Invalid run_id: {run_id!r}")
    return MANIFEST_DIR / f"{run_id}.json"


def _new_run_id(school_id: int, stamp: dt.datetime) -> str:
    digest = hashlib.sha256(
        f"{school_id}:{stamp.isoformat()}:{os.getpid()}".encode()
    ).hexdigest()[:6]
    return f"lv-{stamp.strftime('%Y%m%d-%H%M%S')}-{digest}"


def _make_engine(url: str):
    """Engine pinned to UTC so server-side created_at/modified_at defaults and
    the aligned naive timestamps share one clock convention."""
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


def _weighted_choice(options, h: int) -> str:
    total = sum(weight for _, weight in options)
    position = h % total
    for value, weight in options:
        if position < weight:
            return value
        position -= weight
    return options[-1][0]


def _month_bounds(month_key: str) -> tuple[dt.date, dt.date]:
    year, month = (int(part) for part in month_key.split("-"))
    first = dt.date(year, month, 1)
    last = dt.date(year, month, calendar.monthrange(year, month)[1])
    return max(first, START_DATE), min(last, END_DATE)


def _natural_key(
    *,
    requester_type: str,
    staff_id: int | None,
    student_id: int | None,
    from_date: dt.date | str,
    to_date: dt.date | str,
    leave_type: str | None,
    reason: str | None,
) -> str:
    person = f"staff:{staff_id}" if staff_id is not None else f"student:{student_id}"
    from_iso = from_date.isoformat() if isinstance(from_date, dt.date) else str(from_date)
    to_iso = to_date.isoformat() if isinstance(to_date, dt.date) else str(to_date)
    return "|".join(
        [
            requester_type,
            person,
            from_iso,
            to_iso,
            leave_type or "",
            reason or "",
        ]
    )


def _row_natural_key(row: LeaveRequest) -> str | None:
    if row.staff_id is None and row.student_id is None:
        return None
    return _natural_key(
        requester_type=row.requester_type,
        staff_id=row.staff_id,
        student_id=row.student_id,
        from_date=row.from_date,
        to_date=row.to_date,
        leave_type=row.leave_type,
        reason=row.reason,
    )


def _legacy_fingerprint(db) -> dict:
    rows = (
        db.query(LeaveRequest)
        .filter(LeaveRequest.school_id != TARGET_SCHOOL_ID)
        .order_by(LeaveRequest.leave_id)
        .all()
    )
    payload = []
    for row in rows:
        payload.append(
            {
                "leave_id": row.leave_id,
                "school_id": row.school_id,
                "requester_type": row.requester_type,
                "requester_name": row.requester_name,
                "student_id": row.student_id,
                "staff_id": row.staff_id,
                "from_date": row.from_date.isoformat() if row.from_date else None,
                "to_date": row.to_date.isoformat() if row.to_date else None,
                "reason": row.reason,
                "leave_type": row.leave_type,
                "attachment_url": row.attachment_url,
                "status": row.status,
                "review_remark": row.review_remark,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "modified_at": row.modified_at.isoformat() if row.modified_at else None,
                "modified_by": row.modified_by,
                "is_active": row.is_active,
            }
        )
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {"count": len(rows), "sha256": digest}


def _leave_router():
    service_dir = str(ROOT / "services" / "leave_service")
    if service_dir not in sys.path:
        sys.path.insert(0, service_dir)
    candidate = sys.modules.get("router")
    if candidate is not None and not hasattr(candidate, "create_leave_request"):
        raise SystemExit(
            "A conflicting top-level 'router' module is already loaded; cannot "
            "import the leave service router safely."
        )
    if candidate is None:
        candidate = importlib.import_module("router")
    if not all(
        hasattr(candidate, name)
        for name in ("create_leave_request", "approve", "reject", "LeaveRequestCreate", "LeaveRequestReview")
    ):
        raise SystemExit("Leave service router did not expose the expected workflow handlers.")
    return candidate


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
    subadmin_user = (
        db.query(User)
        .filter(
            User.school_id == school_id,
            User.role == "subadmin",
            User.is_active.is_(True),
            User.linked_person_id.is_not(None),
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

    def _staff_roster(person_type: str, user_role: str, requester_type: str) -> list[dict]:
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
        roster = []
        seen: set[int] = set()
        for staff, user in rows:
            if staff.staff_id in seen:
                continue
            seen.add(staff.staff_id)
            roster.append(
                {
                    "staff_id": staff.staff_id,
                    "name": staff.name,
                    "user_id": user.user_id,
                    "user_role": user_role,
                    "requester_type": requester_type,
                }
            )
        return roster

    teachers = _staff_roster("teacher", "teacher", "Teacher")
    staff_members = _staff_roster("staff", "staff", "Staff")
    if not teachers or not staff_members:
        raise SystemExit("Missing linked active teacher/staff roster for Teresa Convent School.")

    student_rows = (
        db.query(Student, SchoolClass, Parent, User)
        .join(
            SchoolClass,
            and_(
                SchoolClass.class_id == Student.class_id,
                SchoolClass.school_id == school_id,
            ),
        )
        .join(ParentStudent, ParentStudent.student_id == Student.student_id)
        .join(
            Parent,
            and_(
                Parent.parent_id == ParentStudent.parent_id,
                Parent.school_id == school_id,
                Parent.is_active.is_(True),
            ),
        )
        .join(
            User,
            and_(
                User.linked_person_id == Parent.parent_id,
                User.role == "parent",
                User.school_id == school_id,
                User.is_active.is_(True),
            ),
        )
        .filter(
            Student.school_id == school_id,
            Student.is_active.is_(True),
        )
        .order_by(Student.class_id, Student.student_id, Parent.parent_id, User.user_id)
        .all()
    )
    students: dict[int, dict] = {}
    for student, klass, parent, user in student_rows:
        entry = students.setdefault(
            student.student_id,
            {
                "student_id": student.student_id,
                "name": student.name,
                "class_id": klass.class_id,
                "class_name": klass.name,
                "parents": [],
                "_parent_keys": set(),
            },
        )
        key = (parent.parent_id, user.user_id)
        if key not in entry["_parent_keys"]:
            entry["_parent_keys"].add(key)
            entry["parents"].append(
                {
                    "parent_id": parent.parent_id,
                    "user_id": user.user_id,
                    "username": user.username,
                }
            )
    for entry in students.values():
        entry.pop("_parent_keys", None)
        if len(entry["parents"]) != 1:
            raise SystemExit(
                f"Student {entry['student_id']} ({entry['name']}) has "
                f"{len(entry['parents'])} active parent accounts; this fixture "
                "expects one verified parent per student."
            )
        entry["parent_id"] = entry["parents"][0]["parent_id"]
        entry["parent_user_id"] = entry["parents"][0]["user_id"]

    by_class: dict[int, dict] = {}
    for entry in students.values():
        bucket = by_class.setdefault(
            entry["class_id"],
            {
                "class_id": entry["class_id"],
                "class_name": entry["class_name"],
                "students": [],
            },
        )
        bucket["students"].append(entry)
    class_rosters: list[dict] = []
    all_parent_linked_classes = []
    for class_id in sorted(by_class):
        bucket = by_class[class_id]
        bucket["students"].sort(key=lambda item: item["student_id"])
        all_parent_linked_classes.append(bucket["class_name"])
        if len(bucket["students"]) < STUDENTS_PER_CLASS:
            raise SystemExit(
                f"{bucket['class_name']} has only {len(bucket['students'])} parent-linked "
                f"students; need at least {STUDENTS_PER_CLASS}."
            )
        class_rosters.append(
            {
                "class_id": bucket["class_id"],
                "class_name": bucket["class_name"],
                "parent_linked_count": len(bucket["students"]),
                "students": bucket["students"][:STUDENTS_PER_CLASS],
            }
        )
    if not class_rosters:
        raise SystemExit("No parent-linked active students found for Teresa Convent School.")

    holidays = sorted(
        row[0]
        for row in db.query(Holiday.holiday_date)
        .filter(
            Holiday.school_id == school_id,
            Holiday.holiday_date >= START_DATE,
            Holiday.holiday_date <= END_DATE,
        )
        .all()
    )

    def _school4_baseline() -> dict:
        return {
            "leave_requests": db.query(func.count(LeaveRequest.leave_id))
            .filter(LeaveRequest.school_id == school_id)
            .scalar()
            or 0,
            "users": db.query(func.count(User.user_id))
            .filter(User.school_id == school_id)
            .scalar()
            or 0,
            "staff_active": db.query(func.count(Staff.staff_id))
            .filter(Staff.school_id == school_id, Staff.is_active.is_(True))
            .scalar()
            or 0,
            "parents_active": db.query(func.count(Parent.parent_id))
            .filter(Parent.school_id == school_id, Parent.is_active.is_(True))
            .scalar()
            or 0,
            "parent_student_links": db.query(func.count(ParentStudent.id))
            .join(Parent, Parent.parent_id == ParentStudent.parent_id)
            .filter(Parent.school_id == school_id)
            .scalar()
            or 0,
            "students_active": db.query(func.count(Student.student_id))
            .filter(Student.school_id == school_id, Student.is_active.is_(True))
            .scalar()
            or 0,
            "classes": db.query(func.count(SchoolClass.class_id))
            .filter(SchoolClass.school_id == school_id)
            .scalar()
            or 0,
            "holidays": db.query(func.count(Holiday.holiday_id))
            .filter(Holiday.school_id == school_id)
            .scalar()
            or 0,
            "student_attendance": db.query(func.count(Attendance.attendance_id))
            .join(Student, Student.student_id == Attendance.student_id)
            .filter(Student.school_id == school_id)
            .scalar()
            or 0,
            "staff_attendance": db.query(func.count(StaffAttendance.attendance_id))
            .filter(StaffAttendance.school_id == school_id)
            .scalar()
            or 0,
        }

    all_active_classes = (
        db.query(SchoolClass.class_id, SchoolClass.name)
        .filter(SchoolClass.school_id == school_id)
        .order_by(SchoolClass.class_id)
        .all()
    )
    classes_without_parents = [
        name for _, name in all_active_classes if name not in set(all_parent_linked_classes)
    ]
    reviewer_names = {
        admin_user.user_id: "School Admin",
        subadmin_user.user_id: subadmin_staff.name,
    }

    return {
        "school_id": school_id,
        "school_name": school.name,
        "admin_user": {
            "user_id": admin_user.user_id,
            "role": "admin",
            "linked_person_id": None,
            "username": admin_user.username,
        },
        "subadmin_user": {
            "user_id": subadmin_user.user_id,
            "role": "subadmin",
            "linked_person_id": subadmin_user.linked_person_id,
            "username": subadmin_user.username,
            "staff_name": subadmin_staff.name,
        },
        "teachers": teachers,
        "staff_members": staff_members,
        "classes": class_rosters,
        "classes_without_parent_links": classes_without_parents,
        "holidays": holidays,
        "baseline": _school4_baseline(),
        "legacy": _legacy_fingerprint(db),
        "reviewer_names": reviewer_names,
    }


# ---------------------------------------------------------------------------
# deterministic plan
# ---------------------------------------------------------------------------

def _draft_slots(track: str, month: str, count: int) -> list[dict]:
    return [
        {
            "slot_id": f"{track}-{month}-{index + 1:02d}",
            "track": track,
            "month": month,
        }
        for index in range(count)
    ]


def _assign_staff_plan(ctx: dict) -> list[dict]:
    slots: list[dict] = []
    for month in MONTHS:
        month_slots = _draft_slots("staff", month, STAFF_MONTHLY_COUNTS[month])
        type_tokens = (
            ["Teacher"] * STAFF_TEACHER_MONTHLY[month]
            + ["Staff"] * STAFF_MEMBER_MONTHLY[month]
        )
        status_tokens: list[str] = []
        for status in ("Approved", "Rejected", "Pending"):
            status_tokens.extend([status] * STAFF_STATUS_MONTHLY[month][status])
        if not (len(month_slots) == len(type_tokens) == len(status_tokens)):
            raise SystemExit(f"Staff plan token mismatch in {month}")
        type_tokens = _shuffle_det(type_tokens, f"staff-type:{month}")
        status_tokens = _shuffle_det(status_tokens, f"staff-status:{month}")
        for index, slot in enumerate(month_slots):
            slot["requester_type"] = type_tokens[index]
            slot["target_status"] = status_tokens[index]
        slots.extend(month_slots)

    cursors = {"Teacher": 0, "Staff": 0}
    for slot in slots:
        requester_type = slot["requester_type"]
        roster = ctx["teachers"] if requester_type == "Teacher" else ctx["staff_members"]
        person = roster[cursors[requester_type] % len(roster)]
        cursors[requester_type] += 1
        slot.update(
            {
                "staff_id": person["staff_id"],
                "requester_name": person["name"],
                "requester_user_id": person["user_id"],
                "requester_role": person["user_role"],
                "person": person,
            }
        )
    return slots


def _assign_student_plan(ctx: dict) -> list[dict]:
    slots: list[dict] = []
    for month in MONTHS:
        month_slots = _draft_slots("student", month, STUDENT_MONTHLY_COUNTS[month])
        status_tokens: list[str] = []
        for status in ("Approved", "Rejected", "Pending"):
            status_tokens.extend([status] * STUDENT_STATUS_MONTHLY[month][status])
        if len(month_slots) != len(status_tokens):
            raise SystemExit(f"Student plan token mismatch in {month}")
        status_tokens = _shuffle_det(status_tokens, f"student-status:{month}")
        for index, slot in enumerate(month_slots):
            slot["requester_type"] = "Student"
            slot["target_status"] = status_tokens[index]
        slots.extend(month_slots)

    classes = ctx["classes"]
    class_counts: Counter[int] = Counter()
    for index, slot in enumerate(slots):
        klass = classes[index % len(classes)]
        per_class_index = class_counts[klass["class_id"]]
        class_counts[klass["class_id"]] += 1
        student = klass["students"][per_class_index % len(klass["students"])]
        slot.update(
            {
                "student_id": student["student_id"],
                "requester_name": student["name"],
                "student_class_id": klass["class_id"],
                "student_class_name": klass["class_name"],
                "parent_id": student["parent_id"],
                "requester_user_id": student["parent_user_id"],
                "requester_role": "parent",
                "person": student,
            }
        )
    return slots


def _friday_dates(start: dt.date, end: dt.date) -> list[dt.date]:
    days = []
    cursor = start
    while cursor <= end:
        if cursor.weekday() == 4:
            days.append(cursor)
        cursor += dt.timedelta(days=1)
    return days


def _assign_dates_and_scenarios(ctx: dict, slots: list[dict]) -> None:
    by_month: dict[str, list[dict]] = defaultdict(list)
    for slot in slots:
        by_month[slot["month"]].append(slot)
    holidays_by_month: dict[str, list[dt.date]] = defaultdict(list)
    for holiday in ctx["holidays"]:
        holidays_by_month[f"{holiday.year:04d}-{holiday.month:02d}"].append(holiday)

    for month in MONTHS:
        month_slots = sorted(by_month[month], key=lambda item: item["slot_id"])
        month_start, month_end = _month_bounds(month)
        month_holidays = sorted(holidays_by_month.get(month, []))
        fridays = _friday_dates(month_start, month_end)
        day_count = (month_end - month_start).days + 1
        for index, slot in enumerate(month_slots):
            slot_id = slot["slot_id"]
            scenario = "single_day"
            if index == 0:
                if month != "2026-12":
                    offset = _hash_int("month-boundary-start", slot_id) % 2
                    from_date = month_end - dt.timedelta(days=offset)
                    span_days = 2 + (_hash_int("month-boundary-span", slot_id) % 2)
                    to_date = from_date + dt.timedelta(days=span_days)
                    to_date = min(to_date, END_DATE)
                    scenario = "month_boundary"
                else:
                    from_date = dt.date(2026, 12, 18)
                    to_date = dt.date(2026, 12, 19)
                    scenario = "month_end"
            elif index <= len(month_holidays):
                holiday = month_holidays[index - 1]
                from_date = max(holiday - dt.timedelta(days=1), START_DATE)
                to_date = min(holiday + dt.timedelta(days=1), END_DATE)
                scenario = "holiday_span"
            elif index == len(month_holidays) + 1:
                if fridays:
                    friday = fridays[_hash_int("weekend-friday", slot_id) % len(fridays)]
                    from_date = friday
                    to_date = min(friday + dt.timedelta(days=2), END_DATE)
                else:
                    from_date = month_start
                    to_date = min(month_start + dt.timedelta(days=1), END_DATE)
                scenario = "weekend_span"
            else:
                duration = (1, 1, 1, 2, 2, 3, 4)[_hash_int("duration", slot_id) % 7]
                start_offset = _hash_int("day-offset", slot_id) % day_count
                from_date = month_start + dt.timedelta(days=start_offset)
                to_date = min(from_date + dt.timedelta(days=duration - 1), END_DATE)
                scenario = "single_day" if from_date == to_date else "multi_day"
            if to_date < from_date:
                to_date = from_date
            slot["from_date"] = from_date
            slot["to_date"] = to_date
            slot["scenario"] = scenario


def _assign_leave_details_and_timestamps(slot: dict, ctx: dict) -> None:
    slot_id = slot["slot_id"]
    pool_key = "student" if slot["track"] == "student" else "staff"
    slot["leave_type"] = _weighted_choice(
        LEAVE_TYPE_WEIGHTS[pool_key],
        _hash_int("leave-type", slot_id),
    )
    reasons = REASONS_BY_TYPE[slot["leave_type"]]
    slot["reason"] = reasons[_hash_int("reason", slot_id) % len(reasons)]

    from_date: dt.date = slot["from_date"]
    max_days_before = 5 if from_date >= dt.date(2026, 12, 15) else 8
    days_before = 1 + (_hash_int("applied-days", slot_id) % max_days_before)
    applied_date = max(START_DATE, from_date - dt.timedelta(days=days_before))
    hour = 3 + (_hash_int("applied-hour", slot_id) % 8)
    minute = _hash_int("applied-minute", slot_id) % 60
    applied_at = dt.datetime.combine(applied_date, dt.time(hour, minute))
    if applied_at < START_TS:
        applied_at = START_TS + dt.timedelta(minutes=_hash_int("applied-floor", slot_id) % 120)
    if applied_at > MAX_APPLIED_TS:
        applied_at = MAX_APPLIED_TS
    slot["applied_at"] = applied_at

    status = slot["target_status"]
    if status == "Pending":
        slot["reviewed_at"] = None
        slot["reviewer_key"] = None
        slot["reviewer_user_id"] = None
        slot["reviewer_user"] = None
        slot["review_remark"] = None
    else:
        delta = dt.timedelta(
            hours=2 + (_hash_int("review-hour", slot_id) % 28),
            minutes=_hash_int("review-minute", slot_id) % 60,
        )
        reviewed_at = applied_at + delta
        if reviewed_at > MAX_REVIEW_TS:
            reviewed_at = MAX_REVIEW_TS
        if reviewed_at <= applied_at:
            reviewed_at = applied_at + dt.timedelta(minutes=30)
        slot["reviewed_at"] = reviewed_at
        use_subadmin = _hash_int("reviewer", slot_id) % 4 == 0
        if use_subadmin:
            reviewer = ctx["subadmin_user"]
            slot["reviewer_key"] = "subadmin"
            slot["reviewer_user"] = {
                "user_id": reviewer["user_id"],
                "role": reviewer["role"],
                "linked_person_id": reviewer["linked_person_id"],
            }
        else:
            reviewer = ctx["admin_user"]
            slot["reviewer_key"] = "admin"
            slot["reviewer_user"] = {
                "user_id": reviewer["user_id"],
                "role": reviewer["role"],
                "linked_person_id": reviewer["linked_person_id"],
            }
        slot["reviewer_user_id"] = slot["reviewer_user"]["user_id"]
        remarks = APPROVAL_REMARKS if status == "Approved" else REJECTION_REMARKS
        slot["review_remark"] = remarks[_hash_int("remark", slot_id) % len(remarks)]

    slot["staff_id"] = slot.get("staff_id")
    slot["student_id"] = slot.get("student_id")
    slot["natural_key"] = _natural_key(
        requester_type=slot["requester_type"],
        staff_id=slot["staff_id"],
        student_id=slot["student_id"],
        from_date=from_date,
        to_date=slot["to_date"],
        leave_type=slot["leave_type"],
        reason=slot["reason"],
    )


def _plan_summary(ctx: dict, plan: list[dict]) -> dict:
    staff_items = [item for item in plan if item["track"] == "staff"]
    student_items = [item for item in plan if item["track"] == "student"]
    by_month = Counter(f"{item['from_date'].year:04d}-{item['from_date'].month:02d}" for item in plan)
    staff_by_month = Counter(
        f"{item['from_date'].year:04d}-{item['from_date'].month:02d}" for item in staff_items
    )
    student_by_month = Counter(
        f"{item['from_date'].year:04d}-{item['from_date'].month:02d}" for item in student_items
    )
    status = Counter(item["target_status"] for item in plan)
    by_role = Counter(item["requester_type"] for item in plan)
    scenarios = Counter(item["scenario"] for item in plan)
    holiday_dates_covered = set()
    weekend_requests = 0
    month_boundary_requests = 0
    multi_day_requests = 0
    single_day_requests = 0
    for item in plan:
        if item["from_date"] != item["to_date"]:
            multi_day_requests += 1
        else:
            single_day_requests += 1
        cursor = item["from_date"]
        while cursor <= item["to_date"]:
            if cursor in ctx["holidays"]:
                holiday_dates_covered.add(cursor)
            if cursor.weekday() >= 5:
                weekend_requests += 1
            cursor += dt.timedelta(days=1)
        if item["from_date"].month != item["to_date"].month:
            month_boundary_requests += 1
    class_requests = Counter(item["student_class_id"] for item in student_items)
    distinct_students = len({item["student_id"] for item in student_items})
    distinct_staff = len({item["staff_id"] for item in staff_items})
    return {
        "total": len(plan),
        "staff": {
            "total": len(staff_items),
            "by_role": dict(sorted(Counter(i["requester_type"] for i in staff_items).items())),
            "by_status": dict(sorted(Counter(i["target_status"] for i in staff_items).items())),
            "by_month": {month: staff_by_month.get(month, 0) for month in MONTHS},
        },
        "student": {
            "total": len(student_items),
            "by_role": {"Student": len(student_items)},
            "by_status": dict(sorted(Counter(i["target_status"] for i in student_items).items())),
            "by_month": {month: student_by_month.get(month, 0) for month in MONTHS},
        },
        "by_role": dict(sorted(by_role.items())),
        "by_status": dict(sorted(status.items())),
        "by_month": {month: by_month.get(month, 0) for month in MONTHS},
        "scenarios": dict(sorted(scenarios.items())),
        "holiday_dates_covered": sorted(day.isoformat() for day in holiday_dates_covered),
        "weekend_day_hits": weekend_requests,
        "month_boundary_requests": month_boundary_requests,
        "multi_day_requests": multi_day_requests,
        "single_day_requests": single_day_requests,
        "distinct_students": distinct_students,
        "distinct_staff": distinct_staff,
        "classes_covered": len(class_requests),
        "requests_per_class": {str(key): class_requests[key] for key in sorted(class_requests)},
        "leave_types": dict(sorted(Counter(i["leave_type"] for i in plan).items())),
    }


def _validate_plan(ctx: dict, plan: list[dict]) -> None:
    errors: list[str] = []
    if len(plan) != TARGET_TOTAL:
        errors.append(f"total plan {len(plan)} != {TARGET_TOTAL}")
    status = Counter(item["target_status"] for item in plan)
    if dict(status) != EXPECTED_OVERALL_STATUS:
        errors.append(f"overall status {dict(status)} != {EXPECTED_OVERALL_STATUS}")
    role = Counter(item["requester_type"] for item in plan)
    if dict(role) != EXPECTED_ROLE_COUNTS:
        errors.append(f"role counts {dict(role)} != {EXPECTED_ROLE_COUNTS}")
    staff_items = [i for i in plan if i["track"] == "staff"]
    student_items = [i for i in plan if i["track"] == "student"]
    if len(staff_items) != TARGET_STAFF or dict(Counter(i["target_status"] for i in staff_items)) != EXPECTED_STAFF_STATUS:
        errors.append("staff totals/status mismatch")
    if len(student_items) != TARGET_STUDENT or dict(Counter(i["target_status"] for i in student_items)) != EXPECTED_STUDENT_STATUS:
        errors.append("student totals/status mismatch")
    if role.get("Pilot", 0):
        errors.append("Pilot rows are not allowed")
    keys = [item["natural_key"] for item in plan]
    if len(set(keys)) != len(keys):
        dupes = [key for key, count in Counter(keys).items() if count > 1]
        errors.append(f"duplicate natural keys: {dupes[:3]}")

    per_person: dict[tuple, list[dict]] = defaultdict(list)
    for item in plan:
        if item["track"] == "staff":
            per_person[(item["requester_type"], item["staff_id"])].append(item)
        else:
            per_person[("Student", item["student_id"])].append(item)
        if not (START_DATE <= item["from_date"] <= item["to_date"] <= END_DATE):
            errors.append(f"date range out of scope: {item['slot_id']} {item['from_date']}..{item['to_date']}")
        if not item["reason"] or len(item["reason"]) > 255:
            errors.append(f"invalid reason: {item['slot_id']}")
        if item["leave_type"] not in ALLOWED_LEAVE_TYPES or len(item["leave_type"]) > 30:
            errors.append(f"invalid leave type: {item['slot_id']}")
        applied = item["applied_at"]
        if not (START_TS <= applied <= MAX_APPLIED_TS):
            errors.append(f"applied timestamp out of range: {item['slot_id']} {applied}")
        if item["target_status"] == "Pending":
            if item["reviewed_at"] is not None or item["review_remark"] is not None:
                errors.append(f"pending row has review data: {item['slot_id']}")
        else:
            reviewed = item["reviewed_at"]
            if reviewed is None or not (applied < reviewed <= MAX_REVIEW_TS):
                errors.append(f"review chronology invalid: {item['slot_id']} {applied} -> {reviewed}")
            if not (item["review_remark"] or "").strip() or len(item["review_remark"]) > 500:
                errors.append(f"review remark invalid: {item['slot_id']}")
            if not role_allowed(item["reviewer_user"]["role"], ("admin",)):
                errors.append(f"reviewer role denied: {item['slot_id']}")
    for key, items in per_person.items():
        ordered = sorted(items, key=lambda row: (row["from_date"], row["to_date"], row["slot_id"]))
        for previous, current in zip(ordered, ordered[1:]):
            if current["from_date"] <= previous["to_date"]:
                errors.append(
                    f"overlapping requests for {key}: {previous['slot_id']} "
                    f"({previous['from_date']}..{previous['to_date']}) and "
                    f"{current['slot_id']} ({current['from_date']}..{current['to_date']})"
                )

    covered_holidays = {
        holiday
        for holiday in ctx["holidays"]
        if any(item["from_date"] <= holiday <= item["to_date"] for item in plan)
    }
    if covered_holidays != set(ctx["holidays"]):
        errors.append(
            "not all school holidays are covered: "
            f"missing {[day.isoformat() for day in sorted(set(ctx['holidays']) - covered_holidays)]}"
        )
    if not any(i["from_date"].month != i["to_date"].month for i in plan):
        errors.append("no month-boundary leave span")
    if not any(i["from_date"] == i["to_date"] for i in plan):
        errors.append("no single-day leave")
    if not any(i["from_date"] != i["to_date"] for i in plan):
        errors.append("no multi-day leave")
    reviewer_keys = {i["reviewer_key"] for i in plan if i["target_status"] != "Pending"}
    if reviewer_keys != {"admin", "subadmin"}:
        errors.append(f"reviewer mix expected admin+subadmin, got {reviewer_keys}")
    distinct_students = {i["student_id"] for i in student_items}
    if len(distinct_students) != len(ctx["classes"]) * STUDENTS_PER_CLASS:
        errors.append(
            f"distinct students {len(distinct_students)} != "
            f"{len(ctx['classes']) * STUDENTS_PER_CLASS}"
        )
    if len({i["student_class_id"] for i in student_items}) != len(ctx["classes"]):
        errors.append("not every parent-linked class is represented")
    if errors:
        raise SystemExit("Planned leave fixtures are invalid:\n  - " + "\n  - ".join(errors))


def build_plan(ctx: dict) -> list[dict]:
    staff_slots = _assign_staff_plan(ctx)
    student_slots = _assign_student_plan(ctx)
    all_slots = staff_slots + student_slots
    _assign_dates_and_scenarios(ctx, all_slots)
    for slot in all_slots:
        _assign_leave_details_and_timestamps(slot, ctx)
    plan = sorted(
        all_slots,
        key=lambda item: (item["applied_at"], item["from_date"], item["slot_id"]),
    )
    _validate_plan(ctx, plan)
    return plan


# ---------------------------------------------------------------------------
# persistence via real leave workflow
# ---------------------------------------------------------------------------

def _existing_by_key(db, school_id: int) -> dict[str, list[LeaveRequest]]:
    rows = (
        db.query(LeaveRequest)
        .filter(LeaveRequest.school_id == school_id)
        .order_by(LeaveRequest.leave_id)
        .all()
    )
    result: dict[str, list[LeaveRequest]] = defaultdict(list)
    for row in rows:
        key = _row_natural_key(row)
        if key is not None:
            result[key].append(row)
    return result


def _leave_notifications(db, school_id: int, leave_id: int):
    keys = [
        f"leave:{leave_id}:submitted",
        f"leave:{leave_id}:approved",
        f"leave:{leave_id}:rejected",
    ]
    notes = (
        db.query(ParentNotification)
        .filter(
            ParentNotification.school_id == school_id,
            ParentNotification.source_module == "leave",
            ParentNotification.source_event_key.in_(keys),
        )
        .order_by(ParentNotification.notification_id)
        .all()
    )
    notification_ids = [note.notification_id for note in notes]
    deliveries = (
        db.query(ParentNotificationDelivery)
        .filter(ParentNotificationDelivery.notification_id.in_(notification_ids))
        .order_by(ParentNotificationDelivery.delivery_id)
        .all()
        if notification_ids
        else []
    )
    return notes, deliveries


def _review_request(db, router, ctx: dict, item: dict, leave_id: int):
    if item["target_status"] == "Pending":
        return None
    reviewer = item["reviewer_user"]
    if not role_allowed(reviewer["role"], ("admin",)):
        raise RuntimeError(f"Reviewer role {reviewer['role']!r} cannot review leave")
    reviewer_user = CurrentUser(
        user_id=reviewer["user_id"], role=reviewer["role"],
        school_id=ctx["school_id"], linked_person_id=reviewer["linked_person_id"],
    )
    review_payload = router.LeaveRequestReview(remark=item["review_remark"])
    set_current_actor(reviewer["user_id"])
    try:
        if item["target_status"] == "Approved":
            reviewed = router.approve(
                leave_id, payload=review_payload, db=db, school_id=ctx["school_id"],
                current_user=reviewer_user, background_tasks=None,
            )
        else:
            reviewed = router.reject(
                leave_id, payload=review_payload, db=db, school_id=ctx["school_id"],
                current_user=reviewer_user, background_tasks=None,
            )
    finally:
        set_current_actor(None)
    if reviewed.status != item["target_status"]:
        raise RuntimeError(
            f"Leave {leave_id} status={reviewed.status!r} expected {item['target_status']!r}"
        )
    if reviewed.review_remark != item["review_remark"]:
        raise RuntimeError(f"Leave {leave_id} review remark was not persisted")
    return reviewed


def _owned_leave_manifests(school_id: int) -> dict[int, tuple[Path, dict, dict]]:
    owners = {}
    for path in MANIFEST_DIR.glob(f"{RUN_PREFIX}*.json"):
        try:
            manifest = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if manifest.get("school_id") != school_id or manifest.get("cleaned_at"):
            continue
        for item in manifest.get("created", {}).get("items", []):
            if item.get("leave_id") is not None:
                owners[int(item["leave_id"])] = (path, manifest, item)
    return owners


def _create_one(db, router, ctx: dict, item: dict, on_created=None) -> tuple[int, list[int], list[int]]:
    school_id = ctx["school_id"]
    if item["track"] == "staff":
        current_user = CurrentUser(
            user_id=item["requester_user_id"],
            role=item["requester_role"],
            school_id=school_id,
            linked_person_id=item["staff_id"],
        )
    else:
        current_user = CurrentUser(
            user_id=item["requester_user_id"],
            role="parent",
            school_id=school_id,
            linked_person_id=item["parent_id"],
        )
    payload = router.LeaveRequestCreate(
        requester_type=item["requester_type"],
        requester_name=item["requester_name"],
        from_date=item["from_date"],
        to_date=item["to_date"],
        reason=item["reason"],
        leave_type=item["leave_type"],
        student_id=item.get("student_id"),
        attachment_url=None,
    )
    set_current_actor(item["requester_user_id"])
    try:
        created = router.create_leave_request(
            payload=payload,
            db=db,
            school_id=school_id,
            current_user=current_user,
            background_tasks=None,
        )
    finally:
        set_current_actor(None)
    leave_id = int(created.leave_id)
    if on_created is not None:
        notes, deliveries = _leave_notifications(db, school_id, leave_id)
        on_created(
            leave_id,
            [note.notification_id for note in notes],
            [delivery.delivery_id for delivery in deliveries],
        )
    if created.status != "Pending":
        raise RuntimeError(f"New leave {leave_id} should be Pending, got {created.status!r}")
    if item["track"] == "staff":
        if created.staff_id != item["staff_id"]:
            raise RuntimeError(
                f"Leave {leave_id} staff_id={created.staff_id} expected {item['staff_id']}"
            )
        if created.requester_name != item["requester_name"]:
            raise RuntimeError(
                f"Leave {leave_id} requester_name={created.requester_name!r} "
                f"expected {item['requester_name']!r}"
            )
        if created.student_id is not None:
            raise RuntimeError(f"Staff leave {leave_id} unexpectedly has student_id set")
    else:
        if created.student_id != item["student_id"]:
            raise RuntimeError(
                f"Leave {leave_id} student_id={created.student_id} expected {item['student_id']}"
            )
        if created.requester_name != item["requester_name"]:
            raise RuntimeError(
                f"Leave {leave_id} requester_name={created.requester_name!r} "
                f"expected {item['requester_name']!r}"
            )
        if created.staff_id is not None:
            raise RuntimeError(f"Student leave {leave_id} unexpectedly has staff_id set")

    if item["target_status"] != "Pending":
        _review_request(db, router, ctx, item, leave_id)

    notes, deliveries = _leave_notifications(db, school_id, leave_id)
    return leave_id, [note.notification_id for note in notes], [
        delivery.delivery_id for delivery in deliveries
    ]


def _align_timestamps(db, school_id: int, leave_id: int, item: dict) -> None:
    """Align created_at/modified_at on this manifest-owned leave row only."""
    final_modified = item["reviewed_at"] if item["target_status"] != "Pending" else item["applied_at"]
    updated = (
        db.query(LeaveRequest)
        .filter(
            LeaveRequest.leave_id == leave_id,
            LeaveRequest.school_id == school_id,
        )
        .update(
            {
                LeaveRequest.created_at: item["applied_at"],
                LeaveRequest.modified_at: final_modified,
            },
            synchronize_session=False,
        )
    )
    if updated != 1:
        raise RuntimeError(f"Timestamp alignment updated {updated} rows for leave {leave_id}")
    db.commit()


def _item_snapshot(item: dict, leave_id: int, status: str) -> dict:
    return {
        "leave_id": leave_id,
        "slot_id": item["slot_id"],
        "natural_key": item["natural_key"],
        "requester_type": item["requester_type"],
        "requester_name": item["requester_name"],
        "staff_id": item.get("staff_id"),
        "student_id": item.get("student_id"),
        "student_class_id": item.get("student_class_id"),
        "student_class_name": item.get("student_class_name"),
        "parent_id": item.get("parent_id"),
        "requester_user_id": item["requester_user_id"],
        "from_date": item["from_date"].isoformat(),
        "to_date": item["to_date"].isoformat(),
        "leave_type": item["leave_type"],
        "reason": item["reason"],
        "attachment_url": None,
        "status": status,
        "applied_at": item["applied_at"].isoformat(timespec="seconds"),
        "reviewed_at": (
            item["reviewed_at"].isoformat(timespec="seconds")
            if item.get("reviewed_at")
            else None
        ),
        "reviewed_by_user_id": item.get("reviewer_user_id"),
        "reviewer_key": item.get("reviewer_key"),
        "review_remark": item.get("review_remark"),
        "scenario": item["scenario"],
        "notification_ids": [],
        "delivery_ids": [],
    }


def _write_manifest(path: Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2, default=str))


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
    router = _leave_router()

    with SessionLocal() as db:
        ctx = _load_context(db, school_name)
        school_id = ctx["school_id"]
        plan = build_plan(ctx)
        summary = _plan_summary(ctx, plan)
        existing = _existing_by_key(db, school_id)
        owned_manifests = _owned_leave_manifests(school_id)
        planned_new = []
        reused = []
        resume_existing = []
        duplicates = []
        for item in plan:
            matches = existing.get(item["natural_key"], [])
            if not matches:
                planned_new.append(item)
                continue
            reused.append(
                {
                    "leave_id": matches[0].leave_id,
                    "slot_id": item["slot_id"],
                    "natural_key": item["natural_key"],
                    "status": matches[0].status,
                }
            )
            if matches[0].status != item["target_status"]:
                owner = owned_manifests.get(int(matches[0].leave_id))
                is_owned_pending = (
                    matches[0].status == "Pending"
                    and owner is not None
                    and owner[2].get("expected_status") == item["target_status"]
                )
                if not is_owned_pending:
                    raise SystemExit(
                        f"Existing leave {matches[0].leave_id} has status {matches[0].status!r}; "
                        f"fixture expects {item['target_status']!r}. Refusing to modify a request "
                        "that is not recorded as an unfinished fixture-owned request."
                    )
                resume_existing.append((matches[0], item, owner))
            for extra in matches[1:]:
                duplicates.append(
                    {
                        "leave_id": extra.leave_id,
                        "slot_id": item["slot_id"],
                        "natural_key": item["natural_key"],
                    }
                )

        log(f"School: {ctx['school_name']} (school_id={school_id})")
        log(
            f"Master reuse: teachers={len(ctx['teachers'])}, staff={len(ctx['staff_members'])}, "
            f"parent-linked classes={len(ctx['classes'])} "
            f"({', '.join(c['class_name'] for c in ctx['classes'])}), "
            f"students={summary['distinct_students']}, classes_without_parent_links="
            f"{ctx['classes_without_parent_links']}"
        )
        log(
            f"Plan: total={summary['total']} staff={summary['staff']['total']} "
            f"({summary['staff']['by_role']}) student={summary['student']['total']} "
            f"status={summary['by_status']} months={summary['by_month']}"
        )
        log(
            f"Scenarios: {summary['scenarios']} holidays_covered="
            f"{len(summary['holiday_dates_covered'])}/{len(ctx['holidays'])} "
            f"weekend_hits={summary['weekend_day_hits']} "
            f"single_day={summary['single_day_requests']} "
            f"multi_day={summary['multi_day_requests']} "
            f"month_boundary={summary['month_boundary_requests']}"
        )
        log(
            f"Idempotency check: planned_new={len(planned_new)} reused={len(reused)} "
            f"duplicate_existing={len(duplicates)}"
        )
        for duplicate in duplicates[:5]:
            log(f"  duplicate existing natural key: {duplicate['leave_id']} {duplicate['slot_id']}")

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
        for existing_row, item, owner in resume_existing:
            reviewed = _review_request(db, router, ctx, item, int(existing_row.leave_id))
            if reviewed is not None:
                owner_path, owner_manifest, owned_item = owner
                owned_item["status"] = reviewed.status
                owned_item.pop("expected_status", None)
                owned_item["reviewed_at"] = item["reviewed_at"].isoformat(timespec="seconds")
                _write_manifest(owner_path, owner_manifest)
                existing_row.status = reviewed.status
                for record in reused:
                    if record["leave_id"] == existing_row.leave_id:
                        record["status"] = reviewed.status

        stamp = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        run_id = _new_run_id(school_id, stamp)
        manifest = {
            "run_id": run_id,
            "school_id": school_id,
            "school_name": ctx["school_name"],
            "executed_at": stamp.isoformat(timespec="seconds"),
            "date_range": [START_DATE.isoformat(), END_DATE.isoformat()],
            "seed_gate": "ALLOW_LEAVE_SEED",
            "planned": summary,
            "baseline": {
                "school4": ctx["baseline"],
                "legacy_leave_requests": ctx["legacy"],
            },
            "master_reused": {
                "teachers": len(ctx["teachers"]),
                "staff": len(ctx["staff_members"]),
                "parent_linked_classes": [c["class_name"] for c in ctx["classes"]],
                "classes_without_parent_links": ctx["classes_without_parent_links"],
                "distinct_students_planned": summary["distinct_students"],
                "holidays_in_window": [day.isoformat() for day in ctx["holidays"]],
                "admin_user_id": ctx["admin_user"]["user_id"],
                "subadmin_user_id": ctx["subadmin_user"]["user_id"],
            },
            "created": {
                "leave_ids": [],
                "leave_count": 0,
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
            leave_ids = [int(entry["leave_id"]) for entry in ordered_items]
            manifest["created"] = {
                "leave_ids": leave_ids,
                "leave_count": len(leave_ids),
                "items": ordered_items,
                "notification_ids": sorted(set(notification_ids_all)),
                "notification_count": len(set(notification_ids_all)),
                "delivery_ids": sorted(set(delivery_ids_all)),
                "delivery_count": len(set(delivery_ids_all)),
            }

        try:
            for item in planned_new:
                created_leave_id = None
                snapshot = None
                try:
                    def record_created(leave_id: int, note_ids: list[int], delivery_ids: list[int]) -> None:
                        nonlocal created_leave_id, snapshot
                        created_leave_id = leave_id
                        snapshot = _item_snapshot(item, leave_id, "Pending")
                        snapshot["expected_status"] = item["target_status"]
                        snapshot["notification_ids"] = note_ids
                        snapshot["delivery_ids"] = delivery_ids
                        created_items[leave_id] = snapshot
                        notification_ids_all.extend(note_ids)
                        delivery_ids_all.extend(delivery_ids)
                        _sync_created_arrays()
                        _write_manifest(path, manifest)

                    created_leave_id, note_ids, delivery_ids = _create_one(
                        db, router, ctx, item, on_created=record_created
                    )
                    snapshot = _item_snapshot(item, created_leave_id, item["target_status"])
                    snapshot["notification_ids"] = note_ids
                    snapshot["delivery_ids"] = delivery_ids
                    created_items[created_leave_id] = snapshot
                    notification_ids_all.extend(note_ids)
                    delivery_ids_all.extend(delivery_ids)
                    _sync_created_arrays()
                    _write_manifest(path, manifest)
                    _align_timestamps(db, school_id, created_leave_id, item)
                    log(
                        f"  created leave_id={created_leave_id} {item['requester_type']} "
                        f"{item['requester_name']} {item['from_date']}..{item['to_date']} "
                        f"{item['target_status']} note_ids={note_ids}"
                    )
                except BaseException as error:
                    db.rollback()
                    manifest["failed"].append(
                        {
                            "slot_id": item["slot_id"],
                            "natural_key": item["natural_key"],
                            "leave_id": created_leave_id,
                            "error": f"{type(error).__name__}: {error}",
                        }
                    )
                    if created_leave_id is not None and snapshot is not None:
                        created_items.setdefault(created_leave_id, snapshot)
                    _sync_created_arrays()
                    _write_manifest(path, manifest)
                    raise
        finally:
            set_current_actor(None)

        school4_total = (
            db.query(func.count(LeaveRequest.leave_id))
            .filter(LeaveRequest.school_id == school_id)
            .scalar()
            or 0
        )
        manifest["summary"] = {
            "created": len(created_items),
            "reused_existing": len(reused),
            "duplicate_existing": len(duplicates),
            "skipped": len(manifest["skipped"]),
            "failed": len(manifest["failed"]),
            "school4_leave_requests_before": ctx["baseline"]["leave_requests"],
            "school4_leave_requests_after": school4_total,
            "notifications_created": len(set(notification_ids_all)),
            "deliveries_created": len(set(delivery_ids_all)),
        }
        _sync_created_arrays()
        _write_manifest(path, manifest)

    log(
        f"Run {run_id}: created={manifest['summary']['created']}, "
        f"reused={manifest['summary']['reused_existing']}, "
        f"failed={manifest['summary']['failed']}, "
        f"school4_leave_total={manifest['summary']['school4_leave_requests_after']}"
    )
    log(f"Manifest: {path}")
    log(f"Summary: {json.dumps(manifest['summary'], default=str)}")
    log(f"Cleanup: ALLOW_LEAVE_SEED=true python -m seed.run leave-management --cleanup {run_id}")
    return manifest


# ---------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------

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
        if not data.get("created", {}).get("leave_ids"):
            continue
        candidates.append((data.get("executed_at", ""), str(path), data))
    if not candidates:
        raise SystemExit("No active leave seed manifest found.")
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]


def _month_key(value: dt.date | dt.datetime) -> str:
    return f"{value.year:04d}-{value.month:02d}"


def verify(database_url: str | None = None, school_name: str = SCHOOL_NAME) -> bool:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings

        url = settings.DATABASE_URL
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)
    router = _leave_router()
    repo = router.repo

    with SessionLocal() as db:
        ctx = _load_context(db, school_name)
        school_id = ctx["school_id"]
        manifest = _latest_manifest(school_id)
        created = manifest.get("created", {})
        created_leave_ids = [int(value) for value in created.get("leave_ids", [])]
        plan = build_plan(ctx)
        existing_by_key = _existing_by_key(db, school_id)
        verification_items = []
        for item in plan:
            matches = existing_by_key.get(item["natural_key"], [])
            if matches:
                verification_items.append((matches[0], item))
        leave_ids = [row.leave_id for row, _ in verification_items]
        items_by_id = {row.leave_id: item for row, item in verification_items}
        results: list[tuple[str, bool, str]] = []

        def check(name: str, condition: bool, detail: str = "") -> None:
            results.append((name, bool(condition), detail))

        rows = (
            db.query(LeaveRequest)
            .filter(LeaveRequest.leave_id.in_(leave_ids))
            .order_by(LeaveRequest.leave_id)
            .all()
            if leave_ids
            else []
        )
        rows_by_id = {row.leave_id: row for row in rows}
        created_present = set(created_leave_ids).issubset(rows_by_id)
        check("created leave rows exist", created_present, f"{len(set(created_leave_ids) & set(rows_by_id))}/{len(created_leave_ids)}")
        foreign = [row.leave_id for row in rows if row.school_id != school_id]
        check("created leave rows belong to school", not foreign, f"{len(foreign)} foreign")

        total_school4 = (
            db.query(func.count(LeaveRequest.leave_id))
            .filter(LeaveRequest.school_id == school_id)
            .scalar()
            or 0
        )
        baseline_leave_count = manifest.get("baseline", {}).get("school4", {}).get("leave_requests", 0)
        check(
            "school 4 leave total equals baseline + created",
            total_school4 == baseline_leave_count + len(created_leave_ids),
            f"{total_school4} = {baseline_leave_count} + {len(created_leave_ids)}",
        )
        check(
            "expected 180 leave rows created",
            len(leave_ids) == TARGET_TOTAL and len(rows) == TARGET_TOTAL,
            f"manifest={len(leave_ids)} db={len(rows)}",
        )

        status_counts = Counter(row.status for row in rows)
        role_counts = Counter(row.requester_type for row in rows)
        check("overall status counts 108/36/36", dict(status_counts) == EXPECTED_OVERALL_STATUS,
              f"{dict(status_counts)}")
        check("role counts 42 Teacher + 18 Staff + 120 Student, no Pilot", dict(role_counts) == EXPECTED_ROLE_COUNTS,
              f"{dict(role_counts)}")
        staff_rows = [row for row in rows if row.requester_type in ("Teacher", "Staff")]
        student_rows = [row for row in rows if row.requester_type == "Student"]
        check("staff counts 60 with 36/12/12 status",
              len(staff_rows) == TARGET_STAFF
              and dict(Counter(row.status for row in staff_rows)) == EXPECTED_STAFF_STATUS,
              f"{len(staff_rows)} {dict(Counter(row.status for row in staff_rows))}")
        check("student counts 120 with 72/24/24 status",
              len(student_rows) == TARGET_STUDENT
              and dict(Counter(row.status for row in student_rows)) == EXPECTED_STUDENT_STATUS,
              f"{len(student_rows)} {dict(Counter(row.status for row in student_rows))}")
        check("no Pilot rows in school 4",
              db.query(func.count(LeaveRequest.leave_id))
              .filter(LeaveRequest.school_id == school_id, LeaveRequest.requester_type == "Pilot")
              .scalar()
              == 0,
              "0 Pilot")
        check("no Cancelled status", not any(row.status == "Cancelled" for row in rows))
        check("all rows active", all(row.is_active for row in rows))

        bad_dates = [
            row.leave_id for row in rows
            if not (START_DATE <= row.from_date <= row.to_date <= END_DATE)
        ]
        check("date ranges inside 19 Jun - 19 Dec 2026", not bad_dates, f"{len(bad_dates)} invalid")
        bad_reason = [
            row.leave_id for row in rows
            if not (row.reason or "").strip() or len(row.reason) > 255
        ]
        check("reasons non-empty and within 255 chars", not bad_reason, f"{len(bad_reason)} invalid")
        bad_types = [
            row.leave_id for row in rows
            if row.leave_type not in ALLOWED_LEAVE_TYPES or len(row.leave_type or "") > 30
        ]
        check("leave types from supported UI set", not bad_types, f"{len(bad_types)} invalid")
        check("attachment_url left unset on seed rows", all(row.attachment_url is None for row in rows))

        # Staff identity binding
        staff_by_id = {item["staff_id"]: item for item in ctx["teachers"] + ctx["staff_members"]}
        bad_staff = []
        for row in staff_rows:
            if row.staff_id is None or row.staff_id not in staff_by_id:
                bad_staff.append(row.leave_id)
                continue
            person = staff_by_id[row.staff_id]
            if person["requester_type"] != row.requester_type or person["name"] != row.requester_name:
                bad_staff.append(row.leave_id)
            if row.student_id is not None:
                bad_staff.append(row.leave_id)
        check(
            "staff rows bound to existing linked staff_id + requester type/name",
            not bad_staff,
            f"{len(bad_staff)} invalid",
        )
        check(
            "all 22 linked teachers/staff represented",
            {row.staff_id for row in staff_rows} == set(staff_by_id),
            f"{len({row.staff_id for row in staff_rows})}/{len(staff_by_id)}",
        )

        # Student identity + parent binding
        students_by_id = {
            student["student_id"]: student
            for klass in ctx["classes"]
            for student in klass["students"]
        }
        bad_students = []
        for row in student_rows:
            if row.student_id is None or row.student_id not in students_by_id:
                bad_students.append(row.leave_id)
                continue
            student = students_by_id[row.student_id]
            if row.requester_name != student["name"]:
                bad_students.append(row.leave_id)
            if row.staff_id is not None:
                bad_students.append(row.leave_id)
            if not (
                db.query(ParentStudent)
                .filter(
                    ParentStudent.student_id == row.student_id,
                    ParentStudent.parent_id == student["parent_id"],
                )
                .first()
            ):
                bad_students.append(row.leave_id)
        check(
            "student rows bound to verified student_id + parent link",
            not bad_students,
            f"{len(bad_students)} invalid",
        )
        check(
            "80 distinct students across 10 parent-linked classes",
            len({row.student_id for row in student_rows}) == len(ctx["classes"]) * STUDENTS_PER_CLASS
            and len(ctx["classes"]) == 10
            and {students_by_id[row.student_id]["class_id"] for row in student_rows if row.student_id in students_by_id}
            == {klass["class_id"] for klass in ctx["classes"]},
            f"students={len({row.student_id for row in student_rows})} classes={len(ctx['classes'])}",
        )
        class_counts = Counter(
            students_by_id[row.student_id]["class_id"]
            for row in student_rows
            if row.student_id in students_by_id
        )
        check(
            "12 student requests per parent-linked class",
            all(count == 12 for count in class_counts.values()) and len(class_counts) == 10,
            f"{dict(sorted(class_counts.items()))}",
        )

        # Monthly distribution
        staff_by_month = Counter(_month_key(row.from_date) for row in staff_rows)
        student_by_month = Counter(_month_key(row.from_date) for row in student_rows)
        check(
            "staff monthly distribution 6/10/11/10/9/8/6",
            all(staff_by_month.get(month, 0) == STAFF_MONTHLY_COUNTS[month] for month in MONTHS),
            f"{ {month: staff_by_month.get(month, 0) for month in MONTHS} }",
        )
        check(
            "student monthly distribution 12/20/22/20/18/16/12",
            all(student_by_month.get(month, 0) == STUDENT_MONTHLY_COUNTS[month] for month in MONTHS),
            f"{ {month: student_by_month.get(month, 0) for month in MONTHS} }",
        )

        # Scenarios
        holiday_hits: set[dt.date] = set()
        weekend_hits = 0
        month_boundary = 0
        multi_day = 0
        single_day = 0
        for row in rows:
            if row.from_date != row.to_date:
                multi_day += 1
            else:
                single_day += 1
            if row.from_date.month != row.to_date.month:
                month_boundary += 1
            cursor = row.from_date
            while cursor <= row.to_date:
                if cursor in ctx["holidays"]:
                    holiday_hits.add(cursor)
                if cursor.weekday() >= 5:
                    weekend_hits += 1
                cursor += dt.timedelta(days=1)
        check(
            "all 9 school holidays spanned by leave requests",
            holiday_hits == set(ctx["holidays"]),
            f"{len(holiday_hits)}/{len(ctx['holidays'])}",
        )
        check(
            "weekend, month-boundary, single-day, multi-day scenarios present",
            weekend_hits > 0 and month_boundary > 0 and single_day > 0 and multi_day > 0,
            f"weekend={weekend_hits} boundary={month_boundary} single={single_day} multi={multi_day}",
        )

        # Chronology and audit actors
        bad_chrono = []
        reviewer_names: dict[int, str] = {}
        for row in rows:
            if row.created_at is None or row.modified_at is None:
                bad_chrono.append(row.leave_id)
                continue
            if not (START_TS <= row.created_at <= dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(minutes=5)):
                bad_chrono.append(row.leave_id)
            if row.modified_at < row.created_at:
                bad_chrono.append(row.leave_id)
            if row.status == "Pending":
                if row.review_remark is not None:
                    bad_chrono.append(row.leave_id)
                if row.modified_by != items_by_id.get(row.leave_id, {}).get("requester_user_id"):
                    bad_chrono.append(row.leave_id)
                if row.modified_at != row.created_at:
                    bad_chrono.append(row.leave_id)
            else:
                if not (row.review_remark or "").strip() or len(row.review_remark) > 500:
                    bad_chrono.append(row.leave_id)
                if row.modified_by not in ctx["reviewer_names"]:
                    bad_chrono.append(row.leave_id)
                if row.modified_at <= row.created_at:
                    bad_chrono.append(row.leave_id)
                reviewer_names[row.modified_by] = ctx["reviewer_names"][row.modified_by]
        check(
            "chronology + audit actors + non-empty review remarks valid",
            not bad_chrono,
            f"{len(bad_chrono)} issues: {bad_chrono[:3]}",
        )
        check(
            "both admin and subadmin reviewers represented",
            set(reviewer_names) == set(ctx["reviewer_names"]),
            f"{sorted(reviewer_names.values())}",
        )
        created_months = {_month_key(row.created_at) for row in rows if row.created_at}
        check(
            "application timestamps span all 7 months Jun-Dec 2026",
            created_months == set(MONTHS),
            f"{sorted(created_months)}",
        )
        reviewed_months = {_month_key(row.modified_at) for row in rows if row.status != "Pending" and row.modified_at}
        check(
            "decision timestamps span all 7 months Jun-Dec 2026",
            reviewed_months == set(MONTHS),
            f"{sorted(reviewed_months)}",
        )

        # Repository-facing reviewer derivation + ownership/mine views
        listed = repo.list_for_school(db, school_id, None)
        listed_by_id = {leave.leave_id: leave for leave in listed}
        check("admin list returns 180 school rows", len(listed) == TARGET_TOTAL, f"{len(listed)}")
        bad_reviewer_view = []
        reviewed_names_seen = set()
        for row in rows:
            item_view = listed_by_id.get(row.leave_id)
            if item_view is None:
                bad_reviewer_view.append(row.leave_id)
                continue
            if row.status == "Pending":
                if getattr(item_view, "reviewed_by", None) is not None or getattr(item_view, "reviewed_at", None) is not None:
                    bad_reviewer_view.append(row.leave_id)
            else:
                expected_name = ctx["reviewer_names"].get(row.modified_by)
                reviewed_names_seen.add(getattr(item_view, "reviewed_by", None))
                if getattr(item_view, "reviewed_by", None) != expected_name:
                    bad_reviewer_view.append(row.leave_id)
                if getattr(item_view, "reviewed_at", None) != row.modified_at:
                    bad_reviewer_view.append(row.leave_id)
        check(
            "reviewer names derived from audit actors (School Admin / Kavita Nair)",
            not bad_reviewer_view and reviewed_names_seen == {"School Admin", "Kavita Nair"},
            f"{sorted(str(name) for name in reviewed_names_seen)}",
        )

        bad_mine = []
        for person in ctx["teachers"] + ctx["staff_members"]:
            expected_ids = {
                row.leave_id
                for row in staff_rows
                if row.staff_id == person["staff_id"]
                and row.requester_type == person["requester_type"]
            }
            mine = repo.list_for_requester_names(
                db,
                school_id,
                [],
                [person["requester_type"]],
                staff_id=person["staff_id"],
            )
            if {row.leave_id for row in mine} != expected_ids:
                bad_mine.append(f"staff {person['staff_id']}")
        check(
            "staff/teacher /leave/mine shows only own staff_id rows",
            not bad_mine,
            f"{len(bad_mine)} mismatches: {bad_mine[:3]}",
        )

        parent_children: dict[int, list[dict]] = defaultdict(list)
        for klass in ctx["classes"]:
            for student in klass["students"]:
                parent_children[student["parent_id"]].append(student)
        bad_parent_mine = []
        for parent_id, children in parent_children.items():
            child_ids = repo.child_student_ids_of_parent(db, school_id, parent_id)
            child_names = repo.child_names_of_parent(db, school_id, parent_id)
            expected_ids = {
                row.leave_id
                for row in student_rows
                if row.student_id in {child["student_id"] for child in children}
            }
            mine = repo.list_for_requester_names(
                db,
                school_id,
                child_names,
                ["Student"],
                student_ids=child_ids,
                staff_id=None,
            )
            if {row.leave_id for row in mine} != expected_ids:
                bad_parent_mine.append(parent_id)
        check(
            "parent /leave/mine shows only verified own-child rows",
            not bad_parent_mine,
            f"{len(bad_parent_mine)} mismatches",
        )

        # Notifications + deliveries generated by the Student workflow
        expected_events = {
            f"leave:{row.leave_id}:submitted" for row in student_rows
        } | {
            f"leave:{row.leave_id}:{'approved' if row.status == 'Approved' else 'rejected'}"
            for row in student_rows
            if row.status in ("Approved", "Rejected")
        }
        all_school4_leave_notes = (
            db.query(ParentNotification)
            .filter(
                ParentNotification.school_id == school_id,
                ParentNotification.source_module == "leave",
            )
            .order_by(ParentNotification.notification_id)
            .all()
        )
        actual_events = {note.source_event_key for note in all_school4_leave_notes}
        check(
            "student workflow notifications match expected events",
            actual_events == expected_events
            and len(all_school4_leave_notes) == len(expected_events),
            f"{len(all_school4_leave_notes)} rows / {len(expected_events)} expected",
        )
        student_by_id_all = {row.student_id: row for row in student_rows if row.student_id}
        bad_notes = []
        for note in all_school4_leave_notes:
            try:
                _, leave_id, event_type = note.source_event_key.split(":")
                leave_id = int(leave_id)
            except Exception:
                bad_notes.append(note.notification_id)
                continue
            row = rows_by_id.get(leave_id)
            if row is None or row.requester_type != "Student":
                bad_notes.append(note.notification_id)
                continue
            student = students_by_id.get(row.student_id)
            if student is None:
                bad_notes.append(note.notification_id)
                continue
            if (
                note.category != "leave"
                or note.source_module != "leave"
                or note.deep_link != "/parent/leave"
                or note.recipient_user_id != student["parent_user_id"]
                or note.parent_id != student["parent_id"]
                or note.student_id != row.student_id
            ):
                bad_notes.append(note.notification_id)
                continue
            expected_title = {
                "submitted": "Leave request submitted",
                "approved": "Leave request approved",
                "rejected": "Leave request rejected",
            }[event_type]
            if note.title != expected_title:
                bad_notes.append(note.notification_id)
            if event_type == "submitted" and row.status != "Pending":
                pass
            if event_type != "submitted" and row.status == "Pending":
                bad_notes.append(note.notification_id)
        check(
            "notification content/recipient/student binding valid",
            not bad_notes,
            f"{len(bad_notes)} invalid",
        )
        note_ids = [note.notification_id for note in all_school4_leave_notes]
        deliveries = (
            db.query(ParentNotificationDelivery)
            .filter(ParentNotificationDelivery.notification_id.in_(note_ids))
            .order_by(ParentNotificationDelivery.delivery_id)
            .all()
            if note_ids
            else []
        )
        deliveries_by_note: dict[int, list[ParentNotificationDelivery]] = defaultdict(list)
        for delivery in deliveries:
            deliveries_by_note[delivery.notification_id].append(delivery)
        missing_in_app = [
            note_id
            for note_id in note_ids
            if not any(
                d.channel == "in_app" and d.status == "delivered"
                for d in deliveries_by_note.get(note_id, [])
            )
        ]
        check(
            "every notification has an in_app delivered row",
            not missing_in_app and len(deliveries) >= len(note_ids),
            f"notes={len(note_ids)} deliveries={len(deliveries)}",
        )
        manifest_note_ids = {int(value) for value in created.get("notification_ids", [])}
        manifest_delivery_ids = {int(value) for value in created.get("delivery_ids", [])}
        check(
            "manifest tracks all notification and delivery rows",
            manifest_note_ids == set(note_ids) and manifest_delivery_ids == {d.delivery_id for d in deliveries},
            f"notes {len(manifest_note_ids)}/{len(note_ids)} deliveries "
            f"{len(manifest_delivery_ids)}/{len(deliveries)}",
        )
        staff_leave_ids = {row.leave_id for row in staff_rows}
        staff_note_hits = []
        for note in all_school4_leave_notes:
            parts = note.source_event_key.split(":")
            if (
                len(parts) >= 2
                and parts[0] == "leave"
                and parts[1].isdigit()
                and int(parts[1]) in staff_leave_ids
            ):
                staff_note_hits.append(note.notification_id)
        check(
            "no notifications generated for staff leave rows",
            not staff_note_hits,
            f"{len(staff_note_hits)} staff notifications",
        )

        # Baseline preservation checks
        baseline = manifest.get("baseline", {})
        current_school4 = {
            "leave_requests": baseline_leave_count,
            "users": db.query(func.count(User.user_id)).filter(User.school_id == school_id).scalar() or 0,
            "staff_active": db.query(func.count(Staff.staff_id))
            .filter(Staff.school_id == school_id, Staff.is_active.is_(True))
            .scalar()
            or 0,
            "parents_active": db.query(func.count(Parent.parent_id))
            .filter(Parent.school_id == school_id, Parent.is_active.is_(True))
            .scalar()
            or 0,
            "parent_student_links": db.query(func.count(ParentStudent.id))
            .join(Parent, Parent.parent_id == ParentStudent.parent_id)
            .filter(Parent.school_id == school_id)
            .scalar()
            or 0,
            "students_active": db.query(func.count(Student.student_id))
            .filter(Student.school_id == school_id, Student.is_active.is_(True))
            .scalar()
            or 0,
            "classes": db.query(func.count(SchoolClass.class_id))
            .filter(SchoolClass.school_id == school_id)
            .scalar()
            or 0,
            "holidays": db.query(func.count(Holiday.holiday_id))
            .filter(Holiday.school_id == school_id)
            .scalar()
            or 0,
            "student_attendance": db.query(func.count(Attendance.attendance_id))
            .join(Student, Student.student_id == Attendance.student_id)
            .filter(Student.school_id == school_id)
            .scalar()
            or 0,
            "staff_attendance": db.query(func.count(StaffAttendance.attendance_id))
            .filter(StaffAttendance.school_id == school_id)
            .scalar()
            or 0,
        }
        baseline_school4 = dict(baseline.get("school4", {}))
        # leave_requests necessarily changes by exactly the rows created.
        baseline_school4["leave_requests"] = baseline_leave_count
        check(
            "master/attendance counts unchanged from baseline",
            current_school4 == baseline_school4,
            f"{current_school4}",
        )
        legacy = _legacy_fingerprint(db)
        check(
            "legacy non-school-4 leave rows unchanged",
            legacy == baseline.get("legacy_leave_requests"),
            f"count={legacy['count']} sha={legacy['sha256'][:12]}",
        )

        width = max(len(name) for name, _, _ in results)
        failed = 0
        for name, ok, detail in results:
            if not ok:
                failed += 1
            print(f"  [{'PASS' if ok else 'FAIL'}] {name:<{width}} {detail}")
        print(
            f"Leave verify: {len(results) - failed}/{len(results)} passed; "
            f"manifest={manifest['run_id']}"
        )
        if failed:
            raise SystemExit(1)
        return True


# ---------------------------------------------------------------------------
# cleanup (scoped to one run manifest)
# ---------------------------------------------------------------------------

def cleanup(run_id: str, database_url: str | None = None) -> dict:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings

        url = settings.DATABASE_URL
    _require_seed_gate(url)
    path = manifest_path(run_id)
    if not path.exists():
        raise SystemExit(f"Manifest not found for run_id={run_id}: {path}")
    manifest = json.loads(path.read_text())
    if manifest.get("cleaned_at"):
        raise SystemExit(
            f"Run {run_id} was already cleaned at {manifest['cleaned_at']}; nothing to do."
        )
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)
    school_id = int(manifest["school_id"])
    leave_ids = [int(value) for value in manifest.get("created", {}).get("leave_ids", [])]
    manifest_note_ids = {
        int(value) for value in manifest.get("created", {}).get("notification_ids", [])
    }
    summary = {
        "run_id": run_id,
        "deleted": {
            "parent_notification_deliveries": 0,
            "parent_notifications": 0,
            "leave_requests": 0,
        },
        "already_missing": [],
        "warnings": [],
    }

    with SessionLocal() as db:
        school = db.query(School).filter(School.school_id == school_id).first()
        if school is None:
            raise SystemExit(f"School {school_id} not found; aborting cleanup.")
        log(f"Cleaning run {run_id} for {school.name!r} (school_id={school_id})")

        leaves = (
            db.query(LeaveRequest)
            .filter(LeaveRequest.leave_id.in_(leave_ids))
            .order_by(LeaveRequest.leave_id)
            .all()
            if leave_ids
            else []
        )
        foreign_leaves = [row.leave_id for row in leaves if row.school_id != school_id]
        if foreign_leaves:
            raise SystemExit(
                f"Manifest contains leave ids from another school: {foreign_leaves[:5]}; aborting."
            )
        present_leave_ids = {row.leave_id for row in leaves}
        summary["already_missing"] = sorted(set(leave_ids) - present_leave_ids)

        event_keys = [
            f"leave:{leave_id}:{event}"
            for leave_id in leave_ids
            for event in ("submitted", "approved", "rejected")
        ]
        notes = (
            db.query(ParentNotification)
            .filter(
                ParentNotification.school_id == school_id,
                ParentNotification.source_module == "leave",
                ParentNotification.source_event_key.in_(event_keys),
            )
            .order_by(ParentNotification.notification_id)
            .all()
            if event_keys
            else []
        )
        note_ids = {note.notification_id for note in notes} | manifest_note_ids
        if note_ids:
            tracked_notes = (
                db.query(ParentNotification)
                .filter(ParentNotification.notification_id.in_(sorted(note_ids)))
                .all()
            )
            foreign_notes = [
                note.notification_id for note in tracked_notes if note.school_id != school_id
            ]
            if foreign_notes:
                raise SystemExit(
                    f"Manifest contains notification ids from another school: "
                    f"{foreign_notes[:5]}; aborting."
                )
            present_note_ids = {note.notification_id for note in tracked_notes}
        else:
            present_note_ids = set()

        deliveries = (
            db.query(ParentNotificationDelivery)
            .filter(ParentNotificationDelivery.notification_id.in_(sorted(present_note_ids)))
            .order_by(ParentNotificationDelivery.delivery_id)
            .all()
            if present_note_ids
            else []
        )
        foreign_deliveries = [
            delivery.delivery_id
            for delivery in deliveries
            if delivery.school_id != school_id
        ]
        if foreign_deliveries:
            raise SystemExit(
                f"Notification deliveries reference another school: "
                f"{foreign_deliveries[:5]}; aborting."
            )
        delivery_ids = [delivery.delivery_id for delivery in deliveries]
        note_ids_to_delete = sorted(present_note_ids)

        # FK-safe order: deliveries -> notifications -> leave requests.
        if delivery_ids:
            summary["deleted"]["parent_notification_deliveries"] = (
                db.query(ParentNotificationDelivery)
                .filter(
                    ParentNotificationDelivery.delivery_id.in_(delivery_ids),
                    ParentNotificationDelivery.school_id == school_id,
                )
                .delete(synchronize_session=False)
            )
        if note_ids_to_delete:
            summary["deleted"]["parent_notifications"] = (
                db.query(ParentNotification)
                .filter(
                    ParentNotification.notification_id.in_(note_ids_to_delete),
                    ParentNotification.school_id == school_id,
                )
                .delete(synchronize_session=False)
            )
        if leave_ids:
            summary["deleted"]["leave_requests"] = (
                db.query(LeaveRequest)
                .filter(
                    LeaveRequest.leave_id.in_(leave_ids),
                    LeaveRequest.school_id == school_id,
                )
                .delete(synchronize_session=False)
            )
        db.commit()

    summary["cleaned_at"] = (
        dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    )
    manifest["cleaned_at"] = summary["cleaned_at"]
    manifest["cleanup_summary"] = summary
    path.write_text(json.dumps(manifest, indent=2, default=str))
    log(f"Cleanup summary: {json.dumps(summary, default=str)}")
    return summary
