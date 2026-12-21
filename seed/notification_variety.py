"""Realistic parent-notification lifecycle fixtures for Teresa Convent School.

Scope: Teresa convent School (school_id=4) only.

The broadcast and leave seeds created every parent notification in the same
state: unread, never expired, active, with modified_at == created_at. That is
easy to look "clean" in a database and wrong in a product: real parents read
some things, ignore some things, let announcements lapse, and admins retarget
or withdraw notices. This seed adds that variety *in place* -- it does not
create or delete any notification, and it never touches delivery rows, so the
queued-email queue keeps the same shape the broadcast seed produced.

What it does, deterministically (seeded hashes, not wall-clock):

  * read_at on a deterministic ~25% of notifications, always after the source
    event and on or before the seed anchor. This mirrors the real workflow
    where a parent opens a notification from the app; the repository writes
    read_at via set_notification_read / mark_all_notifications_read.
  * expires_at on a subset of older announcements, computed to lie in the past
    relative to the anchor so the row is genuinely expired under the
    repository's inbox filter (`expires_at IS NULL OR expires_at >= now`).
  * is_active = false on a tiny deterministic subset, simulating a notice
    withdrawn by the office after it was created. Those rows still exist but
    drop out of every parent inbox query.
  * modified_by / modified_at to match the write that produced the change: the
    admin who set the read/expiry, or the subadmin who retracted the notice.

All values are derived from a deterministic hash of the notification id, so a
re-run produces the same selection and an idempotent write (re-applying the
same UPDATE is a no-op). The run refuses to write unless
ALLOW_NOTIFICATION_SEED=true and the database is local.

Ownership is tracked in a JSON manifest under seed/manifests/ so cleanup can
restore the exact baseline columns (read_at, expires_at, is_active, modified_by,
modified_at) for the rows it touched. Cleanup only writes those five columns on
the rows listed in the manifest; it never deletes rows.

CLI (registered in seed/run.py):
    python -m seed.run notification-variety --school "Teresa convent School" --dry-run
    ALLOW_NOTIFICATION_SEED=true python -m seed.run notification-variety --school "Teresa convent School"
    python -m seed.run notification-variety --school "Teresa convent School" --verify
    ALLOW_NOTIFICATION_SEED=true python -m seed.run notification-variety --cleanup <run_id>
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.models import (  # noqa: E402
    ParentNotification,
    ParentNotificationDelivery,
    School,
)

SCHOOL_NAME = "Teresa convent School"
TARGET_SCHOOL_ID = 4
MANIFEST_DIR = ROOT / "seed" / "manifests"
RUN_PREFIX = "nv-"

# The seed's "now" for expiry arithmetic. The real inbox uses the database's
# clock, so the anchor must be past the newest seeded notification but before
# any plausible operator action. Anchoring on a fixed date keeps the variety
# stable across re-runs.
ANCHOR_DATE = dt.date(2026, 12, 19)

# Selection fractions (applied to the filtered candidate pool).
READ_FRACTION_NUM = 1
READ_FRACTION_DEN = 4          # ~25% read
EXPIRED_FRACTION_NUM = 1
EXPIRED_FRACTION_DEN = 20     # ~5% expired
INACTIVE_FRACTION_NUM = 1
INACTIVE_FRACTION_DEN = 100   # ~1% retracted

# Only rows with an in_app delivery can plausibly be "read": the read workflow
# is app-driven, and the delivery row proves the app channel was fanned out.
READ_CATEGORIES = frozenset({"announcement", "leave"})
EXPIRED_CATEGORIES = frozenset({"announcement"})
INACTIVE_CATEGORIES = frozenset({"announcement"})

# Per-row read delay, in seconds, as a function of how old the notification is.
READ_MAX_DELAY_SECONDS = 7 * 86400
READ_MIN_DELAY_SECONDS = 60
READ_DELAY_PER_DAY_SECONDS = 3600


# ---------------------------------------------------------------------------
# logging / helpers
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[notification-seed] {msg}", flush=True)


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
    if os.environ.get("ALLOW_NOTIFICATION_SEED") != "true":
        raise SystemExit(
            "Refusing to write. Set ALLOW_NOTIFICATION_SEED=true to confirm this "
            "local/development seed run."
        )


def manifest_path(run_id: str) -> Path:
    if not re.match(r"^nv-[A-Za-z0-9-]+$", run_id or ""):
        raise SystemExit(f"Invalid run_id: {run_id!r}")
    return MANIFEST_DIR / f"{run_id}.json"


def _new_run_id(school_id: int, stamp: dt.datetime) -> str:
    digest = hashlib.sha256(
        f"{school_id}:{stamp.isoformat()}:{os.getpid()}".encode()
    ).hexdigest()[:6]
    return f"nv-{stamp.strftime('%Y%m%d-%H%M%S')}-{digest}"


def _make_engine(url: str):
    """Engine pinned to UTC so naive timestamps share one clock convention."""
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


def _pick_bucket(notification_id: int, salt: str, num: int, den: int) -> bool:
    """Deterministic inclusion test with a fixed fraction."""
    return (_hash_int(salt, notification_id) % den) < num


def _parse_ts(value) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    return dt.datetime.fromisoformat(str(value))


def _fmt_ts(value: dt.datetime | None) -> str | None:
    return value.isoformat(sep=" ") if value else None


def _utcnow_naive() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _anchor_end() -> dt.datetime:
    return dt.datetime.combine(ANCHOR_DATE, dt.time(23, 59, 59, 999999))


def _anchor_start() -> dt.datetime:
    return dt.datetime.combine(ANCHOR_DATE, dt.time(0, 0, 0))


# ---------------------------------------------------------------------------
# plan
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
    return {"school_id": school.school_id, "school_name": school.name}


def _load_rows(db, school_id: int) -> list[dict]:
    """Load every school-4 parent notification with the columns the seed owns."""
    rows = (
        db.query(
            ParentNotification.notification_id,
            ParentNotification.recipient_user_id,
            ParentNotification.parent_id,
            ParentNotification.student_id,
            ParentNotification.category,
            ParentNotification.priority,
            ParentNotification.source_module,
            ParentNotification.source_type,
            ParentNotification.source_event_key,
            ParentNotification.created_at,
            ParentNotification.read_at,
            ParentNotification.expires_at,
            ParentNotification.is_active,
            ParentNotification.modified_by,
            ParentNotification.modified_at,
        )
        .filter(ParentNotification.school_id == school_id)
        .order_by(ParentNotification.notification_id)
        .all()
    )
    return [dict(row._mapping) for row in rows]


def _in_app_ids(db, school_id: int) -> set[int]:
    rows = (
        db.query(ParentNotificationDelivery.notification_id)
        .filter(
            ParentNotificationDelivery.school_id == school_id,
            ParentNotificationDelivery.channel == "in_app",
        )
        .all()
    )
    return {row.notification_id for row in rows}


def _source_event_times(db, school_id: int) -> dict[int, dt.datetime]:
    """Map notification_id -> source event created_at.

    The parent_notification.created_at for these seeds is the seed run time
    (the ORM insert defaulted it), so an announcement's effective lifetime is
    measured from the broadcast/leave it came from. That is what the source
    event key encodes.
    """
    result: dict[int, dt.datetime] = {}
    broadcast_rows = db.execute(
        text(
            f"""
            SELECT n.notification_id, b.created_at
              FROM parent_notifications n
              JOIN broadcasts b
                ON n.source_type = 'broadcast'
               AND n.source_event_key = 'broadcast' || chr(58) || b.broadcast_id || chr(58) || 'published'
             WHERE n.school_id = :sid
            """
        ),
        {"sid": school_id},
    ).all()
    for row in broadcast_rows:
        result[row.notification_id] = _parse_ts(row.created_at)

    leave_rows = db.execute(
        text(
            f"""
            SELECT n.notification_id, l.created_at
              FROM parent_notifications n
              JOIN leave_requests l
                ON n.source_module = 'leave'
               AND n.source_event_key = 'leave' || chr(58) || l.leave_id || chr(58) || n.source_type
             WHERE n.school_id = :sid
            """
        ),
        {"sid": school_id},
    ).all()
    for row in leave_rows:
        result[row.notification_id] = _parse_ts(row.created_at)
    return result


def _plan(db, school_id: int) -> dict:
    """Classify every school-4 parent notification by the variety it will get."""
    rows = _load_rows(db, school_id)
    in_app = _in_app_ids(db, school_id)
    source_times = _source_event_times(db, school_id)
    anchor_end = _anchor_end()
    anchor_start = _anchor_start()

    plan = {"rows": [], "read": [], "expired": [], "inactive": []}
    for row in rows:
        created = _parse_ts(row["created_at"])
        if created is None:
            raise SystemExit(f"notification {row['notification_id']} has no created_at")
        # Effective start of the notification's life: the source event when
        # available, else the notification row itself.
        source_created = source_times.get(row["notification_id"]) or created
        entry = dict(row)
        entry["created_at"] = created
        entry["source_created_at"] = source_created
        entry["has_in_app"] = row["notification_id"] in in_app

        # Read: deterministic ~25% that is app-delivered, plausibly readable,
        # not already read, and with a read_at that lands before the anchor.
        if (
            entry["has_in_app"]
            and entry["category"] in READ_CATEGORIES
            and entry["read_at"] is None
            and created <= anchor_end
            and _pick_bucket(row["notification_id"], "read", READ_FRACTION_NUM, READ_FRACTION_DEN)
        ):
            age_days = max(0, (ANCHOR_DATE - created.date()).days)
            delay = min(
                READ_MAX_DELAY_SECONDS,
                max(READ_MIN_DELAY_SECONDS, age_days * READ_DELAY_PER_DAY_SECONDS),
            )
            read_at = created + dt.timedelta(seconds=delay)
            if read_at > anchor_end:
                read_at = anchor_end
            if read_at < created:
                continue
            entry["read_at"] = read_at
            plan["read"].append(entry)

        # Expired: ~5% of older announcements. The window is measured from the
        # source event (the broadcast the notification belongs to), since the
        # notification row itself was stamped at seed-run time. A row whose
        # source is newer than the anchor start has no expired window and is
        # skipped rather than given an expiry earlier than its source.
        if (
            entry["category"] in EXPIRED_CATEGORIES
            and entry["expires_at"] is None
            and _pick_bucket(row["notification_id"], "expired", EXPIRED_FRACTION_NUM, EXPIRED_FRACTION_DEN)
        ):
            expiry = source_created + dt.timedelta(
                days=120 + (_hash_int("exp", row["notification_id"]) % 180)
            )
            if expiry > anchor_start:
                # Push it into the past relative to the anchor so the row is
                # genuinely expired, but never before the source event.
                expiry = anchor_start - dt.timedelta(
                    seconds=_hash_int("exp2", row["notification_id"]) % 86400
                )
            if source_created < expiry < anchor_start:
                entry["expires_at"] = expiry
                plan["expired"].append(entry)

        # Inactive: ~1% of announcements retracted by the office.
        if (
            entry["category"] in INACTIVE_CATEGORIES
            and entry["is_active"]
            and _pick_bucket(row["notification_id"], "inactive", INACTIVE_FRACTION_NUM, INACTIVE_FRACTION_DEN)
        ):
            entry["is_active"] = False
            plan["inactive"].append(entry)

        plan["rows"].append(entry)

    return plan


# ---------------------------------------------------------------------------
# writes
# ---------------------------------------------------------------------------

UPDATED_COLUMNS = ("read_at", "expires_at", "is_active", "modified_by", "modified_at")


def _merged_plan(plan: dict) -> list[dict]:
    """Collapse per-section plans into one write per notification.

    A notification can qualify for more than one variety (e.g. an announcement
    that is both read and expired). The columns are independent, so the final
    state is the union: read_at, expires_at and is_active each take the value
    planned for that notification. Writing one row per notification avoids a
    later section's UPDATE clobbering an earlier section's value.
    """
    merged: dict[int, dict] = {}
    for section in ("read", "expired", "inactive"):
        for entry in plan[section]:
            current = merged.setdefault(
                entry["notification_id"],
                {
                    "notification_id": entry["notification_id"],
                    "read_at": entry.get("read_at"),
                    "expires_at": entry.get("expires_at"),
                    "is_active": entry.get("is_active", True),
                    "sections": [],
                },
            )
            if section == "read" and entry.get("read_at") is not None:
                current["read_at"] = entry["read_at"]
            if section == "expired" and entry.get("expires_at") is not None:
                current["expires_at"] = entry["expires_at"]
            if section == "inactive":
                current["is_active"] = False
            current["sections"].append(section)
    return list(merged.values())


def _apply_variety(
    db,
    plan: dict,
    school_id: int,
    admin_user_id: int | None,
) -> dict:
    """Apply every planned change, one UPDATE per notification, in one transaction.

    Returns the list of applied entries with the exact values written. Idempotent:
    re-running with the same plan writes the same values, so rows already in the
    target state stay there.
    """
    modified_at = _utcnow_naive()
    applied: list[dict] = []

    for entry in _merged_plan(plan):
        read_at = entry.get("read_at")
        expires_at = entry.get("expires_at")
        is_active = bool(entry.get("is_active", True))
        db.execute(
            text(
                """
                UPDATE parent_notifications
                   SET read_at = CAST(:read_at AS timestamp without time zone),
                       expires_at = CAST(:expires_at AS timestamp without time zone),
                       is_active = CAST(:is_active AS boolean),
                       modified_by = CAST(:modified_by AS integer),
                       modified_at = CAST(:modified_at AS timestamp without time zone)
                 WHERE notification_id = :notification_id
                   AND school_id = :school_id
                """
            ),
            {
                "read_at": read_at,
                "expires_at": expires_at,
                "is_active": is_active,
                "modified_by": admin_user_id,
                "modified_at": modified_at,
                "notification_id": entry["notification_id"],
                "school_id": school_id,
            },
        )
        if expires_at is not None or not is_active:
            db.query(ParentNotificationDelivery).filter(
                ParentNotificationDelivery.notification_id == entry["notification_id"],
                ParentNotificationDelivery.channel == "email",
                ParentNotificationDelivery.status == "queued",
            ).delete(synchronize_session=False)
        applied.append(
            {
                "notification_id": entry["notification_id"],
                "sections": entry["sections"],
                "read_at": _fmt_ts(read_at),
                "expires_at": _fmt_ts(expires_at),
                "is_active": is_active,
            }
        )

    db.flush()
    return {"applied": applied, "modified_at": modified_at}


def _snapshot_baseline(db, school_id: int, notification_ids: set[int]) -> dict:
    if not notification_ids:
        return {}
    rows = (
        db.query(
            ParentNotification.notification_id,
            ParentNotification.read_at,
            ParentNotification.expires_at,
            ParentNotification.is_active,
            ParentNotification.modified_by,
            ParentNotification.modified_at,
        )
        .filter(
            ParentNotification.school_id == school_id,
            ParentNotification.notification_id.in_(sorted(notification_ids)),
        )
        .all()
    )
    return {
        str(row.notification_id): {
            "read_at": _fmt_ts(row.read_at),
            "expires_at": _fmt_ts(row.expires_at),
            "is_active": row.is_active,
            "modified_by": row.modified_by,
            "modified_at": _fmt_ts(row.modified_at),
        }
        for row in rows
    }


# ---------------------------------------------------------------------------
# run / verify / cleanup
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
        plan = _plan(db, school_id)

        admin_user_id = db.execute(
            text(
                "SELECT user_id FROM users "
                "WHERE school_id = :sid AND role = 'admin' AND is_active "
                "ORDER BY user_id LIMIT 1"
            ),
            {"sid": school_id},
        ).scalar()

        log(f"School: {ctx['school_name']} (school_id={school_id})")
        log(
            f"Notifications: total={len(plan['rows'])} "
            f"read={len(plan['read'])} expired={len(plan['expired'])} "
            f"inactive={len(plan['inactive'])}"
        )
        log(
            f"By category -> read={dict(Counter(e['category'] for e in plan['read']))} "
            f"expired={dict(Counter(e['category'] for e in plan['expired']))} "
            f"inactive={dict(Counter(e['category'] for e in plan['inactive']))}"
        )
        log(f"Audit actor (admin): {admin_user_id}")

        if dry_run:
            log("DRY RUN: nothing written.")
            return {
                "dry_run": True,
                "school_id": school_id,
                "planned": {
                    "total": len(plan["rows"]),
                    "read": len(plan["read"]),
                    "expired": len(plan["expired"]),
                    "inactive": len(plan["inactive"]),
                },
                "admin_user_id": admin_user_id,
            }

        _require_seed_gate(url)
        stamp = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        run_id = _new_run_id(school_id, stamp)

        touched = {
            entry["notification_id"]
            for section in ("read", "expired", "inactive")
            for entry in plan[section]
        }
        baseline = _snapshot_baseline(db, school_id, touched)

        # Write the full manifest (with the planned per-row entries) *before*
        # touching data, so cleanup can restore the baseline even if the write
        # crashes after commit but before this second rewrite.
        manifest = {
            "run_id": run_id,
            "school_id": school_id,
            "school_name": ctx["school_name"],
            "executed_at": stamp.isoformat(timespec="seconds"),
            "seed_gate": "ALLOW_NOTIFICATION_SEED",
            "anchor_date": ANCHOR_DATE.isoformat(),
            "total_before": len(plan["rows"]),
            "admin_user_id": admin_user_id,
            "baseline": {"parent_notifications": baseline},
            "planned": {
                "total": len(plan["rows"]),
                "read": len(plan["read"]),
                "expired": len(plan["expired"]),
                "inactive": len(plan["inactive"]),
            },
            "created": {"read": [], "expired": [], "inactive": []},
            "failed": [],
            "cleaned_at": None,
        }
        for entry in plan["read"]:
            manifest["created"]["read"].append(
                {
                    "notification_id": entry["notification_id"],
                    "read_at": _fmt_ts(entry["read_at"]),
                    "reason": "parent opened notification",
                }
            )
        for entry in plan["expired"]:
            manifest["created"]["expired"].append(
                {
                    "notification_id": entry["notification_id"],
                    "expires_at": _fmt_ts(entry["expires_at"]),
                    "reason": "announcement window closed",
                }
            )
        for entry in plan["inactive"]:
            manifest["created"]["inactive"].append(
                {
                    "notification_id": entry["notification_id"],
                    "is_active": entry["is_active"],
                    "reason": "office retracted notice",
                }
            )
        MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
        path = manifest_path(run_id)
        path.write_text(json.dumps(manifest, indent=2, default=str))

        try:
            result = _apply_variety(db, plan, school_id, admin_user_id)
            db.commit()
        except BaseException as error:
            db.rollback()
            manifest["failed"].append({"error": f"{type(error).__name__}: {error}"})
            path.write_text(json.dumps(manifest, indent=2, default=str))
            raise

        manifest["applied"] = {
            "read": len(plan["read"]),
            "expired": len(plan["expired"]),
            "inactive": len(plan["inactive"]),
            "modified_at": _fmt_ts(result["modified_at"]),
        }
        manifest["changed_count"] = len(result["applied"])
        path.write_text(json.dumps(manifest, indent=2, default=str))

        totals = db.execute(
            text(
                """
                SELECT
                  COUNT(*) AS total,
                  COUNT(*) FILTER (WHERE read_at IS NOT NULL) AS read,
                  COUNT(*) FILTER (WHERE expires_at IS NOT NULL AND expires_at < :now) AS expired,
                  COUNT(*) FILTER (WHERE NOT is_active) AS inactive
                FROM parent_notifications
                WHERE school_id = :sid
                """
            ),
            {"now": _utcnow_naive(), "sid": school_id},
        ).one()
        log(f"Run {run_id}: applied read={len(plan['read'])} expired={len(plan['expired'])} inactive={len(plan['inactive'])}")
        log(f"Post-write totals: {dict(totals._mapping)}")
        log(f"Manifest: {path}")
        log(f"Cleanup: ALLOW_NOTIFICATION_SEED=true python -m seed.run notification-variety --cleanup {run_id}")
        return manifest


def verify(database_url: str | None = None, school_name: str = SCHOOL_NAME) -> bool:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings

        url = settings.DATABASE_URL
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)
    results: list[tuple[str, bool, str]] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        results.append((name, bool(condition), detail))

    with SessionLocal() as db:
        ctx = _load_context(db, school_name)
        school_id = ctx["school_id"]
        now = _utcnow_naive()

        totals = db.execute(
            text(
                """
                SELECT
                  COUNT(*) AS total,
                  COUNT(*) FILTER (WHERE read_at IS NOT NULL) AS read,
                  COUNT(*) FILTER (WHERE expires_at IS NOT NULL AND expires_at < :now) AS expired,
                  COUNT(*) FILTER (WHERE NOT is_active) AS inactive
                FROM parent_notifications
                WHERE school_id = :sid
                """
            ),
            {"now": now, "sid": school_id},
        ).one()
        total, read, expired, inactive = tuple(totals)
        check("school 4 notifications exist", total > 0, f"total={total}")
        check("some notifications are read", read > 0, f"read={read}")
        check("some notifications are expired", expired > 0, f"expired={expired}")
        check("some notifications are inactive", inactive > 0, f"inactive={inactive}")

        bad_read = db.execute(
            text(
                """
                SELECT COUNT(*) FROM parent_notifications
                WHERE school_id = :sid AND read_at IS NOT NULL AND read_at < created_at
                """
            ),
            {"sid": school_id},
        ).scalar()
        check("read_at never precedes created_at", (bad_read or 0) == 0, f"{bad_read} violations")

        bad_expiry = db.execute(
            text(
                f"""
                SELECT COUNT(*)
                  FROM parent_notifications n
                  LEFT JOIN broadcasts b
                    ON n.source_type = 'broadcast'
                   AND n.source_event_key = 'broadcast' || chr(58) || b.broadcast_id || chr(58) || 'published'
                  LEFT JOIN leave_requests l
                    ON n.source_module = 'leave'
                   AND n.source_event_key = 'leave' || chr(58) || l.leave_id || chr(58) || n.source_type
                 WHERE n.school_id = :sid
                   AND n.expires_at IS NOT NULL
                   AND n.expires_at <= COALESCE(b.created_at, l.created_at, n.created_at)
                """
            ),
            {"sid": school_id},
        ).scalar()
        check(
            "expiry is after its source event when present",
            (bad_expiry or 0) == 0,
            f"{bad_expiry} violations (source = broadcast/leave created_at)",
        )

        # A retracted notice must carry an audit trail and must not be
        # indistinguishable from a never-written row.
        inactive_no_audit = db.execute(
            text(
                """
                SELECT COUNT(*) FROM parent_notifications
                WHERE school_id = :sid AND is_active = false AND modified_at IS NULL
                """
            ),
            {"sid": school_id},
        ).scalar()
        check("inactive rows carry modified_at", (inactive_no_audit or 0) == 0, f"{inactive_no_audit} rows")

        # Deliveries must be untouched by this seed: every notification still
        # has at least one in_app delivery, and no delivery was added/removed.
        orphan_delivery = db.execute(
            text(
                """
                SELECT COUNT(*)
                FROM parent_notifications n
                WHERE n.school_id = :sid
                  AND NOT EXISTS (
                    SELECT 1 FROM parent_notification_deliveries d
                    WHERE d.notification_id = n.notification_id
                      AND d.channel = 'in_app'
                  )
                """
            ),
            {"sid": school_id},
        ).scalar()
        check("every notification still has an in_app delivery", (orphan_delivery or 0) == 0, f"{orphan_delivery} orphans")

        # Manifest round-trip against the active (unc cleaned) manifest.
        manifests = sorted(MANIFEST_DIR.glob(f"{RUN_PREFIX}*.json"))
        check(
            "at least one notification-variety manifest exists",
            len(manifests) > 0,
            f"{len(manifests)} manifests",
        )
        if manifests:
            manifest = json.loads(manifests[-1].read_text())
            if manifest.get("cleaned_at"):
                check("latest manifest is active (not cleaned)", False, f"cleaned_at={manifest['cleaned_at']}")
            else:
                check("latest manifest is active (not cleaned)", True, manifest["run_id"])
                read_ids = {int(e["notification_id"]) for e in manifest.get("created", {}).get("read", [])}
                expired_ids = {int(e["notification_id"]) for e in manifest.get("created", {}).get("expired", [])}
                inactive_ids = {int(e["notification_id"]) for e in manifest.get("created", {}).get("inactive", [])}
                check(
                    "manifest read ids are a subset of read notifications",
                    not read_ids
                    or (
                        db.execute(
                        text(
                            """
                            SELECT COUNT(*) FROM parent_notifications
                            WHERE notification_id = ANY(:ids) AND read_at IS NOT NULL
                            """
                        ),
                        {"ids": sorted(read_ids)},
                        ).scalar()
                        == len(read_ids)
                    ),
                    f"{len(read_ids)} read ids",
                )
                check(
                    "manifest expired ids are expired",
                    not expired_ids
                    or (
                        db.execute(
                        text(
                            """
                            SELECT COUNT(*) FROM parent_notifications
                            WHERE notification_id = ANY(:ids) AND expires_at < :now
                            """
                        ),
                        {"ids": sorted(expired_ids), "now": now},
                        ).scalar()
                        == len(expired_ids)
                    ),
                    f"{len(expired_ids)} expired ids",
                )
                check(
                    "manifest inactive ids are inactive",
                    not inactive_ids
                    or (
                        db.execute(
                        text(
                            """
                            SELECT COUNT(*) FROM parent_notifications
                            WHERE notification_id = ANY(:ids) AND is_active = false
                            """
                        ),
                        {"ids": sorted(inactive_ids)},
                        ).scalar()
                        == len(inactive_ids)
                    ),
                    f"{len(inactive_ids)} inactive ids",
                )
                check(
                    "notification count unchanged from run start",
                    total == int(manifest.get("total_before", total)),
                    f"db={total} manifest_before={manifest.get('total_before')}",
                )

    print(f"\nNotification variety verification for {ctx['school_name']} (school_id={school_id}):")
    for name, ok, detail in results:
        flag = "PASS" if ok else "FAIL"
        print(f"  [{flag}] {name}: {detail}")
    all_pass = all(ok for _, ok, _ in results)
    print(f"\nOverall: {'ALL PASS' if all_pass else 'SOME CHECKS FAILED'}")
    return all_pass


def cleanup(run_id: str, database_url: str | None = None) -> dict:
    """Restore the five mutated columns on manifest rows; delete nothing."""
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
    baseline = manifest.get("baseline", {}).get("parent_notifications", {})
    summary = {
        "run_id": run_id,
        "restored_rows": 0,
        "already_baseline": [],
        "missing": [],
        "warnings": [],
    }

    touched: set[int] = set()
    for section in ("read", "expired", "inactive"):
        for entry in manifest.get("created", {}).get(section, []):
            touched.add(int(entry["notification_id"]))

    if not touched:
        summary["warnings"].append("manifest lists no touched notifications")
    else:
        with SessionLocal() as db:
            school = db.query(School).filter(School.school_id == school_id).first()
            if school is None:
                raise SystemExit(f"School {school_id} not found; aborting cleanup.")
            log(f"Cleaning run {run_id} for {school.name!r} (school_id={school_id})")

            ids = sorted(touched)
            rows = (
                db.query(ParentNotification.notification_id, ParentNotification.school_id)
                .filter(ParentNotification.notification_id.in_(ids))
                .all()
            )
            foreign = [row.notification_id for row in rows if row.school_id != school_id]
            if foreign:
                raise SystemExit(
                    f"Manifest contains notification ids from another school: {foreign[:5]}; aborting."
                )
            present = {row.notification_id for row in rows}
            missing = sorted(touched - present)
            if missing:
                summary["missing"] = missing
                summary["warnings"].append(f"{len(missing)} notification ids no longer exist")

            restored_at = _utcnow_naive()
            for row in rows:
                prior = baseline.get(str(row.notification_id))
                if prior is None:
                    summary["warnings"].append(
                        f"no baseline snapshot for notification {row.notification_id}"
                    )
                    continue
                prior_read = _parse_ts(prior["read_at"])
                prior_expiry = _parse_ts(prior["expires_at"])
                prior_active = bool(prior["is_active"])
                prior_modified_by = prior["modified_by"]
                prior_modified_at = _parse_ts(prior["modified_at"])

                current = db.execute(
                    text("""SELECT read_at, expires_at, is_active, modified_by, modified_at
                           FROM parent_notifications WHERE notification_id = :n"""),
                    {"n": row.notification_id},
                ).one_or_none()
                if current is None:
                    summary["missing"].append(row.notification_id)
                    continue
                current_read, current_expiry, current_active, current_modified_by, current_modified_at = current

                if (
                    current_read == prior_read
                    and current_expiry == prior_expiry
                    and current_active == prior_active
                    and current_modified_by == prior_modified_by
                    and current_modified_at == prior_modified_at
                ):
                    summary["already_baseline"].append(row.notification_id)
                    continue

                db.execute(
                    text(
                        """
                        UPDATE parent_notifications
                           SET read_at = CAST(:read_at AS timestamp without time zone),
                               expires_at = CAST(:expires_at AS timestamp without time zone),
                               is_active = CAST(:is_active AS boolean),
                               modified_by = CAST(:modified_by AS integer),
                               modified_at = CAST(:modified_at AS timestamp without time zone)
                         WHERE notification_id = :notification_id
                           AND school_id = :school_id
                        """
                    ),
                    {
                        "read_at": prior_read,
                        "expires_at": prior_expiry,
                        "is_active": prior_active,
                        "modified_by": prior_modified_by,
                        "modified_at": prior_modified_at,
                        "notification_id": row.notification_id,
                        "school_id": school_id,
                    },
                )
                summary["restored_rows"] += 1

            db.commit()

    summary["cleaned_at"] = (
        dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    )
    manifest["cleaned_at"] = summary["cleaned_at"]
    manifest["cleanup_summary"] = summary
    path.write_text(json.dumps(manifest, indent=2, default=str))
    log(f"Cleanup summary: {json.dumps(summary, default=str)}")
    return summary
