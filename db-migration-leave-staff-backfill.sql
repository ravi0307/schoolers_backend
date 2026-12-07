-- Backfill leave_requests.staff_id for existing staff leave requests
--
-- Matches legacy rows (staff_id IS NULL, requester_type IN ('Teacher','Staff','Pilot'))
-- to a unique active staff member by (school_id, name, person_type) where the
-- staff record was created on or before the leave request. Only updates when
-- exactly one candidate exists; ambiguous rows remain NULL and are logged for
-- manual reconciliation.
--
-- The created_at guard prevents a staff member who renamed TO another person's
-- name AFTER a leave was filed from being matched as the owner. If the original
-- owner left/renamed, the row stays NULL and requires manual reconciliation.
--
-- Run AFTER db-migration-leave-staff-ownership.sql
-- Idempotent: re-running only processes still-NULL rows.

DO $$
DECLARE
    rec RECORD;
    match_count INTEGER;
    matched_staff_id INTEGER;
    updated_count INTEGER := 0;
    skipped_count INTEGER := 0;
BEGIN
    FOR rec IN
        SELECT lr.leave_id, lr.school_id, lr.requester_name, lr.requester_type, lr.created_at
        FROM schoolers.leave_requests lr
        WHERE lr.staff_id IS NULL
          AND lr.requester_type IN ('Teacher', 'Staff', 'Pilot')
          AND lr.is_active
    LOOP
        -- Map requester_type to person_type
        -- Teacher -> 'teacher', Staff -> 'staff', Pilot -> 'pilot'
        -- Note: Sub-Admin staff have person_type='admin' but requester_type='Teacher'/'Staff'
        -- We match on the staff role label as a fallback since person_type may be 'admin'
        SELECT COUNT(*), MAX(s.staff_id) INTO match_count, matched_staff_id
        FROM schoolers.staff s
        WHERE s.school_id = rec.school_id
          AND s.is_active
          AND s.name = rec.requester_name
          AND s.created_at <= rec.created_at  -- staff must have existed when leave was filed
          AND (
              (rec.requester_type = 'Teacher' AND s.person_type IN ('teacher', 'admin'))
           OR (rec.requester_type = 'Staff' AND s.person_type IN ('staff', 'admin'))
           OR (rec.requester_type = 'Pilot' AND s.person_type = 'pilot')
          );

        IF match_count = 1 THEN
            UPDATE schoolers.leave_requests
            SET staff_id = matched_staff_id
            WHERE leave_id = rec.leave_id;
            updated_count := updated_count + 1;
        ELSE
            -- Log for manual review: ambiguous (match_count > 1) or no match (match_count = 0)
            RAISE NOTICE 'leave_id=% school_id=% name=% type=% matches=% - SKIPPED (manual review needed)',
                rec.leave_id, rec.school_id, rec.requester_name, rec.requester_type, match_count;
            skipped_count := skipped_count + 1;
        END IF;
    END LOOP;

    RAISE NOTICE 'Backfill complete: % updated, % skipped for manual review', updated_count, skipped_count;
END $$;