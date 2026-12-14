-- Promotion dashboard: audit snapshot + class mappings (Phase 5 addendum).
--
-- The original enrollment/promotion migration created the batch and
-- enrollment tables but predates the dashboard's per-batch options snapshot,
-- class-map replay, and mandatory individual-promotion remarks. Every
-- statement is idempotent and additive, so it is safe to run more than once.

-- 1. Batch audit snapshot: which options were ticked and the class map
--    applied at commit time. Keeping it on the batch makes a receipt
--    self-describing even after live mappings change.
ALTER TABLE schoolers.promotion_batches
    ADD COLUMN IF NOT EXISTS options JSON;
ALTER TABLE schoolers.promotion_batches
    ADD COLUMN IF NOT EXISTS class_map JSON;

-- 2. Individual promotions must record why the decision was made.
ALTER TABLE schoolers.class_enrollments
    ADD COLUMN IF NOT EXISTS remarks VARCHAR(500);

-- 3. Configurable source-to-destination class mappings per promotion cycle.
CREATE TABLE IF NOT EXISTS schoolers.class_mappings (
    mapping_id SERIAL PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    source_year_id INTEGER NOT NULL REFERENCES schoolers.academic_years(year_id) ON DELETE CASCADE,
    target_year_id INTEGER NOT NULL REFERENCES schoolers.academic_years(year_id) ON DELETE CASCADE,
    source_class_id INTEGER NOT NULL REFERENCES schoolers.classes(class_id) ON DELETE CASCADE,
    destination_class_id INTEGER NOT NULL REFERENCES schoolers.classes(class_id) ON DELETE CASCADE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now(),
    CONSTRAINT class_mappings_cycle_class_key
        UNIQUE (school_id, source_year_id, target_year_id, source_class_id)
);
CREATE INDEX IF NOT EXISTS ix_class_mappings_school_target
    ON schoolers.class_mappings (school_id, target_year_id);
