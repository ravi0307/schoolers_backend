-- Billing and immutable invoice snapshots. Existing school data is preserved.
--
-- Order matters: run this migration BEFORE deploying the updated services.
-- The shared School model now maps schools.gstin, schools.created_by_user_id,
-- and schools.billing_owner_user_id, so every service that queries schools
-- (not only billing) fails with UndefinedColumn until these columns exist. The
-- script is idempotent and does not require the new code, so applying it to
-- the running deployment first is safe.
ALTER TABLE IF EXISTS schoolers.schools
    ADD COLUMN IF NOT EXISTS gstin VARCHAR(15),
    ADD COLUMN IF NOT EXISTS created_by_user_id INTEGER,
    ADD COLUMN IF NOT EXISTS billing_owner_user_id INTEGER;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='schools_created_by_user_id_fkey'
      AND conrelid='schoolers.schools'::regclass) THEN
    ALTER TABLE schoolers.schools ADD CONSTRAINT schools_created_by_user_id_fkey
      FOREIGN KEY (created_by_user_id) REFERENCES schoolers.users(user_id) ON DELETE SET NULL;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='schools_billing_owner_user_id_fkey'
      AND conrelid='schoolers.schools'::regclass) THEN
    ALTER TABLE schoolers.schools ADD CONSTRAINT schools_billing_owner_user_id_fkey
      FOREIGN KEY (billing_owner_user_id) REFERENCES schoolers.users(user_id) ON DELETE SET NULL;
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS ix_schools_created_by_user_id
  ON schoolers.schools(created_by_user_id);
CREATE INDEX IF NOT EXISTS ix_schools_billing_owner_user_id
  ON schoolers.schools(billing_owner_user_id);
-- Supports school-correlated active-student counts in the billing list.
-- Keep this idempotent for existing deployments; create_all only handles
-- fresh schemas and does not add indexes to existing tables.
CREATE INDEX IF NOT EXISTS idx_students_school
  ON schoolers.students(school_id);

-- Invoice notices are transactionally queued with their invoice and sent by
-- the billing email worker. Install the shared outbox here so a billing-only
-- rollout cannot silently omit the table required for invoice notifications.
CREATE TABLE IF NOT EXISTS schoolers.email_deliveries (
    delivery_id SERIAL PRIMARY KEY,
    idempotency_key VARCHAR(64) NOT NULL UNIQUE,
    recipients VARCHAR(512) NOT NULL,
    subject VARCHAR(512) NOT NULL,
    body_text TEXT NOT NULL,
    body_html TEXT,
    state VARCHAR(16) NOT NULL DEFAULT 'Pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error VARCHAR(256),
    created_at TIMESTAMP DEFAULT now(),
    updated_at TIMESTAMP NOT NULL DEFAULT now(),
    sent_at TIMESTAMP,
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now(),
    CONSTRAINT email_deliveries_state_check
        CHECK (state IN ('Pending', 'Sending', 'Sent', 'Failed'))
);
ALTER TABLE schoolers.email_deliveries
    DROP CONSTRAINT IF EXISTS email_deliveries_state_check;
ALTER TABLE schoolers.email_deliveries
    ADD CONSTRAINT email_deliveries_state_check
        CHECK (state IN ('Pending', 'Sending', 'Sent', 'Failed'));
CREATE INDEX IF NOT EXISTS email_deliveries_state_updated_idx
    ON schoolers.email_deliveries(state, updated_at);

-- No automatic backfill on purpose. Ownership cannot be inferred from the old
-- schema: a school may have been created by Master or by a Sub-Master whose
-- account has since been renamed or removed. Guessing would hand a school's
-- invoices to the wrong Sub-Master. Pre-existing rows therefore keep both
-- created_by_user_id and billing_owner_user_id NULL, which leaves them
-- Master-only for both operational and billing purposes. Assign billing
-- ownership explicitly through the audited Master action
-- PATCH /schools/{school_id}/owner once ownership is verified. For a bulk
-- rollout, run that call per school from a verified list -- never a blanket
-- UPDATE here.

CREATE TABLE IF NOT EXISTS schoolers.school_billing_configs (
    config_id SERIAL PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    billing_cycle VARCHAR(12) NOT NULL DEFAULT 'monthly'
        CHECK (billing_cycle IN ('monthly','quarterly','yearly')),
    billing_months INTEGER NOT NULL DEFAULT 1
        CHECK (billing_months IN (1,3,12)),
    per_student_monthly_rate NUMERIC(12,2) NOT NULL DEFAULT 10
        CHECK (per_student_monthly_rate >= 10),
    minimum_monthly_charge NUMERIC(12,2) NOT NULL DEFAULT 1000
        CHECK (minimum_monthly_charge >= 1000),
    gst_rate NUMERIC(6,3) CHECK (gst_rate IS NULL OR gst_rate >= 0),
    is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    effective_from DATE NOT NULL DEFAULT CURRENT_DATE,
    created_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    updated_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    updated_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT school_billing_cycle_duration_check CHECK (
      (billing_cycle='monthly' AND billing_months=1) OR
      (billing_cycle='quarterly' AND billing_months=3) OR
      (billing_cycle='yearly' AND billing_months=12)
    )
);

-- Billing configuration is versioned by effective_from: the row that applies to
-- a billing period is the newest one whose effective_from is on or before that
-- period, so a scheduled change never rewrites the rate used by earlier
-- invoices. Drop the single-row-per-school constraint from the earlier draft
-- (if this script already ran) and replace it with one row per school and
-- effective month.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname='school_billing_configs_school_id_key'
      AND conrelid='schoolers.school_billing_configs'::regclass) THEN
    ALTER TABLE schoolers.school_billing_configs
      DROP CONSTRAINT school_billing_configs_school_id_key;
  END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS uq_school_billing_configs_school_effective
  ON schoolers.school_billing_configs(school_id, effective_from);

CREATE TABLE IF NOT EXISTS schoolers.billing_supplier_config (
    config_id INTEGER PRIMARY KEY DEFAULT 1 CHECK (config_id=1),
    supplier_name VARCHAR(180) NOT NULL,
    supplier_address VARCHAR(500) NOT NULL,
    supplier_state VARCHAR(80) NOT NULL,
    supplier_state_code VARCHAR(2),
    supplier_gstin VARCHAR(15),
    default_gst_rate NUMERIC(6,3) NOT NULL DEFAULT 18 CHECK (default_gst_rate >= 0),
    updated_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS schoolers.billing_invoice_sequences (
    financial_year VARCHAR(7) PRIMARY KEY,
    last_number INTEGER NOT NULL CHECK (last_number > 0),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS schoolers.billing_invoices (
    invoice_id SERIAL PRIMARY KEY,
    invoice_number VARCHAR(40) NOT NULL UNIQUE,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE RESTRICT,
    invoice_date DATE NOT NULL,
    due_date DATE NOT NULL,
    period_start DATE NOT NULL,
    period_end DATE NOT NULL,
    billing_cycle VARCHAR(12) NOT NULL CHECK (billing_cycle IN ('monthly','quarterly','yearly')),
    billing_months INTEGER NOT NULL CHECK (billing_months IN (1,3,12)),
    student_count_snapshot INTEGER NOT NULL CHECK (student_count_snapshot >= 0),
    per_student_rate_snapshot NUMERIC(12,2) NOT NULL,
    student_charge_snapshot NUMERIC(12,2) NOT NULL,
    minimum_monthly_charge_snapshot NUMERIC(12,2) NOT NULL,
    monthly_charge_snapshot NUMERIC(12,2) NOT NULL,
    taxable_amount NUMERIC(14,2) NOT NULL,
    gst_rate_snapshot NUMERIC(6,3) NOT NULL,
    gst_type VARCHAR(8) NOT NULL CHECK (gst_type IN ('intra','inter')),
    cgst_rate NUMERIC(6,3) NOT NULL DEFAULT 0,
    cgst_amount NUMERIC(14,2) NOT NULL DEFAULT 0,
    sgst_rate NUMERIC(6,3) NOT NULL DEFAULT 0,
    sgst_amount NUMERIC(14,2) NOT NULL DEFAULT 0,
    igst_rate NUMERIC(6,3) NOT NULL DEFAULT 0,
    igst_amount NUMERIC(14,2) NOT NULL DEFAULT 0,
    total_gst NUMERIC(14,2) NOT NULL,
    total_amount NUMERIC(14,2) NOT NULL,
    school_snapshot JSON NOT NULL,
    supplier_snapshot JSON NOT NULL,
    created_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT billing_invoice_period_check CHECK (period_end >= period_start),
    CONSTRAINT billing_invoice_total_check CHECK (total_amount = taxable_amount + total_gst),
    CONSTRAINT billing_invoice_exact_period_unique UNIQUE (school_id, period_start, period_end)
);

CREATE INDEX IF NOT EXISTS idx_billing_invoice_school_due
    ON schoolers.billing_invoices(school_id, due_date);
CREATE INDEX IF NOT EXISTS idx_billing_invoice_period
    ON schoolers.billing_invoices(period_start, period_end);

CREATE TABLE IF NOT EXISTS schoolers.billing_payments (
    payment_id SERIAL PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES schoolers.billing_invoices(invoice_id) ON DELETE RESTRICT,
    amount NUMERIC(14,2) NOT NULL CHECK (amount > 0),
    payment_date DATE NOT NULL,
    payment_reference VARCHAR(120),
    remarks VARCHAR(500),
    recorded_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_billing_payment_invoice
    ON schoolers.billing_payments(invoice_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_billing_payment_reference
    ON schoolers.billing_payments(invoice_id, payment_date, amount, payment_reference)
    WHERE payment_reference IS NOT NULL;
-- Replacement for the earlier draft index, which treated every unreferenced
-- payment with the same amount and date as a retry.
DROP INDEX IF EXISTS schoolers.uq_billing_payment_fingerprint;

CREATE TABLE IF NOT EXISTS schoolers.billing_audit_logs (
    audit_id SERIAL PRIMARY KEY,
    school_id INTEGER REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    invoice_id INTEGER REFERENCES schoolers.billing_invoices(invoice_id) ON DELETE SET NULL,
    action VARCHAR(40) NOT NULL,
    old_value JSON,
    new_value JSON,
    performed_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    performed_role VARCHAR(20) NOT NULL,
    performed_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_billing_audit_school_time
    ON schoolers.billing_audit_logs(school_id, performed_at);

-- A locked school row serializes invoice creation for one school in the API.
-- This exclusion constraint also prevents overlapping periods if another
-- writer bypasses the service. It includes both endpoints deliberately.
CREATE EXTENSION IF NOT EXISTS btree_gist;
DO $$ BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conname='billing_invoice_period_no_overlap'
      AND conrelid='schoolers.billing_invoices'::regclass
  ) THEN
    ALTER TABLE schoolers.billing_invoices
      ADD CONSTRAINT billing_invoice_period_no_overlap
      EXCLUDE USING gist (school_id WITH =, daterange(period_start, period_end, '[]') WITH &&);
  END IF;
END $$;

-- Issued invoice rows are historical snapshots and cannot be rewritten.
-- The only permitted UPDATE is one that clears the actor columns, which is how
-- the users FK ON DELETE SET NULL actions detach a deleted user; without this a
-- user who ever generated an invoice could not be deleted at all.
-- Each actor column (created_by, modified_by) may independently remain unchanged
-- or become NULL; PostgreSQL applies ON DELETE SET NULL actions separately.
CREATE OR REPLACE FUNCTION schoolers.reject_billing_invoice_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'UPDATE'
     AND (NEW.created_by IS NULL OR NEW.created_by = OLD.created_by)
     AND (NEW.modified_by IS NULL OR NEW.modified_by = OLD.modified_by)
     AND (to_jsonb(NEW) - 'created_by' - 'modified_by' - 'modified_at')
       = (to_jsonb(OLD) - 'created_by' - 'modified_by' - 'modified_at') THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'Issued billing invoices are immutable';
END;
$$;
DROP TRIGGER IF EXISTS billing_invoice_immutable ON schoolers.billing_invoices;
CREATE TRIGGER billing_invoice_immutable
BEFORE UPDATE OR DELETE ON schoolers.billing_invoices
FOR EACH ROW EXECUTE FUNCTION schoolers.reject_billing_invoice_mutation();
