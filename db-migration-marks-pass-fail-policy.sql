-- Optional, configuration-driven pass/fail policy for marks.
--
-- Additive and reversible: existing rows get NULL, which means "not
-- configured". Marks derivation emits no pass/fail label until a school
-- explicitly sets is_passing on a grade level or passing_marks on a session.
-- Nothing here backfills or rewrites existing marks.

ALTER TABLE IF EXISTS schoolers.grade_levels
    ADD COLUMN IF NOT EXISTS is_passing BOOLEAN;

ALTER TABLE IF EXISTS schoolers.examination_sessions
    ADD COLUMN IF NOT EXISTS passing_marks INTEGER;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ck_examination_sessions_passing_marks_positive'
    ) THEN
        ALTER TABLE schoolers.examination_sessions
            ADD CONSTRAINT ck_examination_sessions_passing_marks_positive
            CHECK (passing_marks IS NULL OR passing_marks > 0);
    END IF;
END
$$;

-- Verification (run after applying):
--   SELECT level_id, label, is_passing FROM schoolers.grade_levels;
--   SELECT session_id, max_marks, passing_marks FROM schoolers.examination_sessions;
--   -- both new columns are NULL on a fresh apply; no existing marks change.

-- Rollback (manual, only when explicitly reverting this migration):
--   ALTER TABLE schoolers.examination_sessions
--       DROP CONSTRAINT IF EXISTS ck_examination_sessions_passing_marks_positive;
--   ALTER TABLE schoolers.examination_sessions DROP COLUMN IF EXISTS passing_marks;
--   ALTER TABLE schoolers.grade_levels DROP COLUMN IF EXISTS is_passing;
