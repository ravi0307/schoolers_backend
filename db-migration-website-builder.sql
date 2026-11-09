-- Website builder upgrades: server-side version history + query workflow.
--
-- 1. `website_versions` — every publish freezes the school's current draft
--    into an immutable numbered snapshot, so "version history" in the
--    builder is shared across devices/admins instead of living in
--    per-browser localStorage. Rows are immutable: restores copy an older
--    snapshot back into the draft; they never edit a past row.
--
-- 2. `website_queries.review_status` — contact-form submissions now move
--    through open -> responded -> resolved in the admin builder, with the
--    school's reply text (`response_body`) and timestamp stored alongside.
--
-- Every statement is idempotent, so this file is safe to run more than once.

CREATE TABLE IF NOT EXISTS schoolers.website_versions (
    version_id     SERIAL PRIMARY KEY,
    school_id      INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    version_number INTEGER NOT NULL,
    content        JSONB   NOT NULL,
    published_at   TIMESTAMP DEFAULT now() NOT NULL,
    modified_by    INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at    TIMESTAMP DEFAULT now(),
    CONSTRAINT website_versions_school_version_uniq
        UNIQUE (school_id, version_number),
    CONSTRAINT website_versions_number_positive
        CHECK (version_number > 0)
);

CREATE INDEX IF NOT EXISTS ix_website_versions_school_number
    ON schoolers.website_versions (school_id, version_number);

-- Earlier development runs created these indexes under temporary names.
DROP INDEX IF EXISTS schoolers.website_versions_school_number_idx;

ALTER TABLE schoolers.website_queries
    ADD COLUMN IF NOT EXISTS review_status VARCHAR(12) NOT NULL DEFAULT 'open';

ALTER TABLE schoolers.website_queries
    ADD COLUMN IF NOT EXISTS response_body TEXT;

ALTER TABLE schoolers.website_queries
    ADD COLUMN IF NOT EXISTS responded_at TIMESTAMP;

DROP INDEX IF EXISTS ix_website_queries_school_status;
DROP INDEX IF EXISTS schoolers.website_queries_school_status_idx;
CREATE INDEX ix_website_queries_school_status
    ON schoolers.website_queries (school_id, review_status);

-- Backstop: the application enforces the same state machine, but a direct
-- SQL write still cannot put an unknown status into the table.
ALTER TABLE schoolers.website_queries
    DROP CONSTRAINT IF EXISTS website_queries_review_status_check;
ALTER TABLE schoolers.website_queries
    ADD CONSTRAINT website_queries_review_status_check
    CHECK (review_status IN ('open', 'responded', 'resolved'));