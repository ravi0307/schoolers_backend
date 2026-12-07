-- Backfill audit tool for leave_requests.staff_id ownership reconciliation
--
-- This migration runs as a READ-ONLY AUDIT to identify legacy leave rows that
-- CAN be matched to a staff record by (school_id, name, person_type, requester_type).
--
-- SECURITY WARNING: The backfill does NOT auto-assign ownership. A staff member who
-- existed when a leave was filed can later rename to the original owner's name. If they
-- become the only active match, auto-assigning would wrongly redirect the leave.
--
-- RECONCILIATION PROCESS:
-- 1. Run this migration
-- 2. Review the RAISE NOTICE logs for "POTENTIAL MATCH" rows
-- 3. Admin manually verifies ownership using HR records, employment dates, etc.
-- 4. UPDATE leave_requests.staff_id = X for verified rows
--
-- To run the audit (read-only):
--   psql -f db-migration-leave-staff-ownership.sql   # First add the column
--   psql -f db-migration-leave-staff-backfill.sql   # Then run this audit
--
-- Idempotent: re-running produces the same results for the same data.

DO $$
DECLARE
    rec RECORD;
    match_count INTEGER;
    candidate_staff_ids INTEGER[];
BEGIN
    RAISE NOTICE '=== Leave Request Staff Ownership Audit ===';
    RAISE NOTICE 'Legacy rows without staff_id: manually reconcile before assigning';
    RAISE NOTICE '';
    
    FOR rec IN
        SELECT lr.leave_id, lr.school_id, lr.requester_name, lr.requester_type, 
               lr.from_date, lr.to_date, lr.created_at, lr.is_active
        FROM schoolers.leave_requests lr
        WHERE lr.staff_id IS NULL
          AND lr.requester_type IN ('Teacher', 'Staff', 'Pilot')
          AND lr.is_active
        ORDER BY lr.school_id, lr.leave_id
    LOOP
        SELECT ARRAY_AGG(s.staff_id), COUNT(*)
        INTO candidate_staff_ids, match_count
        FROM schoolers.staff s
        WHERE s.school_id = rec.school_id
          AND s.is_active
          AND s.name = rec.requester_name
          AND (
              (rec.requester_type = 'Teacher' AND s.person_type IN ('teacher', 'admin'))
           OR (rec.requester_type = 'Staff' AND s.person_type IN ('staff', 'admin'))
           OR (rec.requester_type = 'Pilot' AND s.person_type = 'pilot')
          );

        IF match_count = 0 THEN
            RAISE NOTICE 'NO MATCH: leave_id=% school_id=% name="% type=% created_at=% - no active staff matches',
                rec.leave_id, rec.school_id, rec.requester_name, rec.requester_type, rec.created_at;
        ELSIF match_count = 1 THEN
            RAISE NOTICE 'POTENTIAL MATCH: leave_id=% school_id=% name="% type=% staff_id=% created_at=% - VERIFY: did this staff member still own this name at leave time?',
                rec.leave_id, rec.school_id, rec.requester_name, rec.requester_type, candidate_staff_ids[1], rec.created_at;
        ELSE
            RAISE NOTICE 'AMBIGUOUS: leave_id=% school_id=% name="% type=% count=% staff_ids=% - requires investigation',
                rec.leave_id, rec.school_id, rec.requester_name, rec.requester_type, match_count, candidate_staff_ids;
        END IF;
    END LOOP;

    RAISE NOTICE '';
    RAISE NOTICE '=== Audit complete. Check logs above for rows requiring manual reconciliation ===';
END $$;

-- Deployment notes:
-- This file is a READ-ONLY AUDIT tool. To reconcile a leave:
-- UPDATE schoolers.leave_requests 
-- SET staff_id = <verified_staff_id>
-- WHERE leave_id = <leave_id>;
--
-- DO NOT run as an automatic migration without verified ownership evidence.