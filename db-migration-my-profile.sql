-- Unified My Profile (wave 1): account profile photo.
--
-- The photo belongs to the login row, not to staff/parents: Master and
-- Sub-Master accounts have no person row at all, and a single account keeps
-- its avatar regardless of which person record it links to. NULL means "no
-- photo" and the UI falls back to the account's initials.
--
-- The value stored here is the public API URL
-- (/api/v1/auth/avatars/<uuid>.<ext>), never a filesystem path.
--
-- Idempotent: running this file again is a no-op. Apply explicitly to the
-- target database; the test suite builds its schema from the SQLAlchemy
-- models, not this file. Rollback is safe (the column is nullable and unread
-- by older code): ALTER TABLE schoolers.users DROP COLUMN IF EXISTS avatar_url;

ALTER TABLE IF EXISTS schoolers.users
    ADD COLUMN IF NOT EXISTS avatar_url VARCHAR(255);
