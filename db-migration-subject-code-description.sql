-- Add optional subject code and description columns to the subjects catalog.
-- Both are nullable so existing subjects keep working without values.
-- code: short alphanumeric identifier (e.g. "MATH", "ENG-101"), max 20 chars.
-- description: free-text subject summary, max 200 chars.

ALTER TABLE IF EXISTS schoolers.subjects
    ADD COLUMN IF NOT EXISTS code VARCHAR(20);

ALTER TABLE IF EXISTS schoolers.subjects
    ADD COLUMN IF NOT EXISTS description VARCHAR(200);
