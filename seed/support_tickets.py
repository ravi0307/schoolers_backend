"""Idempotent Contact Support fixtures for Teresa Convent School (school_id=4).

Scope: Teresa Convent School only. Creates support tickets and their
conversation messages for the real support implementation:

    support_tickets
    support_ticket_messages

Coverage:
  * Historical window 20 Dec 2025 .. 20 Nov 2026: 180 tickets spread over
    every calendar month in that window.
  * Current window 21 Nov 2026 .. 20 Dec 2026: 30 tickets, mixed statuses.
  * 210 tickets total; multi-turn conversations (1 .. 12 messages).

Only records that the actual implementation supports are created. The system
has no priority column, no assignee/assignment relation, no internal-note
visibility, no status-transition history table, no SLA and no reopen history,
so none of those are fabricated here.

Reused master data (never created or changed):
  * School 4 "Teresa convent School".
  * Admin user 354 (sunny.gupta) and Sub-Admin user 380 (kavita.nair), the two
    accounts that can open a ticket for this school.
  * Master users 272 (ravi) and 381 (master), the support responders.

Idempotency: the plan is deterministic (fixed RNG seed and fixed timestamps),
and each ticket has a natural key of (school_id, subject, created_at). A
re-run reuses any ticket already present for that key and only inserts the
missing ones, inside one transaction. Ownership is tracked in a JSON manifest
under seed/manifests/ so cleanup deletes only rows this process created.

CLI (registered in seed/run.py):
    python -m seed.run support-tickets --dry-run
    ALLOW_SUPPORT_SEED=true python -m seed.run support-tickets
    python -m seed.run support-tickets --verify
    ALLOW_SUPPORT_SEED=true python -m seed.run support-tickets --cleanup <run_id>
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import os
import random
import re
import sys
import time
import uuid
from pathlib import Path

from sqlalchemy import delete, func
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.models import (  # noqa: E402
    School,
    Staff,
    SupportTicket,
    SupportTicketMessage,
    User,
)
from seed.db import make_engine  # noqa: E402

SCHOOL_NAME = "Teresa convent School"
SCHOOL_ID = 4
SEED = 20261220
RUN_PREFIX = "sup-"
MANIFEST_DIR = ROOT / "seed" / "manifests"

# Fixed "now" for the current window: 20 Dec 2026, 20:00 local. Every
# generated timestamp stays strictly before this.
NOW = dt.datetime(2026, 12, 20, 20, 0, 0)

ADMIN_USER_ID = 354       # sunny.gupta (role admin, school 4)
SUBADMIN_USER_ID = 380    # kavita.nair (role subadmin, school 4)
MASTER_USER_IDS = (272, 381)  # ravi, master

HISTORICAL_COUNT = 180
CURRENT_COUNT = 30
TOTAL_COUNT = HISTORICAL_COUNT + CURRENT_COUNT

# The eight categories the Raise form offers (backend stores a free-form
# varchar, but reusing the UI's list keeps the create form and filter aligned).
CATEGORIES = [
    "General",
    "Dues",
    "Activation",
    "Fees",
    "Attendance",
    "Login & Access",
    "Academics",
    "Technical Issue",
]

# Exact category split across all 210 tickets.
CATEGORY_PLAN = {
    "General": 42,
    "Attendance": 32,
    "Fees": 32,
    "Dues": 25,
    "Login & Access": 25,
    "Academics": 21,
    "Technical Issue": 17,
    "Activation": 16,
}
# Historical/current split of the same totals.
HIST_CATEGORY_PLAN = {
    "General": 36,
    "Attendance": 27,
    "Fees": 27,
    "Dues": 21,
    "Login & Access": 21,
    "Academics": 18,
    "Technical Issue": 15,
    "Activation": 15,
}
CURRENT_CATEGORY_PLAN = {
    "General": 6,
    "Attendance": 5,
    "Fees": 5,
    "Dues": 4,
    "Login & Access": 4,
    "Academics": 3,
    "Technical Issue": 2,
    "Activation": 1,
}

# Status distribution (the only five statuses the schema supports).
HIST_RESOLVED_STATUS = {"Completed": 108, "Cancelled": 27}   # 135 across Dec'25..Aug'26
HIST_MIXED_STATUS = {                                        # 45 across Sep..Nov'26
    "Completed": 9,
    "Cancelled": 4,
    "In progress": 15,
    "Assigned": 9,
    "Open": 8,
}
CURRENT_STATUS_PLAN = {
    "Open": 6,
    "In progress": 7,
    "Assigned": 5,
    "Completed": 8,
    "Cancelled": 4,
}

# Historical months: 15 tickets each. Dec 2025 starts on the 20th; Nov 2026
# stops on the 20th so the current window owns the last 30 days.
HIST_MONTHS = [(2025, 12, 20, 31)] + [
    (2026, m, 1, 20 if m == 11 else calendar.monthrange(2026, m)[1])
    for m in range(1, 12)
]

# Existing school-4 image files served by the schools upload route. These are
# references only; the seeder never uploads or writes files.
ATTACHMENT_URLS = [
    "/api/v1/schools/4/uploads/image_20261211_090223_291615.jpg",
    "/api/v1/schools/4/uploads/image_20261216_060356_903284.png",
    "/api/v1/schools/4/uploads/image_20261216_060519_024425.png",
    "/api/v1/schools/4/uploads/image_20261216_060519_045370.png",
    "/api/v1/schools/4/uploads/image_20261216_060519_057215.png",
    "/api/v1/schools/4/uploads/image_20261216_060519_069622.png",
    "/api/v1/schools/4/uploads/image_20261216_060519_084114.png",
    "/api/v1/schools/4/uploads/image_20261216_060519_104216.png",
]

TOPIC = {
    "General": "the school profile and portal settings",
    "Dues": "the dues reminder list",
    "Activation": "the account activation email",
    "Fees": "the fee invoice and receipts",
    "Attendance": "the class attendance register",
    "Login & Access": "the school admin login",
    "Academics": "the timetable and examination setup",
    "Technical Issue": "the portal page you reported",
}

FIX_DETAIL = {
    "General": "A stale profile cache was serving the old details; it has been refreshed.",
    "Dues": "The reminder job had skipped one batch; we re-ran it for the affected classes.",
    "Activation": "The activation link had expired and the mail queue was retrying an old token; a fresh link has been issued.",
    "Fees": "The invoice total was recalculated after a late concession entry; the corrected invoice is now visible.",
    "Attendance": "The attendance rows for that date were not linked to the active academic year; they have been re-linked.",
    "Login & Access": "A stale session lock was holding the admin account; the lock was cleared.",
    "Academics": "The timetable slot was saved against an inactive period; it has been moved to the active period.",
    "Technical Issue": "A failing background job was blocking the page; it has been restarted and the page loads again.",
}

# (subject, opening body) per category.
ISSUES = {
    "General": [
        ("How do I update the school profile details?",
         "We need to correct the school address and contact number shown on the portal. Where can we update these details?"),
        ("Need help adding a second contact person",
         "We want a second contact number to appear on the school profile. Is that supported from the admin account?"),
        ("Where can I download the school information report?",
         "I need a copy of the school profile and settings for our records. Is there a report or export available?"),
        ("Portal shows an old school name in one place",
         "Most screens show the current name, but one page still shows the previous school name. Can you check this?"),
        ("How to change the academic year label?",
         "Our academic year label looks wrong on a few screens. Please guide us on the correct place to update it."),
        ("Request for a walkthrough of the admin portal",
         "We have new office staff joining next week. Could you share a short walkthrough of the main admin screens?"),
    ],
    "Dues": [
        ("Dues reminder list is missing a class",
         "The dues reminder list does not include Class 7A even though those students have pending dues. Please check."),
        ("Dues reminder went to the wrong contact",
         "One parent received a dues reminder even though the payment was already recorded. Can you verify the recipient list?"),
        ("How do I resend a dues reminder?",
         "A parent says they did not receive the reminder. Is there a way to resend it for a single student?"),
        ("Dues summary total does not match the class list",
         "The dues summary shows a different total than the per-class list. Could you check which figure is correct?"),
        ("Reminder schedule for the next term",
         "We want reminders to go out three days before the due date next term. Is that configurable?"),
        ("Duplicate dues reminder received",
         "A parent received the same reminder twice within an hour. Please check the reminder job."),
    ],
    "Activation": [
        ("Activation email not received",
         "A newly added staff member has not received the activation email. Please check whether it was sent."),
        ("Activation link shows expired",
         "The activation link in the email says it has expired even though it was opened the same day. Please help."),
        ("Parent account stuck on pending activation",
         "One parent cannot log in because the account still shows pending activation. Can you re-send the link?"),
        ("Activation email went to spam",
         "Several parents found the activation email in spam. Is there something we can do to improve delivery?"),
        ("Need to reactivate a deactivated account",
         "We deactivated a staff account by mistake. What is the correct way to reactivate it?"),
        ("Activation status not updating after click",
         "The parent clicked the activation link and set a password, but the status still shows pending. Please check."),
    ],
    "Fees": [
        ("Fee invoice total looks incorrect",
         "The invoice for Class 5B shows a total that does not match the fee heads. Please verify the calculation."),
        ("Receipt is not downloading",
         "When I click download on a fee receipt, the page shows an error. This happens for several students."),
        ("Payment recorded but invoice still shows unpaid",
         "A parent paid yesterday and the payment is visible, but the invoice still shows unpaid. Please reconcile."),
        ("Need to apply a concession to one student",
         "We approved a concession for one student after the invoice was generated. How should we apply it?"),
        ("Fee report export fails",
         "The fee report export button returns an error for the current month. Could you check the export job?"),
        ("Wrong due date on generated invoices",
         "Invoices generated this week show last month's due date. Please confirm the correct date and fix the batch."),
    ],
    "Attendance": [
        ("Attendance for a date is not showing",
         "The attendance we marked for Class 6A yesterday is not visible today. Please check what happened."),
        ("Attendance register shows students from another class",
         "The register for Class 8B includes two students who were moved to another section. Please correct the list."),
        ("Cannot mark attendance for a new student",
         "A student joined this week but does not appear in the attendance register. Please help us add them."),
        ("Attendance summary counts are off by one",
         "The monthly summary shows one extra present day for a student. Could you check the calculation?"),
        ("Teacher says saved attendance was overwritten",
         "A teacher saved attendance in the morning and found it changed later. Please check the edit history."),
        ("Half-day attendance not reflected in the report",
         "We marked a student as half-day but the report counts it as absent. Is half-day supported in the summary?"),
    ],
    "Login & Access": [
        ("Unable to log in to the admin account",
         "The admin login keeps returning to the sign-in page after entering the password. Please help us regain access."),
        ("Password reset link does not arrive",
         "We requested a password reset for the sub-admin account but no email arrived. Please check."),
        ("Sub-admin cannot see the support menu",
         "A sub-admin account can log in but some menus are missing. Please confirm the expected permissions."),
        ("Session expires too quickly",
         "Office staff are signed out after a short time while entering data. Can the session duration be adjusted?"),
        ("Two-factor code is rejected",
         "The two-factor code is rejected even when entered immediately. Please check the time sync on the account."),
        ("Locked out after several attempts",
         "A staff member mistyped the password a few times and is now locked out. How can we unlock the account?"),
    ],
    "Academics": [
        ("Timetable slot is not visible for a class",
         "One period is missing from the Class 9A timetable even though it was saved. Please check."),
        ("Exam schedule shows the wrong date",
         "The examination schedule for Term 1 shows a date that was changed last week. Please refresh the setup."),
        ("Cannot add a new subject to the timetable",
         "We added a subject but it does not appear when building the timetable. Please help."),
        ("Marks entry page is blank for one exam",
         "The marks entry page loads but shows no students for one examination. Please check the setup."),
        ("Timetable clash between two teachers",
         "Two teachers are scheduled in the same slot for different classes. Can you help resolve the clash?"),
        ("Exam results not visible to parents",
         "Results were published but parents still see them as pending. Please check the publication step."),
    ],
    "Technical Issue": [
        ("Page keeps loading forever",
         "The reports page spins indefinitely and never loads. This started this morning for all admin users."),
        ("Error when opening student list",
         "Opening the student list shows a generic error. Other pages work fine. Please check the service."),
        ("Export to PDF fails with an error",
         "Downloading a PDF report fails after a few seconds. Please check whether the export job is healthy."),
        ("Slow performance during peak hours",
         "The portal becomes very slow between 9 and 11 in the morning. Please check the server load."),
        ("Attachment upload fails",
         "Uploading a small screenshot to a broadcast fails with a network error. Please check the upload service."),
        ("Blank screen after login",
         "After signing in, the dashboard is blank until we refresh. Please check whether a recent change caused this."),
    ],
}

SUPPORT_ACK = (
    "Thanks for reporting this. I'm checking {topic} now and will update you here."
)
SUPPORT_INFO = (
    "Could you share the exact date and the class or reference where you saw this "
    "on {topic}? Please do not send passwords or full payment details."
)
SUPPORT_PROGRESS = (
    "We have reproduced the issue on {topic} and are applying a fix. "
    "I will confirm here once it is deployed."
)
SUPPORT_RESOLVED = (
    "We found the cause on {topic}. {fix} Please refresh and check again; "
    "I am marking this ticket as completed."
)
SUPPORT_CANCELLED = (
    "As discussed, we are closing this ticket. You can raise a new one any time "
    "if the issue returns."
)
REQUESTER_INFO = (
    "Thanks. This happened on {date}. I have attached what I see on screen."
)
REQUESTER_FOLLOWUP = (
    "Any update on this? It is still happening for us today."
)
REQUESTER_THANKS = (
    "Thanks for the quick response. That helps us plan the office work."
)
REQUESTER_CONFIRM = (
    "That worked, thank you. I can see the update now."
)


def log(msg: str) -> None:
    print(f"[support-seed] {msg}", flush=True)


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
    if os.environ.get("ALLOW_SUPPORT_SEED") != "true":
        raise SystemExit(
            "Refusing to write. Set ALLOW_SUPPORT_SEED=true to confirm this "
            "local/development seed run."
        )


def manifest_path(run_id: str) -> Path:
    if not re.match(r"^sup-[A-Za-z0-9-]+$", run_id or ""):
        raise SystemExit(f"Invalid run_id: {run_id!r}")
    return MANIFEST_DIR / f"{run_id}.json"


def _write_manifest(path: Path, manifest: dict) -> None:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    with path.open("x") as handle:
        handle.write(json.dumps(manifest, indent=2, default=str))


def _update_manifest(path: Path, manifest: dict) -> None:
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temp_path.write_text(json.dumps(manifest, indent=2, default=str))
    temp_path.replace(path)


def _load_manifest(run_id: str) -> dict:
    path = manifest_path(run_id)
    if not path.exists():
        raise SystemExit(f"Manifest not found: {path}")
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise SystemExit(f"Invalid manifest {path}: {error}")


def _resolve_name(session, user_id: int) -> str:
    """Mirror services.support_service.repository.author_name."""
    row = session.query(User).filter(User.user_id == user_id).first()
    if row is None:
        raise SystemExit(f"User {user_id} not found")
    if row.linked_person_id and row.role != "parent":
        person = (
            session.query(Staff)
            .filter(Staff.staff_id == row.linked_person_id)
            .first()
        )
        if person is not None and person.name:
            return person.name
    return row.username


def _validate_actors(session, school_name: str) -> dict:
    school = session.query(School).filter(School.school_id == SCHOOL_ID).first()
    if school is None:
        raise SystemExit(f"School {SCHOOL_ID} not found")
    if school_name.lower() not in school.name.lower():
        raise SystemExit(
            f"School name mismatch: expected {school_name!r}, found {school.name!r}"
        )

    admin = session.query(User).filter(User.user_id == ADMIN_USER_ID).first()
    subadmin = session.query(User).filter(User.user_id == SUBADMIN_USER_ID).first()
    if admin is None or admin.role != "admin" or admin.school_id != SCHOOL_ID:
        raise SystemExit(f"User {ADMIN_USER_ID} is not an admin of school {SCHOOL_ID}")
    if subadmin is None or subadmin.role != "subadmin" or subadmin.school_id != SCHOOL_ID:
        raise SystemExit(f"User {SUBADMIN_USER_ID} is not a subadmin of school {SCHOOL_ID}")

    masters = []
    for uid in MASTER_USER_IDS:
        user = session.query(User).filter(User.user_id == uid).first()
        if user is None or user.role != "master":
            raise SystemExit(f"User {uid} is not a master account")
        masters.append({"user_id": uid, "role": "master", "name": _resolve_name(session, uid)})

    return {
        "school_name": school.name,
        "admin": {
            "user_id": ADMIN_USER_ID,
            "role": "admin",
            "name": _resolve_name(session, ADMIN_USER_ID),
        },
        "subadmin": {
            "user_id": SUBADMIN_USER_ID,
            "role": "subadmin",
            "name": _resolve_name(session, SUBADMIN_USER_ID),
        },
        "masters": masters,
    }


def _random_dt(rng: random.Random, start: dt.datetime, end: dt.datetime) -> dt.datetime:
    span = int((end - start).total_seconds())
    if span <= 0:
        return start.replace(microsecond=0)
    return (start + dt.timedelta(seconds=rng.randint(0, span))).replace(microsecond=0)


def _unique_dt(
    rng: random.Random,
    used: set,
    start: dt.datetime,
    end: dt.datetime,
) -> dt.datetime:
    for _ in range(5000):
        ts = _random_dt(rng, start, end)
        if ts not in used:
            used.add(ts)
            return ts
    raise RuntimeError("Could not find a unique timestamp")


def _status_list(plan: dict) -> list[str]:
    out: list[str] = []
    for status, count in plan.items():
        out.extend([status] * count)
    return out


def _category_list(plan: dict) -> list[str]:
    out: list[str] = []
    for category, count in plan.items():
        out.extend([category] * count)
    return out


def _message_count(rng: random.Random, status: str, category: str) -> int:
    if status == "Open":
        # Fresh tickets often have only the opening request; a few add a
        # follow-up from the same requester while support has not replied.
        return 1 if rng.random() < 0.72 else 2
    if status in ("Completed", "Cancelled"):
        # Resolved tickets end on a support message, so the count is even.
        choices = [2, 2, 4, 4, 4, 6, 6, 8, 10, 12]
        if category in ("Technical Issue", "Login & Access", "Fees"):
            choices += [6, 8, 10, 12]
        return rng.choice(choices)
    choices = [2, 3, 3, 4, 4, 5, 6, 6, 8, 10, 12]
    if category in ("Technical Issue", "Login & Access"):
        choices += [8, 10, 12]
    return rng.choice(choices)


def _roles(rng: random.Random, count: int, status: str) -> list[str]:
    if count == 1:
        return ["requester"]
    if status == "Open":
        return ["requester", "requester"]
    roles = ["requester"]
    for index in range(1, count):
        roles.append("master" if index % 2 == 1 else "requester")
    if status in ("Completed", "Cancelled"):
        # Guarantee the final turn is the support resolution/cancellation.
        roles[-1] = "master"
    return roles


def _message_times(
    rng: random.Random,
    created_at: dt.datetime,
    count: int,
) -> list[dt.datetime]:
    if count <= 1:
        return [created_at]
    available = max(0, int((NOW - created_at).total_seconds()) - 300)
    weights = [rng.uniform(0.6, 1.6) for _ in range(count - 1)]
    weight_total = sum(weights)
    desired = sum(rng.randint(30 * 60, 48 * 3600) for _ in range(count - 1))
    span = min(available, desired)
    times = [created_at]
    acc = 0.0
    for weight in weights:
        acc += span * weight / weight_total
        times.append(created_at + dt.timedelta(seconds=int(acc)))
    # Strictly ascending even after integer truncation.
    for index in range(1, len(times)):
        if times[index] <= times[index - 1]:
            times[index] = times[index - 1] + dt.timedelta(seconds=1)
    return times


def _message_body(
    rng: random.Random,
    category: str,
    role: str,
    index: int,
    count: int,
    status: str,
    created_at: dt.datetime,
) -> str:
    topic = TOPIC[category]
    is_last = index == count - 1
    if role == "master":
        if is_last and status == "Completed":
            return SUPPORT_RESOLVED.format(topic=topic, fix=FIX_DETAIL[category])
        if is_last and status == "Cancelled":
            return SUPPORT_CANCELLED
        if index == 1:
            return SUPPORT_ACK.format(topic=topic)
        return rng.choice(
            [
                SUPPORT_INFO.format(topic=topic),
                SUPPORT_PROGRESS.format(topic=topic),
                SUPPORT_ACK.format(topic=topic),
            ]
        )
    # Requester turns.
    if is_last and status == "Completed":
        return REQUESTER_CONFIRM
    if status == "Open" and index == 1:
        return rng.choice(
            [
                REQUESTER_FOLLOWUP,
                REQUESTER_INFO.format(date=created_at.strftime("%d %b %Y")),
            ]
        )
    return rng.choice(
        [
            REQUESTER_INFO.format(date=created_at.strftime("%d %b %Y")),
            REQUESTER_FOLLOWUP,
            REQUESTER_THANKS,
        ]
    )


def _attachments(rng: random.Random, role: str) -> list[str]:
    if role != "requester" or rng.random() >= 0.06:
        return []
    first = rng.choice(ATTACHMENT_URLS)
    if rng.random() < 0.2:
        second = rng.choice([url for url in ATTACHMENT_URLS if url != first])
        return [first, second]
    return [first]


def _make_ticket(
    rng: random.Random,
    actors: dict,
    category: str,
    status: str,
    created_at: dt.datetime,
) -> dict:
    creator = actors["admin"] if rng.random() < 0.68 else actors["subadmin"]
    subject, opening = rng.choice(ISSUES[category])
    count = _message_count(rng, status, category)
    roles = _roles(rng, count, status)
    times = _message_times(rng, created_at, count)

    messages = []
    for index, (role, when) in enumerate(zip(roles, times)):
        if role == "requester":
            user = creator
            body = opening if index == 0 else _message_body(
                rng, category, role, index, count, status, created_at
            )
        else:
            user = rng.choice(actors["masters"])
            body = _message_body(rng, category, role, index, count, status, created_at)
        messages.append(
            {
                "author_user_id": user["user_id"],
                "author_role": user["role"],
                "author_name": user["name"],
                "body": body,
                "attachments": _attachments(rng, role),
                "created_at": when,
            }
        )

    last = messages[-1]
    if status in ("Completed", "Cancelled"):
        closure = min(
            last["created_at"] + dt.timedelta(seconds=rng.randint(3600, 72 * 3600)),
            NOW - dt.timedelta(seconds=60),
        )
        if closure < last["created_at"]:
            closure = last["created_at"]
    else:
        closure = last["created_at"]

    return {
        "school_id": SCHOOL_ID,
        "created_by": creator["user_id"],
        "created_by_name": creator["name"],
        "subject": subject,
        "category": category,
        "status": status,
        "created_at": created_at,
        "modified_by": last["author_user_id"],
        "modified_at": closure,
        "messages": messages,
    }


def build_plan(session, school_name: str = SCHOOL_NAME) -> list[dict]:
    """Build the deterministic ticket plan (no writes)."""
    actors = _validate_actors(session, school_name)
    rng = random.Random(SEED)
    used: set[dt.datetime] = set()

    # Status pools.
    hist_resolved = _status_list(HIST_RESOLVED_STATUS)
    hist_mixed = _status_list(HIST_MIXED_STATUS)
    current_statuses = _status_list(CURRENT_STATUS_PLAN)
    random.Random(SEED + 1).shuffle(hist_resolved)
    random.Random(SEED + 2).shuffle(hist_mixed)
    random.Random(SEED + 3).shuffle(current_statuses)

    hist_categories = _category_list(HIST_CATEGORY_PLAN)
    current_categories = _category_list(CURRENT_CATEGORY_PLAN)
    random.Random(SEED + 4).shuffle(hist_categories)
    random.Random(SEED + 5).shuffle(current_categories)

    tickets: list[dict] = []

    # Historical: 15 per month, first nine months fully resolved, last three
    # months carry the lingering active tickets.
    status_cursor = 0
    category_cursor = 0
    for month_index, (year, month, day_min, day_max) in enumerate(HIST_MONTHS):
        if month_index < 9:
            month_statuses = hist_resolved[status_cursor:status_cursor + 15]
        else:
            month_statuses = hist_mixed[status_cursor - 135:status_cursor - 135 + 15]
        status_cursor += 15
        for status in month_statuses:
            created_at = _unique_dt(
                rng,
                used,
                dt.datetime(year, month, day_min, 8, 0),
                dt.datetime(year, month, day_max, 18, 0),
            )
            category = hist_categories[category_cursor]
            category_cursor += 1
            tickets.append(_make_ticket(rng, actors, category, status, created_at))

    # Current window: status-specific date buckets keep fresh Open tickets
    # recent and give resolved tickets time to close before NOW.
    buckets = {
        "Open": (dt.datetime(2026, 12, 15, 8, 0), dt.datetime(2026, 12, 20, 18, 0)),
        "In progress": (dt.datetime(2026, 11, 25, 8, 0), dt.datetime(2026, 12, 18, 18, 0)),
        "Assigned": (dt.datetime(2026, 11, 25, 8, 0), dt.datetime(2026, 12, 18, 18, 0)),
        "Completed": (dt.datetime(2026, 11, 21, 8, 0), dt.datetime(2026, 12, 12, 18, 0)),
        "Cancelled": (dt.datetime(2026, 11, 21, 8, 0), dt.datetime(2026, 12, 12, 18, 0)),
    }
    for index, status in enumerate(current_statuses):
        start, end = buckets[status]
        created_at = _unique_dt(rng, used, start, end)
        category = current_categories[index]
        tickets.append(_make_ticket(rng, actors, category, status, created_at))

    tickets.sort(key=lambda item: (item["created_at"], item["subject"]))
    return tickets


def _summarize_plan(tickets: list[dict]) -> dict:
    status_counts: dict[str, int] = {}
    category_counts: dict[str, int] = {}
    message_total = 0
    attachment_total = 0
    for ticket in tickets:
        status_counts[ticket["status"]] = status_counts.get(ticket["status"], 0) + 1
        category_counts[ticket["category"]] = category_counts.get(ticket["category"], 0) + 1
        message_total += len(ticket["messages"])
        attachment_total += sum(len(m["attachments"]) for m in ticket["messages"])
    return {
        "tickets": len(tickets),
        "messages": message_total,
        "attachments": attachment_total,
        "status": dict(sorted(status_counts.items())),
        "category": dict(sorted(category_counts.items())),
    }


def _existing_ticket(session, ticket: dict):
    return (
        session.query(SupportTicket)
        .filter(
            SupportTicket.school_id == ticket["school_id"],
            SupportTicket.subject == ticket["subject"],
            SupportTicket.created_at == ticket["created_at"],
        )
        .first()
    )


def _counts(session) -> dict:
    school4_tickets = (
        session.query(func.count(SupportTicket.ticket_id))
        .filter(SupportTicket.school_id == SCHOOL_ID)
        .scalar()
        or 0
    )
    school4_messages = (
        session.query(func.count(SupportTicketMessage.message_id))
        .join(SupportTicket, SupportTicket.ticket_id == SupportTicketMessage.ticket_id)
        .filter(SupportTicket.school_id == SCHOOL_ID)
        .scalar()
        or 0
    )
    school1_tickets = (
        session.query(func.count(SupportTicket.ticket_id))
        .filter(SupportTicket.school_id == 1)
        .scalar()
        or 0
    )
    return {
        "school4_tickets": school4_tickets,
        "school4_messages": school4_messages,
        "school1_tickets": school1_tickets,
    }


def run(
    dry_run: bool = False,
    school_name: str = SCHOOL_NAME,
    database_url: str | None = None,
) -> dict | None:
    start = time.time()
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings
        url = settings.DATABASE_URL
    if not dry_run:
        _require_seed_gate(url)

    engine = make_engine(url)
    Session = sessionmaker(bind=engine, autoflush=False, future=True)
    session = Session()
    try:
        plan = build_plan(session, school_name)
        summary = _summarize_plan(plan)
        log(
            f"Plan: {summary['tickets']} tickets "
            f"({HISTORICAL_COUNT} historical + {CURRENT_COUNT} current), "
            f"{summary['messages']} messages, {summary['attachments']} attachments"
        )
        log(f"  status:   {summary['status']}")
        log(f"  category: {summary['category']}")

        if dry_run:
            for ticket in plan[:5]:
                log(
                    f"  sample: {ticket['created_at']:%Y-%m-%d %H:%M} "
                    f"{ticket['status']:<12} {ticket['category']:<14} "
                    f"{len(ticket['messages'])} msg  {ticket['subject'][:48]}"
                )
            log("Dry run only; nothing was written.")
            return None

        baseline = _counts(session)
        created: list[dict] = []
        reused: list[dict] = []
        failed: list[dict] = []

        for ticket in plan:
            existing = _existing_ticket(session, ticket)
            if existing is not None:
                reused.append(
                    {
                        "ticket_id": existing.ticket_id,
                        "subject": ticket["subject"],
                        "created_at": ticket["created_at"].isoformat(),
                    }
                )
                continue
            try:
                row = SupportTicket(
                    school_id=ticket["school_id"],
                    created_by=ticket["created_by"],
                    created_by_name=ticket["created_by_name"],
                    subject=ticket["subject"],
                    category=ticket["category"],
                    status=ticket["status"],
                    created_at=ticket["created_at"],
                    modified_by=ticket["modified_by"],
                    modified_at=ticket["modified_at"],
                )
                session.add(row)
                session.flush()
                for message in ticket["messages"]:
                    session.add(
                        SupportTicketMessage(
                            ticket_id=row.ticket_id,
                            author_user_id=message["author_user_id"],
                            author_role=message["author_role"],
                            author_name=message["author_name"],
                            body=message["body"],
                            attachments=list(message["attachments"]),
                            created_at=message["created_at"],
                            modified_by=message["author_user_id"],
                            modified_at=message["created_at"],
                        )
                    )
                created.append(
                    {
                        "ticket_id": row.ticket_id,
                        "subject": ticket["subject"],
                        "category": ticket["category"],
                        "status": ticket["status"],
                        "created_at": ticket["created_at"].isoformat(),
                        "messages": len(ticket["messages"]),
                    }
                )
            except Exception as error:  # noqa: BLE001 - recorded in the manifest
                session.rollback()
                failed.append(
                    {
                        "subject": ticket["subject"],
                        "created_at": ticket["created_at"].isoformat(),
                        "error": f"{type(error).__name__}: {error}",
                    }
                )
                raise

        session.flush()
        after = _counts(session)

        run_id = f"{RUN_PREFIX}{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:10]}"
        manifest = {
            "run_id": run_id,
            "school_id": SCHOOL_ID,
            "school_name": school_name,
            "seed": SEED,
            "generated_at": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"),
            "baseline": baseline,
            "planned": summary,
            "created": {
                "ticket_ids": [entry["ticket_id"] for entry in created],
                "message_count": sum(entry["messages"] for entry in created),
                "tickets": created,
            },
            "reused": reused,
            "failed": failed,
            "summary": {
                "created": len(created),
                "reused": len(reused),
                "failed": len(failed),
                "school4_tickets_after": after["school4_tickets"],
                "school4_messages_after": after["school4_messages"],
            },
        }
        path = manifest_path(run_id)
        _write_manifest(path, manifest)
        session.commit()
        log(
            f"Run {run_id}: created={len(created)}, reused={len(reused)}, "
            f"failed={len(failed)}, school4_tickets_after={after['school4_tickets']}"
        )
        log(f"Manifest: {path}")
        log(f"Cleanup: ALLOW_SUPPORT_SEED=true python -m seed.run support-tickets --cleanup {run_id}")
        log(f"done in {time.time() - start:.2f}s")
        return manifest
    finally:
        session.close()


def verify(database_url: str | None = None, school_name: str = SCHOOL_NAME) -> bool:
    """Verify the seeded state against the deterministic plan."""
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings
        url = settings.DATABASE_URL
    engine = make_engine(url)
    Session = sessionmaker(bind=engine, autoflush=False, future=True)
    session = Session()
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    try:
        plan = build_plan(session, school_name)
        summary = _summarize_plan(plan)
        log(
            f"Expected plan: {summary['tickets']} tickets, "
            f"{summary['messages']} messages"
        )

        manifests = sorted(MANIFEST_DIR.glob(f"{RUN_PREFIX}*.json"))
        baseline_school1 = 2
        if manifests:
            latest_manifest = json.loads(manifests[-1].read_text())
            baseline_school1 = latest_manifest.get("baseline", {}).get("school1_tickets", baseline_school1)
        counts = _counts(session)
        check(
            "school 4 ticket count equals plan",
            counts["school4_tickets"] == summary["tickets"],
            f"db={counts['school4_tickets']} plan={summary['tickets']}",
        )
        check(
            "existing school 1 tickets untouched",
            counts["school1_tickets"] == baseline_school1,
            f"db={counts['school1_tickets']} baseline={baseline_school1}",
        )

        missing = 0
        mismatched = 0
        bad_order = 0
        bad_authors = 0
        bad_attachments = 0
        total_messages = 0
        for ticket in plan:
            row = _existing_ticket(session, ticket)
            if row is None:
                missing += 1
                continue
            if row.status != ticket["status"] or row.category != ticket["category"]:
                mismatched += 1
            messages = (
                session.query(SupportTicketMessage)
                .filter(SupportTicketMessage.ticket_id == row.ticket_id)
                .order_by(
                    SupportTicketMessage.created_at,
                    SupportTicketMessage.message_id,
                )
                .all()
            )
            total_messages += len(messages)
            if len(messages) != len(ticket["messages"]):
                mismatched += 1
            previous = None
            for message in messages:
                if previous is not None and message.created_at < previous:
                    bad_order += 1
                previous = message.created_at
                if message.author_role not in {"admin", "subadmin", "master", "submaster"}:
                    bad_authors += 1
                if len(message.attachments or []) > 10:
                    bad_attachments += 1
            if row.modified_at < row.created_at:
                bad_order += 1

        check("no planned ticket missing", missing == 0, f"missing={missing}")
        check("no ticket/message mismatch", mismatched == 0, f"mismatched={mismatched}")
        check("message timestamps chronological", bad_order == 0, f"violations={bad_order}")
        check("author roles valid", bad_authors == 0, f"invalid={bad_authors}")
        check("attachments within cap", bad_attachments == 0, f"over_cap={bad_attachments}")
        check(
            "message count equals plan",
            total_messages == summary["messages"],
            f"db={total_messages} plan={summary['messages']}",
        )

        # Distribution checks from the actual DB.
        status_rows = dict(
            session.query(SupportTicket.status, func.count(SupportTicket.ticket_id))
            .filter(SupportTicket.school_id == SCHOOL_ID)
            .group_by(SupportTicket.status)
            .all()
        )
        # Combine historical and current expectations.
        expected_status = {}
        for plan_map in (HIST_RESOLVED_STATUS, HIST_MIXED_STATUS, CURRENT_STATUS_PLAN):
            for key, value in plan_map.items():
                expected_status[key] = expected_status.get(key, 0) + value
        check(
            "status distribution matches",
            status_rows == expected_status,
            f"db={status_rows} expected={expected_status}",
        )

        category_rows = dict(
            session.query(SupportTicket.category, func.count(SupportTicket.ticket_id))
            .filter(SupportTicket.school_id == SCHOOL_ID)
            .group_by(SupportTicket.category)
            .all()
        )
        check(
            "category distribution matches",
            category_rows == CATEGORY_PLAN,
            f"db={category_rows} expected={CATEGORY_PLAN}",
        )

        # Historical/current window coverage.
        hist_count = (
            session.query(func.count(SupportTicket.ticket_id))
            .filter(
                SupportTicket.school_id == SCHOOL_ID,
                SupportTicket.created_at >= dt.datetime(2025, 12, 20),
                SupportTicket.created_at < dt.datetime(2026, 11, 21),
            )
            .scalar()
            or 0
        )
        current_count = (
            session.query(func.count(SupportTicket.ticket_id))
            .filter(
                SupportTicket.school_id == SCHOOL_ID,
                SupportTicket.created_at >= dt.datetime(2026, 11, 21),
                SupportTicket.created_at <= NOW,
            )
            .scalar()
            or 0
        )
        check(
            "historical window count",
            hist_count == HISTORICAL_COUNT,
            f"db={hist_count} expected={HISTORICAL_COUNT}",
        )
        check(
            "current window count",
            current_count == CURRENT_COUNT,
            f"db={current_count} expected={CURRENT_COUNT}",
        )

        # Every message on a school-4 ticket must be authored by one of the
        # expected school-4 requesters or the two master responders.
        allowed_authors = {ADMIN_USER_ID, SUBADMIN_USER_ID, *MASTER_USER_IDS}
        bad_author_ids = (
            session.query(func.count(SupportTicketMessage.message_id))
            .join(SupportTicket, SupportTicket.ticket_id == SupportTicketMessage.ticket_id)
            .filter(
                SupportTicket.school_id == SCHOOL_ID,
                ~SupportTicketMessage.author_user_id.in_(allowed_authors),
            )
            .scalar()
            or 0
        )
        check(
            "all school 4 message authors are expected actors",
            bad_author_ids == 0,
            f"unexpected={bad_author_ids}",
        )

        for name, ok, detail in checks:
            marker = "PASS" if ok else "FAIL"
            log(f"  [{marker}] {name}" + (f" ({detail})" if detail else ""))
        return all(ok for _, ok, _ in checks)
    finally:
        session.close()


def cleanup(run_id: str, database_url: str | None = None) -> dict:
    """Delete only the tickets recorded in one run manifest (messages cascade)."""
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings
        url = settings.DATABASE_URL
    _require_seed_gate(url)
    manifest = _load_manifest(run_id)
    ticket_ids = [int(value) for value in manifest.get("created", {}).get("ticket_ids", [])]

    engine = make_engine(url)
    Session = sessionmaker(bind=engine, autoflush=False, future=True)
    session = Session()
    try:
        if ticket_ids:
            result = session.execute(
                delete(SupportTicket).where(
                    SupportTicket.ticket_id.in_(ticket_ids),
                    SupportTicket.school_id == manifest.get("school_id", SCHOOL_ID),
                )
            )
            deleted = result.rowcount or 0
        else:
            deleted = 0
        session.commit()
        after = _counts(session)

        manifest["cleaned_at"] = (
            dt.datetime.now(dt.timezone.utc)
            .replace(tzinfo=None)
            .isoformat(timespec="seconds")
        )
        manifest["cleanup_summary"] = {
            "deleted_tickets": deleted,
            "school4_tickets_after": after["school4_tickets"],
            "school4_messages_after": after["school4_messages"],
        }
        _update_manifest(manifest_path(run_id), manifest)
        log(
            f"Cleanup {run_id}: deleted_tickets={deleted}, "
            f"school4_tickets_after={after['school4_tickets']}"
        )
        return manifest
    finally:
        session.close()


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--verify" in argv:
        raise SystemExit(0 if verify() else 1)
    if "--cleanup" in argv:
        index = argv.index("--cleanup")
        raise SystemExit(cleanup(argv[index + 1]))
    run(dry_run="--dry-run" in argv)
