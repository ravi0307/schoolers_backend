"""Idempotent school notification fixtures for Teresa Convent School (school_id=4).

Scope: Teresa Convent School only. Creates admin-facing notifications that appear
in the /admin/notifications and /subadmin/notifications UIs.

Data model: school_notifications stores email notifications sent TO the school
(admin communication), while parent_notifications stores in-app notifications
sent TO parents.

Idempotent via ON CONFLICT DO NOTHING on (school_id, sent_at, message).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import uuid
from pathlib import Path
import time
from sqlalchemy import text

from seed.db import make_engine


def _log(msg: str) -> None:
    print(f"[seed] {msg}", flush=True)


def _guard_local(database_url: str | None) -> None:
    from common.config import settings
    from seed.run import guard_local

    guard_local(database_url or settings.DATABASE_URL)


def _require_write_confirmation() -> None:
    if os.environ.get("ALLOW_SCHOOL_NOTIFICATIONS_SEED") != "true":
        raise SystemExit("Refusing to write. Set ALLOW_SCHOOL_NOTIFICATIONS_SEED=true to confirm.")


SCHOOL_ID = 4
ADMIN_USER_ID = 354  # Active admin user (from seeded Teresa Convent admin)
MANIFEST_DIR = Path(__file__).resolve().parent / "manifests" / "school_notifications"


# Notification templates for admin UI
NOTIFICATIONS = [
    # General announcements
    ("General", "Welcome to the Schoolers portal. Access all school communications here.", -1),
    ("General", "Monthly fee reminders will be sent on the 1st of each month.", -7),
    ("General", "Your website is now live. Visit school website settings to customize.", -3),
    ("General", "Parent-teacher meetings scheduled for next month. View in calendar.", -14),
    ("General", "Annual day celebration on 15th January. All parents invited.", -5),
    ("General", "New pickup/drop policies effective from next week.", -2),
    ("General", "COVID safety protocols updated. Please review at home.", -10),
    
    # Dues reminders
    ("Dues", "January fees due by 5th January. Payment confirmed via email.", -2),
    ("Dues", "February fees payment link has been sent to registered email.", -30),
    ("Dues", "Late fee of ₹50 applied. Please settle outstanding balance.", -45),
    ("Dues", "Discount available for January fees paid before deadline.", -3),
    
    # System messages
    ("Activation", "Exam results for Term 1 are now available in the portal.", -60),
    ("Activation", "New security feature: Two-factor authentication now available.", -20),
]


def run(dry_run: bool = False, school_name: str = "Teresa convent School", 
        database_url: str | None = None, run_id: str | None = None) -> dict:
    """Seed school notifications for Teresa Convent School."""
    start = time.time()
    _guard_local(database_url)
    engine = make_engine(database_url)
    
    if dry_run:
        _log(f"dry run: would create {len(NOTIFICATIONS)} school notifications for school_id={SCHOOL_ID}")
        return {"dry_run": True, "created_ids": []}
    _require_write_confirmation()
    
    now = dt.datetime.utcnow()
    created_ids = []
    run_id = run_id or f"school-notifications-{uuid.uuid4().hex}"
    
    with engine.begin() as conn:
        # Verify school exists and name matches
        row = conn.execute(
            text("SELECT school_id, name FROM schools WHERE school_id = :sid"),
            {"sid": SCHOOL_ID}
        ).first()
        
        if not row:
            _log(f"ERROR: School {SCHOOL_ID} not found")
            return
        
        school_id = row[0]
        school_name_in_db = row[1]
        
        if school_name.lower() not in school_name_in_db.lower():
            _log(f"ERROR: School name mismatch: expected '{school_name}', found '{school_name_in_db}'")
            return
        
        _log(f"Seeding notifications for {school_name_in_db} (school_id={SCHOOL_ID})")
        
        for ntype, message, days_ago in NOTIFICATIONS:
            sent_at = now + dt.timedelta(days=days_ago)
            existing = conn.execute(text("""
                SELECT notification_id FROM school_notifications
                WHERE school_id = :school_id AND type = :type AND message = :message
                ORDER BY notification_id LIMIT 1
            """), {"school_id": SCHOOL_ID, "type": ntype, "message": message}).scalar_one_or_none()
            if existing is not None:
                continue
            notification_id = conn.execute(text("""
                INSERT INTO school_notifications
                (school_id, type, message, sent_at, status)
                VALUES (:school_id, :type, :message, :sent_at, 'Sent')
                RETURNING notification_id
            """), {"school_id": SCHOOL_ID, "type": ntype, "message": message,
                  "sent_at": sent_at}).scalar_one()
            created_ids.append(notification_id)
        
        # Verify count
        result = conn.execute(text("""
            SELECT COUNT(*) FROM school_notifications WHERE school_id = :sid
        """), {"sid": SCHOOL_ID})
        total = result.scalar_one()
        
        _log(f"Created {len(created_ids)} notifications, total for school: {total}")
        MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
        manifest = {"run_id": run_id, "school_id": SCHOOL_ID, "created_ids": created_ids}
        with (MANIFEST_DIR / f"{run_id}.json").open("x") as handle:
            handle.write(json.dumps(manifest, indent=2))
    _log(f"Run {run_id}; cleanup with --cleanup {run_id}")
    return manifest


def verify(database_url: str | None = None, school_name: str = "Teresa convent School") -> bool:
    """Verify the seeded state."""
    engine = make_engine(database_url)
    
    with engine.begin() as conn:
        expected = len(NOTIFICATIONS)
        count = conn.execute(text("""
            SELECT COUNT(DISTINCT message) FROM school_notifications
            WHERE school_id = :sid AND message = ANY(:messages)
        """), {"sid": SCHOOL_ID, "messages": [message for _, message, _ in NOTIFICATIONS]}).scalar_one()
        status = "PASS" if count == expected else "FAIL"
        _log(f"School notifications for {SCHOOL_ID}: {count}/{expected} records [{status}]")
        return count == expected


def cleanup(run_id: str | None = None, database_url: str | None = None) -> None:
    """Remove only notifications recorded as created by this seed run."""
    if not run_id:
        raise SystemExit("A school-notifications run_id is required for cleanup.")
    _require_write_confirmation()
    _guard_local(database_url)
    path = MANIFEST_DIR / f"{run_id}.json"
    if not path.exists():
        raise SystemExit(f"Manifest not found: {path}")
    manifest = json.loads(path.read_text())
    ids = manifest.get("created_ids", [])
    engine = make_engine(database_url)
    with engine.begin() as conn:
        result = conn.execute(text("""
            DELETE FROM school_notifications
            WHERE school_id = :sid AND notification_id = ANY(:ids)
        """), {"sid": manifest["school_id"], "ids": ids}) if ids else None
        _log(f"Deleted {result.rowcount if result else 0} rows")
    path.unlink()


if __name__ == "__main__":
    import sys
    _guard_local(None)
    run(dry_run="--dry-run" in sys.argv)
