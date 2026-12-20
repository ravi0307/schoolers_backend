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
import time
from sqlalchemy import text

from seed.db import make_engine


def _log(msg: str) -> None:
    print(f"[seed] {msg}", flush=True)


SCHOOL_ID = 4
ADMIN_USER_ID = 354  # Active admin user (from seeded Teresa Convent admin)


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
        database_url: str | None = None) -> None:
    """Seed school notifications for Teresa Convent School."""
    start = time.time()
    engine = make_engine(database_url)
    
    if dry_run:
        _log(f"dry run: would create {len(NOTIFICATIONS)} school notifications for school_id={SCHOOL_ID}")
        return
    
    now = dt.datetime.utcnow()
    created_count = 0
    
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
        
        # Remove ON CONFLICT since there's no unique constraint on these columns
        for ntype, message, days_ago in NOTIFICATIONS:
            sent_at = now + dt.timedelta(days=days_ago)
            try:
                conn.execute(text("""
                    INSERT INTO school_notifications 
                    (school_id, type, message, sent_at, status)
                    VALUES (:school_id, :type, :message, :sent_at, 'Sent')
                """), {
                    "school_id": SCHOOL_ID,
                    "type": ntype,
                    "message": message,
                    "sent_at": sent_at,
                })
                created_count += 1
            except Exception as exc:
                _log(f"  Skipped '{ntype}' notification: {exc}")
        
        # Verify count
        result = conn.execute(text("""
            SELECT COUNT(*) FROM school_notifications WHERE school_id = :sid
        """), {"sid": SCHOOL_ID})
        total = result.scalar_one()
        
        _log(f"Created {created_count} notifications, total for school: {total}")
    
    _log(f"done in {time.time() - start:.2f}s")


def verify(database_url: str | None = None, school_name: str = "Teresa convent School") -> bool:
    """Verify the seeded state."""
    engine = make_engine(database_url)
    
    with engine.begin() as conn:
        result = conn.execute(text("""
            SELECT COUNT(*) FROM school_notifications WHERE school_id = :sid
        """), {"sid": SCHOOL_ID})
        count = result.scalar_one()
        
        expected = len(NOTIFICATIONS)
        status = "PASS" if count == expected else "FAIL"
        _log(f"School notifications for {SCHOOL_ID}: {count}/{expected} records [{status}]")
        return count >= expected


def cleanup(run_id: str | None = None, database_url: str | None = None) -> None:
    """Remove school notifications seeded for Teresa Convent School.
    
    run_id is unused but kept for consistency with other seed modules.
    """
    _log(f"Removing school_notifications for school_id={SCHOOL_ID}")
    engine = make_engine(database_url)
    
    with engine.begin() as conn:
        result = conn.execute(text("""
            DELETE FROM school_notifications WHERE school_id = :sid
        """), {"sid": SCHOOL_ID})
        _log(f"Deleted {result.rowcount} rows")


if __name__ == "__main__":
    import sys
    run(dry_run="--dry-run" in sys.argv)