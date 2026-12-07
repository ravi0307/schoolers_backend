-- Leave Request Staff Ownership
--
-- Binds teacher/staff/pilot leave requests to a stable staff_id so renaming
-- the staff member does not break ownership or allow history to be redirected
-- to another person with the same name. The column is nullable for backward
-- compatibility with legacy rows; new requests always populate it.
--
-- Idempotent: running again is a no-op. Rollback is safe (the column is
-- nullable and unread by older code):
--   ALTER TABLE schoolers.leave_requests DROP COLUMN IF EXISTS staff_id;

ALTER TABLE IF EXISTS schoolers.leave_requests
    ADD COLUMN IF NOT EXISTS staff_id INTEGER;

-- FK to staff (ondelete SET NULL preserves leave history if staff is deleted)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE c.conname = 'leave_requests_staff_id_fkey'
          AND n.nspname = 'schoolers'
          AND t.relname = 'leave_requests'
    ) THEN
        ALTER TABLE schoolers.leave_requests
            ADD CONSTRAINT leave_requests_staff_id_fkey
            FOREIGN KEY (staff_id)
            REFERENCES schoolers.staff (staff_id)
            ON DELETE SET NULL;
    END IF;
END $$;

-- Helpful index for the new /mine query path
CREATE INDEX IF NOT EXISTS leave_requests_staff_id_idx
    ON schoolers.leave_requests (staff_id)
    WHERE staff_id IS NOT NULL;