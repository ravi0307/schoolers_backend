-- Parent account reuse (enrollment → one account per parent-school).
--
-- The enrollment flows (POST /students, PATCH /students/{id}) now reuse an
-- existing ACTIVE parent of the same school matched by phone instead of
-- minting a duplicate parent identity + login for a second child of the
-- same household. This index makes the invariant hold under concurrent
-- enrolments: a second INSERT for the same (school, phone) is refused and
-- the service turns it into a 409 Conflict.
--
-- Partial (is_active only): a deactivated account's phone is free for a
-- genuine re-enrolment. Assessed existing data before applying: the
-- production schema had no duplicate (school_id, phone) pairs among active
-- parents, so creating the index requires no destructive cleanup.

CREATE UNIQUE INDEX IF NOT EXISTS parents_school_phone_active_unique
    ON schoolers.parents (school_id, phone)
    WHERE is_active;
