-- Master / Sub-Master school management: ownership, descriptors, audit trail.
--
-- Apply explicitly to the target database (local dev / prod). Every statement
-- is idempotent and safe to re-run. The test suite builds its schema from the
-- SQLAlchemy models, not from this file.
--
-- Rollout note: the feature backfill at the bottom preserves the behaviour of
-- every school that existed before these flags were enforced (all four
-- features available). It is guarded by a marker row so re-running this file
-- never re-enables a feature a Master has since turned off.

-- ---- School descriptors ----------------------------------------------------

ALTER TABLE IF EXISTS schoolers.schools
    ADD COLUMN IF NOT EXISTS code VARCHAR(20),
    ADD COLUMN IF NOT EXISTS school_type VARCHAR(40),
    ADD COLUMN IF NOT EXISTS category VARCHAR(40),
    ADD COLUMN IF NOT EXISTS established_year INTEGER,
    ADD COLUMN IF NOT EXISTS created_by_user_id INTEGER;

-- A code is unique when set; many rows may leave it NULL.
CREATE UNIQUE INDEX IF NOT EXISTS ix_schools_code_unique
    ON schoolers.schools (code)
    WHERE code IS NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'schools_created_by_user_id_fkey'
          AND conrelid = 'schoolers.schools'::regclass
    ) THEN
        ALTER TABLE schoolers.schools
            ADD CONSTRAINT schools_created_by_user_id_fkey
            FOREIGN KEY (created_by_user_id) REFERENCES schoolers.users(user_id)
            ON DELETE SET NULL;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS ix_schools_created_by_user_id
    ON schoolers.schools (created_by_user_id);

-- ---- School audit trail ----------------------------------------------------

CREATE TABLE IF NOT EXISTS schoolers.school_audit_log (
    audit_id      SERIAL PRIMARY KEY,
    school_id     INTEGER NOT NULL
                  REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    actor_user_id INTEGER
                  REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    actor_role    VARCHAR(20),
    action        VARCHAR(40) NOT NULL,
    details       JSON,
    created_at    TIMESTAMP NOT NULL DEFAULT timezone('Asia/Kolkata', now())
);

CREATE INDEX IF NOT EXISTS idx_school_audit_log_school_created
    ON schoolers.school_audit_log (school_id, created_at);

-- ---- One-time feature backfill (behaviour preservation) --------------------

CREATE TABLE IF NOT EXISTS schoolers.data_backfills (
    name       TEXT PRIMARY KEY,
    applied_at TIMESTAMP NOT NULL DEFAULT timezone('Asia/Kolkata', now())
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM schoolers.data_backfills
        WHERE name = 'master-schools-feature-flags'
    ) THEN
        -- Feature backfill: existing schools get features enabled (preserve pre-existing
        -- access), new schools start with all features disabled. The schema default is
        -- false, so we only enable features for schools where all flags are still at
        -- their default false state (never explicitly set via API). This rule ensures:
        -- 1. Schools with any feature already enabled keep it
        -- 2. Schools with all features at default (false) get them enabled (backfill)
        -- Note: If a Master explicitly disabled a feature before this migration,
        -- the flag would already be false and would get re-enabled. This is an
        -- inherent limitation; post-migration, Masters can disable via the API.
        UPDATE schoolers.schools
        SET website_enabled = true,
            route_enabled = true,
            fees_enabled = true,
            salary_enabled = true
        WHERE website_enabled = false
          AND route_enabled = false
          AND fees_enabled = false
          AND salary_enabled = false;

        INSERT INTO schoolers.data_backfills (name)
        VALUES ('master-schools-feature-flags');
    END IF;
END $$;
