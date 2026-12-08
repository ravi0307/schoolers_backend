-- Keep newly provisioned school administrator accounts inactive until
-- credential email delivery is confirmed. Pending rows can be retried after
-- a worker interruption without storing a plaintext password.

ALTER TABLE IF EXISTS schoolers.users
    ADD COLUMN IF NOT EXISTS admin_credentials_pending BOOLEAN NOT NULL DEFAULT false;
