-- Holiday categories and descriptions.
--
-- Non-destructive: the holiday rows keep their primary keys, dates and names.
-- Categories are purely presentational (they drive the calendar legend and the
-- category filter) and are copied onto every date of a multi-day span because
-- `holidays` stores one row per calendar date.
--
-- Safe to run more than once: every statement is guarded.

ALTER TABLE IF EXISTS schoolers.holidays
    ADD COLUMN IF NOT EXISTS category VARCHAR(40);
ALTER TABLE IF EXISTS schoolers.holidays
    ADD COLUMN IF NOT EXISTS description VARCHAR(500);

-- Backfill the rows that predate categories so the redesign does not render a
-- wall of "Other". Only NULL values are touched; a category an administrator
-- already chose is never overwritten. Case-insensitive match because the seed
-- names vary in casing.
UPDATE schoolers.holidays
SET category = CASE
    WHEN lower(occasion) LIKE '%break%'
      OR lower(occasion) LIKE '%vacation%'
      OR lower(occasion) LIKE '%holiday%' THEN 'vacation'
    WHEN lower(occasion) LIKE '%diwali%'
      OR lower(occasion) LIKE '%christmas%'
      OR lower(occasion) LIKE '%holi%'
      OR lower(occasion) LIKE '%dussehra%'
      OR lower(occasion) LIKE '%ganesh%'
      OR lower(occasion) LIKE '%good friday%'
      OR lower(occasion) LIKE '%eid%'
      OR lower(occasion) LIKE '%navratri%' THEN 'religious'
    WHEN lower(occasion) LIKE '%independence%'
      OR lower(occasion) LIKE '%republic%'
      OR lower(occasion) LIKE '%gandhi%'
      OR lower(occasion) LIKE '%ambedkar%'
      OR lower(occasion) LIKE '%labour%'
      OR lower(occasion) LIKE '%foundation%' THEN 'national'
    ELSE 'other'
END
WHERE category IS NULL;

-- Default future inserts to 'other' for clients that do not send a category;
-- the API still validates the allowed values on every write.
ALTER TABLE IF EXISTS schoolers.holidays
    ALTER COLUMN category SET DEFAULT 'other';

-- The timetable resolves holidays by school and date; the existing unique
-- constraint already provides that index. A category filter only ever runs
-- alongside the school scope, so no new index is needed.
