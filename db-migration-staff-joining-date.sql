-- Staff joining date (date_of_joining).
--
-- The staff table never carried an employment start date, so admin forms and
-- the staff directory had no way to show when a teacher, pilot or staff member
-- joined. This adds a nullable Date column to the shared staff table (which
-- backs teachers, pilots and non-teaching staff alike).
--
-- NULL means "unknown"; legacy rows stay valid until backfilled.
--
-- Idempotent: running this file again is a no-op. Apply explicitly to the
-- target database; the test suite builds its schema from the SQLAlchemy
-- models, not this file. Rollback is safe (the column is nullable and unread
-- by older code): ALTER TABLE schoolers.staff DROP COLUMN IF EXISTS date_of_joining;

ALTER TABLE IF EXISTS schoolers.staff
    ADD COLUMN IF NOT EXISTS date_of_joining DATE;
