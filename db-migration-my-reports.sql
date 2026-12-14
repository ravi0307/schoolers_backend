-- My Reports module redesign: optional payslip breakdown on the payroll row.
--
-- The accounts grid has always stored one net figure per staff member per
-- month. The redesigned teacher Salary & Payslip report can show Basic,
-- Allowances, Gross and Deductions, but only when the school actually records
-- them. These columns are therefore nullable: existing rows keep NULL and the
-- API/report never fabricates a split for them.
--
-- Rollback:
--   ALTER TABLE schoolers.staff_salaries
--     DROP COLUMN IF EXISTS basic_salary,
--     DROP COLUMN IF EXISTS allowances,
--     DROP COLUMN IF EXISTS deductions,
--     DROP COLUMN IF EXISTS gross_salary;
--   DROP INDEX IF EXISTS schoolers.ix_staff_salaries_school_staff_month;

ALTER TABLE schoolers.staff_salaries
    ADD COLUMN IF NOT EXISTS basic_salary NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS allowances NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS deductions NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS gross_salary NUMERIC(12, 2);

-- The per-teacher report reads one staff member's months; the existing unique
-- constraint is on (staff_id, month), which already covers that lookup. This
-- wider index keeps the school-scoped query used by the report cheap.
CREATE INDEX IF NOT EXISTS ix_staff_salaries_school_staff_month
    ON schoolers.staff_salaries (school_id, staff_id, month);
