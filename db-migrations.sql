-- Keep the seeded database compatible with the current SQLAlchemy models.
ALTER TABLE IF EXISTS schoolers.schools
    ADD COLUMN IF NOT EXISTS logo_url VARCHAR(255);

ALTER TABLE IF EXISTS schoolers.periods
    ALTER COLUMN period_time TYPE VARCHAR(31);

ALTER TABLE IF EXISTS schoolers.timetable_entries
    ADD COLUMN IF NOT EXISTS school_id INTEGER,
    ADD COLUMN IF NOT EXISTS period_start_time TIME,
    ADD COLUMN IF NOT EXISTS period_end_time TIME,
    ADD COLUMN IF NOT EXISTS created_on TIMESTAMP DEFAULT timezone('Asia/Kolkata', now()),
    ADD COLUMN IF NOT EXISTS created_by INTEGER;

UPDATE schoolers.timetable_entries te
SET school_id = c.school_id
FROM schoolers.classes c
WHERE te.class_id = c.class_id
  AND te.school_id IS NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'timetable_entries_school_id_fkey'
          AND conrelid = 'schoolers.timetable_entries'::regclass
    ) THEN
        ALTER TABLE schoolers.timetable_entries
            ADD CONSTRAINT timetable_entries_school_id_fkey
            FOREIGN KEY (school_id) REFERENCES schoolers.schools(school_id)
            ON DELETE CASCADE;
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'timetable_entries_created_by_fkey'
          AND conrelid = 'schoolers.timetable_entries'::regclass
    ) THEN
        ALTER TABLE schoolers.timetable_entries
            ADD CONSTRAINT timetable_entries_created_by_fkey
            FOREIGN KEY (created_by) REFERENCES schoolers.users(user_id)
            ON DELETE SET NULL;
    END IF;
END $$;

ALTER TABLE IF EXISTS schoolers.timetable_entries
    ALTER COLUMN school_id SET NOT NULL;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'schoolers'
          AND table_name = 'broadcasts'
          AND column_name = 'from_name'
    ) AND NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'schoolers'
          AND table_name = 'broadcasts'
          AND column_name = 'role_name'
    ) THEN
        ALTER TABLE schoolers.broadcasts RENAME COLUMN from_name TO role_name;
    END IF;
END $$;

ALTER TABLE IF EXISTS schoolers.broadcasts
    ADD COLUMN IF NOT EXISTS sender_name VARCHAR(100) NOT NULL DEFAULT '';

-- Who wrote each broadcast. sender_name cannot answer "is this mine?": two
-- admins both post as "Admin", so a client comparing names files one admin's
-- messages under another's (or, when the name it holds differs from the label
-- the server stored, under nobody's, which is every message ending up in
-- Received). Existing rows stay NULL -- they predate authorship and are not
-- guessed at, since guessing wrong is the bug being fixed.
ALTER TABLE IF EXISTS schoolers.broadcasts
    ADD COLUMN IF NOT EXISTS sender_user_id INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS broadcasts_sender_user_idx
    ON schoolers.broadcasts (sender_user_id);

ALTER TABLE IF EXISTS schoolers.broadcasts
    ALTER COLUMN created_at SET DEFAULT timezone('Asia/Kolkata', now());

CREATE OR REPLACE FUNCTION schoolers.set_broadcast_created_at_ist()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.created_at := timezone('Asia/Kolkata', now());
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS broadcasts_set_created_at_ist ON schoolers.broadcasts;

CREATE TRIGGER broadcasts_set_created_at_ist
BEFORE UPDATE ON schoolers.broadcasts
FOR EACH ROW
EXECUTE FUNCTION schoolers.set_broadcast_created_at_ist();

ALTER TABLE IF EXISTS schoolers.staff
    ADD COLUMN IF NOT EXISTS email VARCHAR(120),
    ADD COLUMN IF NOT EXISTS date_of_birth DATE,
    ADD COLUMN IF NOT EXISTS marital_status VARCHAR(20),
    ADD COLUMN IF NOT EXISTS gender VARCHAR(20),
    ADD COLUMN IF NOT EXISTS present_address VARCHAR(255),
    ADD COLUMN IF NOT EXISTS permanent_address VARCHAR(255),
    ADD COLUMN IF NOT EXISTS aadhaar_card VARCHAR(30),
    ADD COLUMN IF NOT EXISTS emergency_number VARCHAR(30),
    ADD COLUMN IF NOT EXISTS driving_license VARCHAR(40),
    ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;

ALTER TABLE IF EXISTS schoolers.parents
    ADD COLUMN IF NOT EXISTS address VARCHAR(255),
    ADD COLUMN IF NOT EXISTS emergency_number VARCHAR(30);

ALTER TABLE IF EXISTS schoolers.teachers
    ADD COLUMN IF NOT EXISTS staff_id INTEGER UNIQUE REFERENCES schoolers.staff(staff_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS present_address VARCHAR(255),
    ADD COLUMN IF NOT EXISTS permanent_address VARCHAR(255),
    ADD COLUMN IF NOT EXISTS date_of_birth DATE,
    ADD COLUMN IF NOT EXISTS emergency_number VARCHAR(30),
    ADD COLUMN IF NOT EXISTS gender VARCHAR(20);

ALTER TABLE IF EXISTS schoolers.route_students
    ADD COLUMN IF NOT EXISTS status VARCHAR(10) NOT NULL DEFAULT 'pending';

ALTER TABLE IF EXISTS schoolers.route_students
    ADD COLUMN IF NOT EXISTS pickup_stop_id INTEGER REFERENCES schoolers.route_stops(stop_id) ON DELETE SET NULL;

ALTER TABLE IF EXISTS schoolers.route_students
    ADD COLUMN IF NOT EXISTS drop_stop_id INTEGER REFERENCES schoolers.route_stops(stop_id) ON DELETE SET NULL;

CREATE TABLE IF NOT EXISTS schoolers.vehicles (
    vehicle_id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    vehicle_number VARCHAR(30) NOT NULL,
    vehicle_type VARCHAR(40),
    registration_number VARCHAR(40) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    CONSTRAINT vehicles_school_vehicle_number_key UNIQUE (school_id, vehicle_number)
);

CREATE TABLE IF NOT EXISTS schoolers.pilots (
    pilot_id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    user_id INTEGER NOT NULL UNIQUE REFERENCES schoolers.users(user_id) ON DELETE CASCADE,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    full_name VARCHAR(100) NOT NULL,
    email VARCHAR(120),
    phone VARCHAR(30) NOT NULL,
    present_address VARCHAR(255),
    permanent_address VARCHAR(255),
    aadhaar_number VARCHAR(30),
    dl_number VARCHAR(40),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE IF EXISTS schoolers.pilots
    ADD COLUMN IF NOT EXISTS staff_id INTEGER UNIQUE
    REFERENCES schoolers.staff(staff_id) ON DELETE SET NULL;

-- A student may belong to only one transport route at a time.
DELETE FROM schoolers.route_students older
USING schoolers.route_students newer
WHERE older.student_id = newer.student_id
  AND older.id > newer.id;

CREATE UNIQUE INDEX IF NOT EXISTS route_students_student_id_key
    ON schoolers.route_students (student_id);

-- Route-scoped broadcasts: a pilot can broadcast to the admins, teachers, and
-- the parents of the students riding a specific route.
ALTER TABLE IF EXISTS schoolers.broadcasts
    ADD COLUMN IF NOT EXISTS route_id INTEGER;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'broadcasts_route_id_fkey'
          AND conrelid = 'schoolers.broadcasts'::regclass
    ) THEN
        ALTER TABLE schoolers.broadcasts
            ADD CONSTRAINT broadcasts_route_id_fkey
            FOREIGN KEY (route_id) REFERENCES schoolers.routes(route_id)
            ON DELETE CASCADE;
    END IF;
END $$;

ALTER TABLE IF EXISTS schoolers.broadcasts
    DROP CONSTRAINT IF EXISTS broadcasts_scope_check,
    ADD CONSTRAINT broadcasts_scope_check
    CHECK (scope IN ('school', 'class', 'route', 'pilot'));

-- Attendance must be one row per (student, day): the bulk /attendance/mark
-- endpoint upserts with ON CONFLICT (student_id, date), which requires a
-- matching unique constraint. Tables created before this migration may also
-- lack a primary key on attendance_id, so backfill both idempotently.
DELETE FROM schoolers.attendance a
USING schoolers.attendance b
WHERE a.student_id = b.student_id
  AND a.date = b.date
  AND (a.attendance_id < b.attendance_id
       OR (a.attendance_id = b.attendance_id AND a.ctid < b.ctid));

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'attendance_pkey'
          AND conrelid = 'schoolers.attendance'::regclass
    ) THEN
        ALTER TABLE schoolers.attendance
            ADD PRIMARY KEY (attendance_id);
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'attendance_student_date_key'
          AND conrelid = 'schoolers.attendance'::regclass
    ) THEN
        ALTER TABLE schoolers.attendance
            ADD CONSTRAINT attendance_student_date_key UNIQUE (student_id, date);
    END IF;
END $$;

-- Audit: record which user account last changed a mark (teacher edits also
-- keep updated_by = teachers.teacher_id; admins have no teacher row).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'schoolers'
          AND table_name = 'marks'
          AND column_name = 'updated_by_user'
    ) THEN
        ALTER TABLE schoolers.marks ADD COLUMN updated_by_user INTEGER;
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'marks_updated_by_user_fkey'
          AND conrelid = 'schoolers.marks'::regclass
    ) THEN
        ALTER TABLE schoolers.marks
            ADD CONSTRAINT marks_updated_by_user_fkey
            FOREIGN KEY (updated_by_user) REFERENCES schoolers.users(user_id);
    END IF;
END $$;

-- Password reset: one-time token (stored hashed) plus its expiry on the
-- users row, so resetting a password requires the token, not just the
-- identifier.
ALTER TABLE IF EXISTS schoolers.users
    ADD COLUMN IF NOT EXISTS email VARCHAR(255);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'schoolers'
          AND table_name = 'users'
          AND column_name = 'password_reset_token'
    ) THEN
        ALTER TABLE schoolers.users ADD COLUMN password_reset_token VARCHAR(255);
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'schoolers'
          AND table_name = 'users'
          AND column_name = 'password_reset_token_expires_at'
    ) THEN
        ALTER TABLE schoolers.users ADD COLUMN password_reset_token_expires_at TIMESTAMP;
    END IF;
END $$;

-- Audit trail: record who modified each row and when. Applied uniformly to
-- every domain table. modified_by references users.user_id and is left NULL
-- for seed/system writes; the application stamps it via common.audit per
-- request, and modified_at is bumped server-side on every update.
ALTER TABLE IF EXISTS schoolers.schools
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.school_notifications
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.subjects
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.classes
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.periods
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.holidays
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.teachers
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.teacher_class_subjects
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.staff
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.parents
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.students
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.parent_student
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.routes
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.vehicles
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.route_stops
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.route_students
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.timetable_entries
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.attendance
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.marks
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.leave_requests
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.leave_requests
    ADD COLUMN IF NOT EXISTS review_remark VARCHAR(500);

ALTER TABLE IF EXISTS schoolers.leave_requests
    ADD COLUMN IF NOT EXISTS leave_type VARCHAR(30);

ALTER TABLE IF EXISTS schoolers.leave_requests
    ADD COLUMN IF NOT EXISTS attachment_url VARCHAR(500);

-- Leave ownership: bind Teacher/Staff/Pilot requests to the stable staff row so
-- a self-service name change cannot redirect /leave/mine history. Mirrors
-- db-migration-leave-staff-ownership.sql; legacy rows stay NULL until an admin
-- reconciles them with verified employment evidence (see the audit script).
ALTER TABLE IF EXISTS schoolers.leave_requests
    ADD COLUMN IF NOT EXISTS staff_id INTEGER;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE c.conname = 'leave_requests_staff_id_fkey'
          AND n.nspname = 'schoolers'
          AND t.relname = 'leave_requests'
    ) THEN
        ALTER TABLE IF EXISTS schoolers.leave_requests
            ADD CONSTRAINT leave_requests_staff_id_fkey
            FOREIGN KEY (staff_id)
            REFERENCES schoolers.staff (staff_id)
            ON DELETE SET NULL;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS leave_requests_staff_id_idx
    ON schoolers.leave_requests (staff_id)
    WHERE staff_id IS NOT NULL;

ALTER TABLE IF EXISTS schoolers.broadcasts
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.media
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.barter_listings
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.activities
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.users
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

ALTER TABLE IF EXISTS schoolers.pilots
    ADD COLUMN IF NOT EXISTS modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP DEFAULT now();

-- Media/gallery: store the actual file behind each album entry.
ALTER TABLE IF EXISTS schoolers.media
    ADD COLUMN IF NOT EXISTS file_url VARCHAR(255),
    ADD COLUMN IF NOT EXISTS media_kind VARCHAR(10);

-- Who uploaded each gallery item. Staff may only edit or remove media they
-- uploaded, which needs a user id to compare against: posted_by is a display
-- label, so two teachers sharing a name (or a renamed teacher) would make a
-- name comparison attribute one person's upload to another. Existing rows stay
-- NULL -- they predate authorship and are deliberately not guessed at, so they
-- remain admin-only.
ALTER TABLE IF EXISTS schoolers.media
    ADD COLUMN IF NOT EXISTS uploader_user_id INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS media_uploader_user_idx
    ON schoolers.media (uploader_user_id);

-- The visual builder replaces the legacy multi-page website. Existing website
-- settings, pages, and testimonials are intentionally retired with the old UI.
DROP TABLE IF EXISTS schoolers.website_pages CASCADE;
DROP TABLE IF EXISTS schoolers.website_testimonials CASCADE;
DROP TABLE IF EXISTS schoolers.website_settings CASCADE;

CREATE TABLE IF NOT EXISTS schoolers.website_builder_sites (
    school_id INTEGER PRIMARY KEY REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    draft JSONB NOT NULL,
    published JSONB,
    published_at TIMESTAMP,
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now()
);

CREATE TABLE IF NOT EXISTS schoolers.website_queries (
    query_id SERIAL PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    name VARCHAR(120) NOT NULL,
    email VARCHAR(254) NOT NULL,
    message TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now()
);

CREATE INDEX IF NOT EXISTS website_queries_school_created_idx
    ON schoolers.website_queries (school_id, created_at DESC, query_id DESC);

-- Master portal: school admin's name, used to generate the school login.
ALTER TABLE IF EXISTS schoolers.schools
    ADD COLUMN IF NOT EXISTS first_name VARCHAR(100),
    ADD COLUMN IF NOT EXISTS last_name VARCHAR(100);

-- Per-school subject catalogs: subjects are no longer a single global list.
-- Each school manages its own (school_id + name unique, name alone is not).
-- Existing global rows are claimed by the primary seeded school (id 1).
ALTER TABLE IF EXISTS schoolers.subjects
    ADD COLUMN IF NOT EXISTS school_id INTEGER;

UPDATE schoolers.subjects SET school_id = 1 WHERE school_id IS NULL;

ALTER TABLE IF EXISTS schoolers.subjects
    ALTER COLUMN school_id SET NOT NULL,
    ADD CONSTRAINT subjects_school_id_fkey
        FOREIGN KEY (school_id) REFERENCES schoolers.schools(school_id) ON DELETE CASCADE;

ALTER TABLE IF EXISTS schoolers.subjects
    DROP CONSTRAINT IF EXISTS subjects_name_key;

ALTER TABLE IF EXISTS schoolers.subjects
    ADD CONSTRAINT subjects_school_id_name_key UNIQUE (school_id, name);

-- Subjects are soft-deletable: deactivating one hides it from new assignments
-- while keeping marks/timetable references intact; it can be reactivated.
ALTER TABLE IF EXISTS schoolers.subjects
    ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT true;

-- ============================================================================
-- STAFF / TEACHER / PILOT UNIFICATION
-- Phase 1 (additive): new staff columns, pilot driver fields, staff attendance.
-- ============================================================================

-- staff becomes the single record for every employee. role stays free text
-- (the "Other staff" form sends a custom label); person_type is the reliable
-- discriminator that teaching assignments and reporting filter on.
ALTER TABLE IF EXISTS schoolers.staff
    ADD COLUMN IF NOT EXISTS role_title VARCHAR(100),
    ADD COLUMN IF NOT EXISTS person_type VARCHAR(20) NOT NULL DEFAULT 'staff';

ALTER TABLE IF EXISTS schoolers.staff
    DROP CONSTRAINT IF EXISTS staff_person_type_check;

ALTER TABLE IF EXISTS schoolers.staff
    ADD CONSTRAINT staff_person_type_check
        CHECK (person_type::text = ANY (ARRAY[
            'teacher'::character varying, 'pilot'::character varying,
            'admin'::character varying, 'staff'::character varying
        ]::text[]));

CREATE INDEX IF NOT EXISTS idx_staff_person_type
    ON schoolers.staff(school_id, person_type);

-- Driver-specific fields that a generic staff row should not carry.
ALTER TABLE IF EXISTS schoolers.pilots
    ADD COLUMN IF NOT EXISTS license_expiry DATE,
    ADD COLUMN IF NOT EXISTS route_id INTEGER;

ALTER TABLE IF EXISTS schoolers.pilots
    DROP CONSTRAINT IF EXISTS pilots_route_id_fkey;

ALTER TABLE IF EXISTS schoolers.pilots
    ADD CONSTRAINT pilots_route_id_fkey
        FOREIGN KEY (route_id) REFERENCES schoolers.routes(route_id) ON DELETE SET NULL;

-- One driver per route. Postgres allows repeated NULLs, so unassigned pilots
-- are unaffected.
CREATE UNIQUE INDEX IF NOT EXISTS uq_pilots_route_id
    ON schoolers.pilots(route_id) WHERE route_id IS NOT NULL;

-- pilots.user_id becomes optional: the pilot account is now reachable through
-- users.linked_person_id -> staff.staff_id, so the dedicated link is redundant.
ALTER TABLE IF EXISTS schoolers.pilots
    ALTER COLUMN user_id DROP NOT NULL;

-- Dated attendance for every staff member. This replaces the single-value
-- teachers.attendance_status column, which could not record history.
CREATE TABLE IF NOT EXISTS schoolers.staff_attendance (
    attendance_id SERIAL PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    staff_id INTEGER NOT NULL REFERENCES schoolers.staff(staff_id) ON DELETE CASCADE,
    date DATE NOT NULL,
    status VARCHAR(10) NOT NULL,
    check_in TIME,
    check_out TIME,
    remarks VARCHAR(255),
    marked_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT staff_attendance_staff_id_date_key UNIQUE (staff_id, date),
    CONSTRAINT staff_attendance_status_check
        CHECK (status::text = ANY (ARRAY[
            'Present'::character varying, 'Absent'::character varying,
            'On leave'::character varying, 'Half day'::character varying
        ]::text[]))
);

CREATE INDEX IF NOT EXISTS idx_staff_attendance_school_date
    ON schoolers.staff_attendance(school_id, date);

-- ============================================================================
-- STAFF / TEACHER / PILOT UNIFICATION
-- Phase 2-4 (destructive): fold teachers + pilots into staff.
--
-- teacher_id is retired as a column everywhere and survives only as a
-- read-only API alias of staff_id, so existing clients keep working.
-- ============================================================================

-- A1. Give every teacher a staff row. Teachers that already had staff_id NULL
--     (API-created ones never got a staff row) are matched on school+name+phone.
INSERT INTO schoolers.staff
    (school_id, name, role, role_title, person_type, phone, email,
     present_address, permanent_address, date_of_birth, emergency_number,
     gender, is_active, created_at)
SELECT t.school_id, t.name, 'Teacher', t.role_title, 'teacher', t.phone, t.email,
       t.present_address, t.permanent_address, t.date_of_birth, t.emergency_number,
       t.gender, t.is_active, COALESCE(t.created_at, now())
FROM schoolers.teachers t
WHERE t.staff_id IS NULL;

UPDATE schoolers.teachers t
SET staff_id = s.staff_id
FROM schoolers.staff s
WHERE t.staff_id IS NULL
  AND s.school_id = t.school_id AND s.name = t.name AND s.phone = t.phone;

-- A2. Mark the staff rows that are teachers, carrying over the job title.
UPDATE schoolers.staff s
SET person_type = 'teacher',
    role_title = COALESCE(s.role_title, t.role_title)
FROM schoolers.teachers t
WHERE t.staff_id = s.staff_id;

-- A3. Adopt the generic staff identity onto the pilot rows, then drop the
--     duplicated personal columns. dl_number/aadhaar already exist on staff.
UPDATE schoolers.pilots p
SET full_name = s.name,
    email = s.email,
    phone = s.phone,
    present_address = s.present_address,
    permanent_address = s.permanent_address,
    aadhaar_number = s.aadhaar_card
FROM schoolers.staff s
WHERE p.staff_id = s.staff_id;

-- A4. Pilot logins now resolve through users.linked_person_id -> staff.staff_id.
UPDATE schoolers.users u
SET linked_person_id = p.staff_id
FROM schoolers.pilots p
WHERE p.user_id = u.user_id;

-- A5. Teacher logins resolve to the same staff space.
UPDATE schoolers.users u
SET linked_person_id = t.staff_id
FROM schoolers.teachers t
WHERE t.teacher_id = u.linked_person_id
  AND u.role = 'teacher'
  AND t.staff_id IS NOT NULL;

-- B0. Rewrite the stored teacher ids to the new staff ids BEFORE the columns
--     are renamed. A bare RENAME keeps the old numbers, which would silently
--     point every assignment at an unrelated staff row (teacher 2 -> staff 2).
--     This must run while schoolers.teachers still exists.
UPDATE schoolers.teacher_class_subjects tcs
SET teacher_id = t.staff_id
FROM schoolers.teachers t
WHERE tcs.teacher_id = t.teacher_id AND t.staff_id IS NOT NULL;

UPDATE schoolers.timetable_entries te
SET teacher_id = t.staff_id
FROM schoolers.teachers t
WHERE te.teacher_id = t.teacher_id AND t.staff_id IS NOT NULL;

UPDATE schoolers.classes c
SET class_teacher_id = t.staff_id
FROM schoolers.teachers t
WHERE c.class_teacher_id = t.teacher_id AND t.staff_id IS NOT NULL;

-- Any teacher id with no matching staff row would be left dangling; null it out
-- so the new SET NULL / cascade semantics apply instead of a wrong reference.
UPDATE schoolers.teacher_class_subjects tcs
SET teacher_id = NULL
WHERE teacher_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM schoolers.teachers t WHERE t.teacher_id = tcs.teacher_id);

UPDATE schoolers.timetable_entries te
SET teacher_id = NULL
WHERE teacher_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM schoolers.teachers t WHERE t.teacher_id = te.teacher_id);

UPDATE schoolers.classes c
SET class_teacher_id = NULL
WHERE class_teacher_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM schoolers.teachers t WHERE t.teacher_id = c.class_teacher_id);

-- B. Repoint the five foreign keys off teachers.teacher_id.
ALTER TABLE schoolers.teacher_class_subjects DROP CONSTRAINT IF EXISTS teacher_class_subjects_teacher_id_fkey;
ALTER TABLE schoolers.teacher_class_subjects RENAME COLUMN teacher_id TO staff_id;
ALTER TABLE schoolers.teacher_class_subjects DROP CONSTRAINT IF EXISTS teacher_class_subjects_teacher_id_class_id_subject_id_key;
ALTER TABLE schoolers.teacher_class_subjects ADD CONSTRAINT teacher_class_subjects_staff_id_class_id_subject_id_key UNIQUE (staff_id, class_id, subject_id);
ALTER TABLE schoolers.teacher_class_subjects ADD CONSTRAINT teacher_class_subjects_staff_id_fkey FOREIGN KEY (staff_id) REFERENCES schoolers.staff(staff_id) ON DELETE CASCADE;

ALTER TABLE schoolers.timetable_entries DROP CONSTRAINT IF EXISTS timetable_entries_teacher_id_fkey;
ALTER TABLE schoolers.timetable_entries RENAME COLUMN teacher_id TO staff_id;
ALTER TABLE schoolers.timetable_entries ADD CONSTRAINT timetable_entries_staff_id_fkey FOREIGN KEY (staff_id) REFERENCES schoolers.staff(staff_id) ON DELETE SET NULL;

ALTER TABLE schoolers.classes DROP CONSTRAINT IF EXISTS classes_class_teacher_id_fkey;
ALTER TABLE schoolers.classes DROP CONSTRAINT IF EXISTS fk_classes_teacher;
ALTER TABLE schoolers.classes RENAME COLUMN class_teacher_id TO class_teacher_staff_id;
ALTER TABLE schoolers.classes ADD CONSTRAINT classes_class_teacher_staff_id_fkey FOREIGN KEY (class_teacher_staff_id) REFERENCES schoolers.staff(staff_id) ON DELETE SET NULL;

ALTER TABLE schoolers.attendance DROP CONSTRAINT IF EXISTS attendance_marked_by_fkey;
ALTER TABLE schoolers.attendance DROP COLUMN IF EXISTS marked_by;
ALTER TABLE schoolers.attendance ADD COLUMN IF NOT EXISTS marked_by INTEGER;
ALTER TABLE schoolers.attendance ADD CONSTRAINT attendance_marked_by_fkey FOREIGN KEY (marked_by) REFERENCES schoolers.staff(staff_id) ON DELETE SET NULL;

ALTER TABLE schoolers.marks DROP CONSTRAINT IF EXISTS marks_updated_by_fkey;
ALTER TABLE schoolers.marks DROP COLUMN IF EXISTS updated_by;
ALTER TABLE schoolers.marks ADD COLUMN IF NOT EXISTS updated_by INTEGER;
ALTER TABLE schoolers.marks ADD CONSTRAINT marks_updated_by_fkey FOREIGN KEY (updated_by) REFERENCES schoolers.staff(staff_id) ON DELETE SET NULL;

-- C. Retire the teachers table and the free-text route driver.
DROP TABLE IF EXISTS schoolers.teachers;
ALTER TABLE schoolers.routes DROP COLUMN IF EXISTS driver_name;

-- D. Reduce pilots to the driver-specific fields only.
ALTER TABLE schoolers.pilots DROP CONSTRAINT IF EXISTS pilots_user_id_fkey;
ALTER TABLE schoolers.pilots DROP CONSTRAINT IF EXISTS pilots_school_id_fkey;
ALTER TABLE schoolers.pilots DROP COLUMN IF EXISTS user_id;
ALTER TABLE schoolers.pilots DROP COLUMN IF EXISTS school_id;
ALTER TABLE schoolers.pilots DROP COLUMN IF EXISTS full_name;
ALTER TABLE schoolers.pilots DROP COLUMN IF EXISTS email;
ALTER TABLE schoolers.pilots DROP COLUMN IF EXISTS phone;
ALTER TABLE schoolers.pilots DROP COLUMN IF EXISTS present_address;
ALTER TABLE schoolers.pilots DROP COLUMN IF EXISTS permanent_address;
ALTER TABLE schoolers.pilots DROP COLUMN IF EXISTS aadhaar_number;
ALTER TABLE schoolers.pilots DROP COLUMN IF EXISTS dl_number;
ALTER TABLE schoolers.pilots DROP COLUMN IF EXISTS created_at;

-- staff_id is now mandatory and cascading, matching the model.
DELETE FROM schoolers.pilots WHERE staff_id IS NULL;
ALTER TABLE schoolers.pilots DROP CONSTRAINT IF EXISTS pilots_staff_id_fkey;
ALTER TABLE schoolers.pilots ALTER COLUMN staff_id SET NOT NULL;
ALTER TABLE schoolers.pilots ADD CONSTRAINT pilots_staff_id_fkey FOREIGN KEY (staff_id) REFERENCES schoolers.staff(staff_id) ON DELETE CASCADE;

-- E. The denormalised single-value attendance column lived on teachers and
--    goes away with the table; the dated staff_attendance table replaces it.

-- ============================================================================
-- ACCOUNTS: staff salaries and student fees
-- ============================================================================
-- One row per person per calendar month. `month` is a 'YYYY-MM' string because
-- the admin view is a six-column month grid and a month bucket has no day.
-- The unique constraints make a second payment for the same month overwrite
-- the first rather than add a row, which is what the grid expects: one figure
-- per cell.
--
-- school_id is denormalised even though staff and students are already
-- school-scoped: the sheet read is a single query filtered by school, and the
-- column makes the ownership of a payment explicit rather than something a
-- join has to be trusted to derive.
--
-- amount is NUMERIC, never float: money does not belong in binary floating
-- point. The API returns it as a JSON number for the admin display total.

CREATE TABLE IF NOT EXISTS schoolers.staff_salaries (
    salary_id SERIAL PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    staff_id INTEGER NOT NULL REFERENCES schoolers.staff(staff_id) ON DELETE CASCADE,
    month VARCHAR(7) NOT NULL,
    amount NUMERIC(12, 2) NOT NULL,
    paid_on DATE,
    note VARCHAR(200),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT staff_salaries_staff_id_month_key UNIQUE (staff_id, month),
    CONSTRAINT staff_salaries_month_check
        CHECK (month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),
    CONSTRAINT staff_salaries_amount_check CHECK (amount >= 0)
);

CREATE TABLE IF NOT EXISTS schoolers.student_fees (
    fee_id SERIAL PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    student_id INTEGER NOT NULL REFERENCES schoolers.students(student_id) ON DELETE CASCADE,
    month VARCHAR(7) NOT NULL,
    amount NUMERIC(12, 2) NOT NULL,
    paid_on DATE,
    note VARCHAR(200),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT student_fees_student_id_month_key UNIQUE (student_id, month),
    CONSTRAINT student_fees_month_check
        CHECK (month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),
    CONSTRAINT student_fees_amount_check CHECK (amount >= 0)
);

-- The accounts grid is useless without an index per school over the month
-- column: the sheet read filters on school_id AND month IN (six values).
CREATE INDEX IF NOT EXISTS staff_salaries_school_month_idx
    ON schoolers.staff_salaries (school_id, month);
CREATE INDEX IF NOT EXISTS student_fees_school_month_idx
    ON schoolers.student_fees (school_id, month);

-- ============================================================================
-- SUPPORT: admin-raised tickets to the master admin, with a message thread
-- ============================================================================
-- A school admin raises an issue about the portal and the master admin works
-- it. The ticket is the listable summary (school, subject, status); the
-- conversation lives on support_ticket_messages so a ticket carries its whole
-- trail without the list query dragging every body along.
--
-- created_by_name / author_name are denormalised for the same reason
-- leave_requests.requester_name is: the display name lives on the linked staff
-- row and is resolved server-side, and a ticket should stay readable even if
-- that account is later removed. attachments is a JSON list of URLs minted by
-- the existing upload endpoints -- support stores references, never files.

CREATE TABLE IF NOT EXISTS schoolers.support_tickets (
    ticket_id SERIAL PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    created_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    created_by_name VARCHAR(100) NOT NULL,
    subject VARCHAR(200) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'Open',
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT support_tickets_status_check
        CHECK (status IN ('Open','In progress','Assigned','Completed','Cancelled'))
);

CREATE TABLE IF NOT EXISTS schoolers.support_ticket_messages (
    message_id SERIAL PRIMARY KEY,
    ticket_id INTEGER NOT NULL REFERENCES schoolers.support_tickets(ticket_id) ON DELETE CASCADE,
    author_user_id INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    author_role VARCHAR(20) NOT NULL,
    author_name VARCHAR(100) NOT NULL,
    body TEXT NOT NULL,
    attachments JSON NOT NULL DEFAULT '[]',
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT support_ticket_messages_role_check
        CHECK (author_role IN ('admin','master','submaster','subadmin'))
);

-- The admin queue filters school + status and orders newest-first; the master
-- inbox filters status alone across every school. One index per read path.
CREATE INDEX IF NOT EXISTS support_tickets_school_status_idx
    ON schoolers.support_tickets (school_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS support_tickets_status_idx
    ON schoolers.support_tickets (status, created_at DESC);
CREATE INDEX IF NOT EXISTS support_ticket_messages_ticket_idx
    ON schoolers.support_ticket_messages (ticket_id, created_at);

-- ============================================================================
-- TRANSPORT TRIP HISTORY: durable historical trip records
-- ============================================================================
-- The existing pick/drop model tracks only the *current* student status on a
-- route (route_students.status, overwritten on every pilot update) and has no
-- record of when that status changed or which calendar day it applied to. A
-- parent asking "what happened on this route for this child on this specific
-- day" cannot be answered from route_students alone.
--
-- This migration adds two immutable-history tables:
--
--   trips            - one row per route run on a specific date, per leg
--                      (direction). Snapshots the route, pilot and vehicle at
--                      the time the trip was created, so a later
--                      route/pilot/vehicle change cannot rewrite history.
--
--   trip_students    - one row per (trip, student) participation. Records the
--                      boarding outcome, drop outcome and the actual times, so
--                      multiple days and multiple status events are preserved
--                      instead of being overwritten.
--
-- Design notes (decisions from the trip-history discovery phase):
--   * direction is 'pickup' | 'drop' - the transport domain's own vocabulary
--     (RouteStop.stop_type pickup/drop, pickup_time/drop_time). There is no
--     morning/evening concept anywhere in the application, so that draft value
--     was replaced rather than assumed.
--   * vehicle snapshots Route.vehicle, the string the parent pick/drop payloads
--     display; the separate `vehicles` catalog references no route and is not
--     part of the commute flow.
--   * pilot_id references pilots.pilot_id for "who drove" filtering, and
--     driver_name snapshots the driver's Staff.name so history survives staff
--     renames/deactivations (deleting a staff row cascades its pilots row and
--     would NULL pilot_id; the displayed name must remain).
--   * One trip per (route, trip_date, direction): a day has at most one
--     scheduled boarding run and one scheduled drop run per route. A cancelled
--     run is reopened on the same row rather than creating a replacement trip,
--     so this uniqueness holds even across cancellations.
--   * boarding_status uses 'picked' (the live RouteStudent.status word) plus
--     'did_not_board'; drop_status uses 'dropped' plus 'drop_not_recorded'.
--
-- Both tables are scoped to a school (school_id) and carry the audit columns
-- every domain table has. Nothing here touches routes, route_stops,
-- route_students or pilots: those keep working exactly as before.
-- ============================================================================

-- Older backups may already contain trips with the previous trip_type,
-- vehicle_number and cancelled_reason names. Upgrade those rows in place
-- before the current table definition below is applied.
DO $$
BEGIN
    IF to_regclass('schoolers.trips') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'schoolers' AND table_name = 'trips'
              AND column_name = 'trip_type'
        ) AND NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'schoolers' AND table_name = 'trips'
              AND column_name = 'direction'
        ) THEN
            ALTER TABLE schoolers.trips RENAME COLUMN trip_type TO direction;
        END IF;
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'schoolers' AND table_name = 'trips'
              AND column_name = 'vehicle_number'
        ) AND NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'schoolers' AND table_name = 'trips'
              AND column_name = 'vehicle'
        ) THEN
            ALTER TABLE schoolers.trips RENAME COLUMN vehicle_number TO vehicle;
        END IF;
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'schoolers' AND table_name = 'trips'
              AND column_name = 'cancelled_reason'
        ) AND NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'schoolers' AND table_name = 'trips'
              AND column_name = 'cancellation_reason'
        ) THEN
            ALTER TABLE schoolers.trips RENAME COLUMN cancelled_reason TO cancellation_reason;
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'schoolers.trips'::regclass
              AND conname = 'trips_type_check'
        ) AND NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'schoolers.trips'::regclass
              AND conname = 'trips_direction_check'
        ) THEN
            ALTER TABLE schoolers.trips
                RENAME CONSTRAINT trips_type_check TO trips_direction_check;
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'schoolers.trips'::regclass
              AND conname = 'trips_route_type_date_key'
        ) AND NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'schoolers.trips'::regclass
              AND conname = 'uq_trips_route_date_direction'
        ) THEN
            ALTER TABLE schoolers.trips
                RENAME CONSTRAINT trips_route_type_date_key
                TO uq_trips_route_date_direction;
        END IF;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS schoolers.trips (
    trip_id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    route_id INTEGER NOT NULL REFERENCES schoolers.routes(route_id) ON DELETE CASCADE,
    trip_date DATE NOT NULL,
    direction VARCHAR(10) NOT NULL DEFAULT 'pickup',
    pilot_id INTEGER REFERENCES schoolers.pilots(pilot_id) ON DELETE SET NULL,
    driver_name VARCHAR(100),
    vehicle VARCHAR(60) NOT NULL,
    scheduled_start VARCHAR(15),
    scheduled_end VARCHAR(15),
    status VARCHAR(15) NOT NULL DEFAULT 'scheduled',
    started_at TIMESTAMP,
    ended_at TIMESTAMP,
    cancelled_at TIMESTAMP,
    cancelled_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    cancellation_reason VARCHAR(255),
    reopened_at TIMESTAMP,
    reopened_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    reopen_reason VARCHAR(255),
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT trips_direction_check
        CHECK (direction IN ('pickup','drop')),
    CONSTRAINT trips_status_check
        CHECK (status IN ('scheduled','in_progress','completed','cancelled'))
);

ALTER TABLE schoolers.trips
    ADD COLUMN IF NOT EXISTS driver_name VARCHAR(100),
    ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS cancelled_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS reopened_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS reopened_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS reopen_reason VARCHAR(255),
    ADD COLUMN IF NOT EXISTS scheduled_start VARCHAR(15),
    ADD COLUMN IF NOT EXISTS scheduled_end VARCHAR(15);

ALTER TABLE schoolers.trips
    ALTER COLUMN cancellation_reason TYPE VARCHAR(255);

UPDATE schoolers.trips t
SET vehicle = r.vehicle
FROM schoolers.routes r
WHERE t.route_id = r.route_id AND t.vehicle IS NULL;

UPDATE schoolers.trips t
SET driver_name = s.name
FROM schoolers.pilots p
JOIN schoolers.staff s ON s.staff_id = p.staff_id
WHERE t.pilot_id = p.pilot_id AND t.driver_name IS NULL;

-- Legacy trip snapshots are seeded once and then pinned behind a marker. A
-- null time is a legitimate snapshot value, so it must never be used as the
-- "not migrated yet" signal on later reruns.
CREATE TABLE IF NOT EXISTS schoolers.trip_history_backfill_markers (
    marker TEXT PRIMARY KEY,
    applied_at TIMESTAMP NOT NULL DEFAULT now()
);

ALTER TABLE schoolers.trips
    ALTER COLUMN vehicle SET NOT NULL;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'schoolers.trips'::regclass
          AND conname = 'trips_route_id_fkey'
          AND pg_get_constraintdef(oid) NOT LIKE '%ON DELETE CASCADE%'
    ) THEN
        ALTER TABLE schoolers.trips DROP CONSTRAINT trips_route_id_fkey;
        ALTER TABLE schoolers.trips
            ADD CONSTRAINT trips_route_id_fkey
            FOREIGN KEY (route_id) REFERENCES schoolers.routes(route_id) ON DELETE CASCADE;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS schoolers.trip_students (
    trip_student_id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    trip_id INTEGER NOT NULL REFERENCES schoolers.trips(trip_id) ON DELETE CASCADE,
    student_id INTEGER NOT NULL REFERENCES schoolers.students(student_id) ON DELETE CASCADE,
    boarding_status VARCHAR(10) NOT NULL DEFAULT 'pending',
    boarding_at TIMESTAMP,
    boarding_stop_id INTEGER REFERENCES schoolers.route_stops(stop_id) ON DELETE SET NULL,
    drop_status VARCHAR(10) NOT NULL DEFAULT 'pending',
    drop_at TIMESTAMP,
    drop_stop_id INTEGER REFERENCES schoolers.route_stops(stop_id) ON DELETE SET NULL,
    is_rider BOOLEAN NOT NULL DEFAULT true,
    scheduled_stop_id INTEGER REFERENCES schoolers.route_stops(stop_id) ON DELETE SET NULL,
    scheduled_time VARCHAR(15),
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT trip_students_boarding_status_check
        CHECK (boarding_status IN ('pending','picked','did_not_board')),
    CONSTRAINT trip_students_drop_status_check
        CHECK (drop_status IN ('pending','dropped','drop_not_recorded'))
);

ALTER TABLE schoolers.trip_students
    ALTER COLUMN boarding_status TYPE VARCHAR(20),
    ALTER COLUMN drop_status TYPE VARCHAR(20);

ALTER TABLE schoolers.trip_students
    ADD COLUMN IF NOT EXISTS is_rider BOOLEAN NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS scheduled_stop_id INTEGER
        REFERENCES schoolers.route_stops(stop_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS scheduled_time VARCHAR(15);

-- Best-effort, one-time backfill for legacy trip schedule and participation
-- snapshots. The trip's own route is part of every join: a later assignment
-- on another route must never rewrite an older trip's snapshot. A null time
-- stays null when no matching assignment exists.
--
-- PostgreSQL does not allow the UPDATE target (`ts`) to be referenced from a
-- JOIN ... ON inside the FROM clause, so each column is filled with its own
-- correlated subquery instead of a joined FROM row.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM schoolers.trip_history_backfill_markers
         WHERE marker = 'trip_history_snapshot_v1'
    ) THEN
        -- Snapshot the trip schedule in the same guarded block as
        -- participation, so the marker cannot commit without either backfill.
        UPDATE schoolers.trips t
        SET scheduled_start = (
                SELECT rs.stop_time
                FROM schoolers.route_stops rs
                WHERE rs.route_id = t.route_id AND rs.stop_type = t.direction
                  AND rs.stop_time IS NOT NULL
                ORDER BY rs.stop_order, rs.stop_id
                LIMIT 1
            ),
            scheduled_end = (
                SELECT rs.stop_time
                FROM schoolers.route_stops rs
                WHERE rs.route_id = t.route_id AND rs.stop_type = t.direction
                  AND rs.stop_time IS NOT NULL
                ORDER BY rs.stop_order DESC, rs.stop_id DESC
                LIMIT 1
            )
        WHERE t.scheduled_start IS NULL AND t.scheduled_end IS NULL;

        UPDATE schoolers.trip_students ts
        SET is_rider = COALESCE((
                SELECT CASE
                    WHEN rs.student_id IS NULL THEN false
                    WHEN t.direction = 'pickup' AND rs.pickup_stop_id IS NOT NULL THEN true
                    WHEN t.direction = 'drop' AND rs.drop_stop_id IS NOT NULL THEN true
                    ELSE false
                END
                FROM schoolers.trips t
                LEFT JOIN schoolers.route_students rs
                    ON rs.student_id = ts.student_id AND rs.route_id = t.route_id
                WHERE t.trip_id = ts.trip_id
            ), false),
            scheduled_stop_id = (
                SELECT CASE
                    WHEN t.direction = 'pickup' THEN rs.pickup_stop_id
                    ELSE rs.drop_stop_id
                END
                FROM schoolers.trips t
                LEFT JOIN schoolers.route_students rs
                    ON rs.student_id = ts.student_id AND rs.route_id = t.route_id
                WHERE t.trip_id = ts.trip_id
            ),
            scheduled_time = (
                SELECT stop_row.stop_time
                FROM schoolers.trips t
                LEFT JOIN schoolers.route_students rs
                    ON rs.student_id = ts.student_id AND rs.route_id = t.route_id
                LEFT JOIN schoolers.route_stops stop_row
                    ON stop_row.stop_id = CASE
                        WHEN t.direction = 'pickup' THEN rs.pickup_stop_id
                        ELSE rs.drop_stop_id
                    END
                   AND stop_row.route_id = t.route_id
                WHERE t.trip_id = ts.trip_id
            )
        WHERE ts.scheduled_time IS NULL;

        INSERT INTO schoolers.trip_history_backfill_markers (marker)
        VALUES ('trip_history_snapshot_v1')
        ON CONFLICT DO NOTHING;
    END IF;
END $$;

-- One scheduled run per (route, date, leg). Prevents a pilot accidentally
-- starting two pickup trips for the same route on the same day; a cancelled
-- run is reopened in place, so this does not block recovery.
CREATE UNIQUE INDEX IF NOT EXISTS uq_trips_route_date_direction
    ON schoolers.trips (route_id, trip_date, direction);

-- A student participates at most once per trip; upserts update the same row.
CREATE UNIQUE INDEX IF NOT EXISTS uq_trip_students_trip_student
    ON schoolers.trip_students (trip_id, student_id);

-- ----------------------------------------------------------------------------
-- Trip-scoped stop progress. The live route_stop_progress table is keyed by
-- (route_id, stop_id) and is reset on every route restart; it cannot retain
-- one run's arrival timestamps after the next run starts. Parent/admin trip
-- history therefore reads these per-trip rows, written by the same pilot
-- actions that update the live view. The timetable is snapshotted here too so
-- a later stop-time edit cannot rewrite a completed run.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schoolers.trip_stop_progress (
    progress_id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    trip_id INTEGER NOT NULL REFERENCES schoolers.trips(trip_id) ON DELETE CASCADE,
    stop_id INTEGER NOT NULL REFERENCES schoolers.route_stops(stop_id) ON DELETE CASCADE,
    stop_name VARCHAR(120),
    stop_order INTEGER,
    scheduled_time VARCHAR(15),
    arrived_at TIMESTAMP,
    pickup_completed_at TIMESTAMP,
    drop_completed_at TIMESTAMP,
    is_completed BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT trip_stop_progress_trip_stop_unique UNIQUE (trip_id, stop_id)
);

CREATE INDEX IF NOT EXISTS trip_stop_progress_trip_idx
    ON schoolers.trip_stop_progress (trip_id);

-- Existing deployments gain the immutable stop identity columns without
-- losing rows written before name/order were snapshotted at write time.
ALTER TABLE schoolers.trip_stop_progress
    ADD COLUMN IF NOT EXISTS stop_name VARCHAR(120),
    ADD COLUMN IF NOT EXISTS stop_order INTEGER;

-- The live progress table is normally created by the route-journey migration.
-- Define it here too so a fresh install that runs only this consolidated file
-- can execute the copy below; IF NOT EXISTS preserves an existing table and
-- its live rows.
CREATE TABLE IF NOT EXISTS schoolers.route_stop_progress (
    progress_id        SERIAL PRIMARY KEY,
    route_id           INTEGER NOT NULL REFERENCES schoolers.routes(route_id) ON DELETE CASCADE,
    stop_id            INTEGER NOT NULL REFERENCES schoolers.route_stops(stop_id) ON DELETE CASCADE,
    trip_id            INTEGER REFERENCES schoolers.trips(trip_id) ON DELETE SET NULL,
    arrived_at         TIMESTAMP,
    pickup_completed_at TIMESTAMP,
    drop_completed_at   TIMESTAMP,
    is_completed       BOOLEAN NOT NULL DEFAULT false,
    modified_by        INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at        TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT route_stop_progress_route_stop_unique
        UNIQUE (route_id, stop_id)
);

CREATE INDEX IF NOT EXISTS route_stop_progress_route_idx
    ON schoolers.route_stop_progress (route_id);

-- Completed trips recorded before this table existed still have their live
-- progress rows. Copy them once, keyed by (trip_id, stop_id), without touching
-- rows already written by the trip-scoped pilot actions.
INSERT INTO schoolers.trip_stop_progress (
    trip_id, stop_id, stop_name, stop_order, scheduled_time,
    arrived_at, pickup_completed_at, drop_completed_at,
    is_completed, created_at, modified_by, modified_at
)
SELECT
    rsp.trip_id,
    rsp.stop_id,
    rs.name,
    rs.stop_order,
    rs.stop_time,
    rsp.arrived_at,
    rsp.pickup_completed_at,
    rsp.drop_completed_at,
    rsp.is_completed,
    COALESCE(rsp.modified_at, now()),
    rsp.modified_by,
    COALESCE(rsp.modified_at, now())
FROM schoolers.route_stop_progress rsp
JOIN schoolers.trips t
    ON t.trip_id = rsp.trip_id AND t.route_id = rsp.route_id
JOIN schoolers.route_stops rs
    ON rs.stop_id = rsp.stop_id
WHERE rsp.trip_id IS NOT NULL
ON CONFLICT (trip_id, stop_id) DO NOTHING;

-- Rows written before the snapshot columns existed (including conflicts the
-- INSERT above deliberately skipped) keep their history by taking the values
-- from the still-referenced RouteStop row. Later renames/reordering do not run
-- this again: new writes populate the snapshots directly.
UPDATE schoolers.trip_stop_progress tsp
   SET stop_name = COALESCE(tsp.stop_name, rs.name),
       stop_order = COALESCE(tsp.stop_order, rs.stop_order)
  FROM schoolers.route_stops rs
 WHERE tsp.stop_id = rs.stop_id
   AND (tsp.stop_name IS NULL OR tsp.stop_order IS NULL);

-- Removed stops are retired, not deleted: RouteStop stays the live
-- timetable/route view while completed trips carry their own stop snapshots.
ALTER TABLE schoolers.route_stops
    ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT true;

-- ============================================================================
-- STUDENT ROLL NUMBERS: auto-generated, school-scoped, unique
-- ============================================================================
-- roll_number is generated server-side on student creation (never manual,
-- never regenerated on edit). Format: SCH{school_id:03d}-{sequence:04d},
-- unique per school. Concurrency is handled by locking the school row and
-- counting existing students inside the same transaction, plus a unique
-- index as the final backstop.
-- ============================================================================
ALTER TABLE IF EXISTS schoolers.students
    ADD COLUMN IF NOT EXISTS roll_number VARCHAR(20);

CREATE UNIQUE INDEX IF NOT EXISTS students_school_roll_unique
    ON schoolers.students (school_id, roll_number)
    WHERE roll_number IS NOT NULL;

-- Backfill any existing students that lack a roll number, in name order so
-- the sequence is stable and deterministic.
DO $$
DECLARE
    rec RECORD;
    seq INTEGER := 0;
BEGIN
    FOR rec IN
        SELECT student_id, school_id
        FROM schoolers.students
        WHERE roll_number IS NULL
        ORDER BY school_id, name
    LOOP
        SELECT COALESCE(MAX(CAST(split_part(roll_number, '-', 2) AS INTEGER)), 0) + 1
        INTO seq
        FROM schoolers.students
        WHERE school_id = rec.school_id AND roll_number IS NOT NULL
          AND roll_number ~ '^SCH[0-9]{3}-[0-9]{4}$';

        UPDATE schoolers.students
        SET roll_number = format('SCH%s-%s', lpad(rec.school_id::text, 3, '0'), lpad(seq::text, 4, '0'))
        WHERE student_id = rec.student_id;
    END LOOP;
END $$;

-- Read paths: trip by school+date, trip by route+date, trip by pilot+date,
-- trip by status+date, trip student by trip+student, parent -> child -> trip.
CREATE INDEX IF NOT EXISTS idx_trips_school_date
    ON schoolers.trips (school_id, trip_date);
CREATE INDEX IF NOT EXISTS idx_trips_route_date
    ON schoolers.trips (route_id, trip_date);
CREATE INDEX IF NOT EXISTS idx_trips_pilot_date
    ON schoolers.trips (pilot_id, trip_date);
CREATE INDEX IF NOT EXISTS idx_trips_status_date
    ON schoolers.trips (status, trip_date);
CREATE INDEX IF NOT EXISTS idx_trip_students_trip_student
    ON schoolers.trip_students (trip_id, student_id);

-- ---------------------------------------------------------------------------
-- Parent Portal Communication module.
--
-- Extends the existing `broadcasts` feed with announcement metadata and adds
-- per-parent notification state. It deliberately reuses `parent_student` for
-- the parent/child relationship and `email_deliveries` for outbound email;
-- no duplicate broadcast, parent-child, or email log is introduced.
--
-- Mirrors db-migration-parent-communication.sql (used to repair databases that
-- were provisioned before this block existed). Every statement is idempotent.
-- ---------------------------------------------------------------------------

-- 0. Prerequisites for the announcement foreign keys. A fresh database restore
-- contains only the base schema; these idempotent definitions mirror the
-- academic-calendar and examination-setup migrations so this file is
-- self-sufficient and safe to re-run.
CREATE TABLE IF NOT EXISTS schoolers.academic_years (
    year_id SERIAL PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    name VARCHAR(20) NOT NULL,
    start_date DATE NOT NULL,
    end_date DATE NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    is_founding BOOLEAN NOT NULL DEFAULT FALSE,
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now(),
    CONSTRAINT academic_years_school_id_name_key UNIQUE (school_id, name),
    CONSTRAINT academic_years_date_check CHECK (end_date > start_date)
);
CREATE INDEX IF NOT EXISTS idx_academic_years_school
    ON schoolers.academic_years (school_id);

CREATE TABLE IF NOT EXISTS schoolers.grade_scales (
    scale_id SERIAL PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    name VARCHAR(60) NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    supersedes_id INTEGER REFERENCES schoolers.grade_scales(scale_id) ON DELETE SET NULL,
    effective_from DATE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now(),
    CONSTRAINT grade_scales_school_id_name_version_key UNIQUE (school_id, name, version)
);
CREATE INDEX IF NOT EXISTS idx_grade_scales_school
    ON schoolers.grade_scales (school_id);

CREATE TABLE IF NOT EXISTS schoolers.grade_levels (
    level_id SERIAL PRIMARY KEY,
    scale_id INTEGER NOT NULL REFERENCES schoolers.grade_scales(scale_id) ON DELETE CASCADE,
    label VARCHAR(10) NOT NULL,
    rank INTEGER NOT NULL DEFAULT 0,
    min_score INTEGER,
    max_score INTEGER,
    description VARCHAR(255),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now(),
    CONSTRAINT grade_levels_scale_id_label_key UNIQUE (scale_id, label)
);
CREATE INDEX IF NOT EXISTS idx_grade_levels_scale
    ON schoolers.grade_levels (scale_id);

-- Verified child identity for student leave requests. Notifications must
-- resolve from this id, never from a non-unique display name.
ALTER TABLE schoolers.leave_requests
    ADD COLUMN IF NOT EXISTS student_id INTEGER
        REFERENCES schoolers.students(student_id) ON DELETE SET NULL;

-- ---------------------------------------------------------------------------

-- 1. Announcement metadata on the existing Broadcast table
ALTER TABLE schoolers.broadcasts
    ADD COLUMN IF NOT EXISTS title VARCHAR(200),
    ADD COLUMN IF NOT EXISTS description TEXT,
    ADD COLUMN IF NOT EXISTS category VARCHAR(30) NOT NULL DEFAULT 'general',
    ADD COLUMN IF NOT EXISTS priority VARCHAR(20) NOT NULL DEFAULT 'normal',
    ADD COLUMN IF NOT EXISTS publication_status VARCHAR(20) NOT NULL DEFAULT 'published',
    ADD COLUMN IF NOT EXISTS published_at TIMESTAMP DEFAULT timezone('Asia/Kolkata', now()),
    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS academic_year_id INTEGER
        REFERENCES schoolers.academic_years(year_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS grade_level_id INTEGER
        REFERENCES schoolers.grade_levels(level_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS acknowledgement_required BOOLEAN NOT NULL DEFAULT FALSE;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'broadcasts_category_check') THEN
        ALTER TABLE schoolers.broadcasts ADD CONSTRAINT broadcasts_category_check
            CHECK (category IN ('general', 'academic', 'events', 'holidays', 'transport', 'administration'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'broadcasts_priority_check') THEN
        ALTER TABLE schoolers.broadcasts ADD CONSTRAINT broadcasts_priority_check
            CHECK (priority IN ('normal', 'important', 'urgent'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'broadcasts_publication_status_check') THEN
        ALTER TABLE schoolers.broadcasts ADD CONSTRAINT broadcasts_publication_status_check
            CHECK (publication_status IN ('draft', 'published', 'expired', 'archived'));
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_broadcasts_publication
    ON schoolers.broadcasts (school_id, publication_status, published_at);

-- 2. Parent notification inbox
CREATE TABLE IF NOT EXISTS schoolers.parent_notifications (
    notification_id    SERIAL PRIMARY KEY,
    school_id          INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    recipient_user_id  INTEGER NOT NULL REFERENCES schoolers.users(user_id) ON DELETE CASCADE,
    parent_id          INTEGER NOT NULL REFERENCES schoolers.parents(parent_id) ON DELETE CASCADE,
    student_id         INTEGER REFERENCES schoolers.students(student_id) ON DELETE SET NULL,
    category           VARCHAR(30) NOT NULL DEFAULT 'general',
    title              VARCHAR(200) NOT NULL,
    message            TEXT NOT NULL,
    priority           VARCHAR(20) NOT NULL DEFAULT 'normal',
    source_module      VARCHAR(40) NOT NULL,
    source_type        VARCHAR(60) NOT NULL,
    source_event_key   VARCHAR(255) NOT NULL,
    deep_link          VARCHAR(500),
    created_at         TIMESTAMP NOT NULL DEFAULT now(),
    read_at            TIMESTAMP,
    expires_at         TIMESTAMP,
    is_active          BOOLEAN NOT NULL DEFAULT TRUE,
    modified_by        INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at        TIMESTAMP DEFAULT now(),
    CONSTRAINT uq_parent_notification_event
        UNIQUE (school_id, recipient_user_id, source_type, source_event_key),
    CONSTRAINT parent_notifications_category_check
        CHECK (category IN ('attendance', 'transport', 'academics', 'leave',
                            'gallery', 'fees', 'general', 'announcement', 'events')),
    CONSTRAINT parent_notifications_priority_check
        CHECK (priority IN ('normal', 'important', 'urgent'))
);

CREATE INDEX IF NOT EXISTS idx_parent_notifications_inbox
    ON schoolers.parent_notifications (school_id, recipient_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_parent_notifications_unread
    ON schoolers.parent_notifications (recipient_user_id, read_at);
CREATE INDEX IF NOT EXISTS idx_parent_notifications_source
    ON schoolers.parent_notifications (school_id, source_type, source_event_key);

-- Editing CREATE TABLE does not change databases that already have the old
-- check constraint. Rebuild it idempotently so "events" notifications can be
-- stored after this migration on both fresh and existing databases.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'schoolers.parent_notifications'::regclass
          AND conname = 'parent_notifications_category_check'
    ) THEN
        ALTER TABLE schoolers.parent_notifications
            DROP CONSTRAINT parent_notifications_category_check;
    END IF;
    ALTER TABLE schoolers.parent_notifications
        ADD CONSTRAINT parent_notifications_category_check
        CHECK (category IN ('attendance', 'transport', 'academics', 'leave',
                            'gallery', 'fees', 'general', 'announcement', 'events'));
END $$;

-- 3. Delivery tracking (independent of read/unread)
CREATE TABLE IF NOT EXISTS schoolers.parent_notification_deliveries (
    delivery_id        SERIAL PRIMARY KEY,
    notification_id    INTEGER NOT NULL
        REFERENCES schoolers.parent_notifications(notification_id) ON DELETE CASCADE,
    school_id          INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    channel            VARCHAR(20) NOT NULL,
    status             VARCHAR(20) NOT NULL DEFAULT 'queued',
    attempts           INTEGER NOT NULL DEFAULT 0,
    provider_reference VARCHAR(255),
    last_attempt_at    TIMESTAMP,
    delivered_at       TIMESTAMP,
    failure_reason     TEXT,
    modified_by        INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at        TIMESTAMP DEFAULT now(),
    CONSTRAINT uq_parent_notification_delivery UNIQUE (notification_id, channel),
    CONSTRAINT parent_notification_delivery_channel_check
        CHECK (channel IN ('in_app', 'email', 'sms', 'push')),
    CONSTRAINT parent_notification_delivery_status_check
        CHECK (status IN ('queued', 'sent', 'delivered', 'failed'))
);

CREATE INDEX IF NOT EXISTS idx_parent_notification_delivery_queue
    ON schoolers.parent_notification_deliveries (status, last_attempt_at);

-- 4. Persistent parent preferences
CREATE TABLE IF NOT EXISTS schoolers.parent_notification_preferences (
    preference_id  SERIAL PRIMARY KEY,
    school_id      INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    parent_id      INTEGER NOT NULL REFERENCES schoolers.parents(parent_id) ON DELETE CASCADE,
    user_id        INTEGER NOT NULL REFERENCES schoolers.users(user_id) ON DELETE CASCADE,
    category       VARCHAR(30) NOT NULL,
    channel        VARCHAR(20) NOT NULL,
    enabled        BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at     TIMESTAMP NOT NULL DEFAULT now(),
    modified_by    INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at    TIMESTAMP DEFAULT now(),
    CONSTRAINT uq_parent_notification_pref UNIQUE (parent_id, category, channel),
    CONSTRAINT parent_notification_pref_channel_check
        CHECK (channel IN ('in_app', 'email', 'sms', 'push'))
);

CREATE INDEX IF NOT EXISTS idx_parent_notification_prefs
    ON schoolers.parent_notification_preferences (school_id, parent_id);

-- 5. Announcement acknowledgements
CREATE TABLE IF NOT EXISTS schoolers.announcement_acknowledgements (
    acknowledgement_id SERIAL PRIMARY KEY,
    broadcast_id       INTEGER NOT NULL
        REFERENCES schoolers.broadcasts(broadcast_id) ON DELETE CASCADE,
    parent_id          INTEGER NOT NULL REFERENCES schoolers.parents(parent_id) ON DELETE CASCADE,
    school_id          INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    user_id            INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    acknowledged_at    TIMESTAMP NOT NULL DEFAULT now(),
    modified_by        INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at        TIMESTAMP DEFAULT now(),
    CONSTRAINT uq_announcement_ack UNIQUE (broadcast_id, parent_id)
);

CREATE INDEX IF NOT EXISTS idx_announcement_ack_school_parent
    ON schoolers.announcement_acknowledgements (school_id, parent_id);

-- 6. Secure announcement attachment metadata
CREATE TABLE IF NOT EXISTS schoolers.broadcast_attachments (
    attachment_id  SERIAL PRIMARY KEY,
    broadcast_id   INTEGER NOT NULL
        REFERENCES schoolers.broadcasts(broadcast_id) ON DELETE CASCADE,
    school_id      INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    original_name  VARCHAR(255) NOT NULL,
    storage_key    VARCHAR(255) NOT NULL,
    content_type   VARCHAR(100) NOT NULL,
    size_bytes     INTEGER NOT NULL DEFAULT 0,
    uploaded_by    INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    is_active      BOOLEAN NOT NULL DEFAULT TRUE,
    modified_by    INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at    TIMESTAMP DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_broadcast_attachments_broadcast
    ON schoolers.broadcast_attachments (broadcast_id, is_active);

-- ---------------------------------------------------------------------------
-- Parent Portal Barter marketplace (mirrors db-migration-parent-barter.sql).
-- ---------------------------------------------------------------------------

-- Parent Portal Barter marketplace.
--
-- Extends the original single-table barter feature with listing metadata,
-- requests/offers, transaction history, favourites, images, inquiries and
-- reports. Every marketplace row carries school_id; the API derives that id
-- from the authenticated parent and never accepts it from a client.
--
-- Every statement is idempotent, so this file is safe to run more than once.
-- Mirrors the matching block at the end of db-migrations.sql.

-- ---------------------------------------------------------------------------
-- 1. Extend the existing listing table
-- ---------------------------------------------------------------------------
ALTER TABLE IF EXISTS schoolers.barter_listings
    ADD COLUMN IF NOT EXISTS seller_user_id INTEGER
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS description TEXT,
    ADD COLUMN IF NOT EXISTS category VARCHAR(40),
    ADD COLUMN IF NOT EXISTS listing_type VARCHAR(10) NOT NULL DEFAULT 'sale',
    ADD COLUMN IF NOT EXISTS condition VARCHAR(20),
    ADD COLUMN IF NOT EXISTS price_amount NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS negotiable BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS exchange_item VARCHAR(150),
    ADD COLUMN IF NOT EXISTS exchange_preferences TEXT,
    ADD COLUMN IF NOT EXISTS pickup_location VARCHAR(120),
    ADD COLUMN IF NOT EXISTS availability_notes TEXT,
    ADD COLUMN IF NOT EXISTS status VARCHAR(12) NOT NULL DEFAULT 'active',
    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS views INTEGER NOT NULL DEFAULT 0;

-- Listings created before status existed were all active.
UPDATE schoolers.barter_listings
   SET status = 'active'
 WHERE status IS NULL;

-- Derive a sortable price from the legacy display string. Currency prefixes
-- are removed separately so "Rs. 1,200.00" becomes 1200.00 (not .1200.00),
-- and only validated numeric amounts are cast.
WITH cleaned_prices AS (
    SELECT listing_id,
           regexp_replace(
               regexp_replace(
                   regexp_replace(btrim(price), '^(₹|Rs\.?|INR|\$)[[:space:]]*', '', 'i'),
                   ',', '', 'g'
               ),
               '[[:space:]]', '', 'g'
           ) AS amount_text
      FROM schoolers.barter_listings
     WHERE price_amount IS NULL
       AND price IS NOT NULL
), valid_prices AS (
    SELECT listing_id,
           -- Guard the cast inside CASE. PostgreSQL may fold this CTE into the
           -- outer query and move the cast before the regex filter, so without
           -- the CASE a legacy value such as 'Free' could abort the backfill.
           CASE
               WHEN amount_text ~ '^[0-9]+(\.[0-9]{1,2})?$'
               THEN amount_text::numeric
           END AS amount
      FROM cleaned_prices
)
UPDATE schoolers.barter_listings AS listing
   SET price_amount = valid_prices.amount
  FROM valid_prices
 WHERE listing.listing_id = valid_prices.listing_id
   -- NUMERIC(12, 2) holds at most ten integer digits. Larger legacy values
   -- stay unset instead of aborting the whole backfill with an overflow.
   AND valid_prices.amount <= 9999999999.99;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'barter_listings_type_check') THEN
        ALTER TABLE schoolers.barter_listings
            ADD CONSTRAINT barter_listings_type_check
            CHECK (listing_type IN ('sale', 'exchange', 'free'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'barter_listings_status_check') THEN
        ALTER TABLE schoolers.barter_listings
            ADD CONSTRAINT barter_listings_status_check
            CHECK (status IN ('draft', 'active', 'reserved', 'completed', 'withdrawn', 'expired'));
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_barter_listings_school_status
    ON schoolers.barter_listings (school_id, status);

-- The legacy dump did not always declare listing_id as a primary key; child
-- tables cannot reference it until a unique key exists.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'schoolers.barter_listings'::regclass AND contype = 'p'
    ) THEN
        ALTER TABLE schoolers.barter_listings ADD PRIMARY KEY (listing_id);
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 2. Requests / offers / exchange proposals
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schoolers.barter_requests (
    request_id          SERIAL PRIMARY KEY,
    school_id           INTEGER NOT NULL
        REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    listing_id          INTEGER NOT NULL
        REFERENCES schoolers.barter_listings(listing_id) ON DELETE CASCADE,
    requester_user_id   INTEGER
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    owner_user_id       INTEGER
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    request_type        VARCHAR(12) NOT NULL DEFAULT 'purchase',
    offered_price       NUMERIC(12, 2),
    exchange_listing_id INTEGER
        REFERENCES schoolers.barter_listings(listing_id) ON DELETE SET NULL,
    message             TEXT,
    counter_price       NUMERIC(12, 2),
    revision            INTEGER NOT NULL DEFAULT 0,
    status              VARCHAR(12) NOT NULL DEFAULT 'pending',
    created_at          TIMESTAMP NOT NULL DEFAULT now(),
    updated_at          TIMESTAMP NOT NULL DEFAULT now(),
    modified_by         INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at         TIMESTAMP DEFAULT now(),
    CONSTRAINT barter_requests_type_check
        CHECK (request_type IN ('purchase', 'offer', 'exchange', 'request')),
    CONSTRAINT barter_requests_status_check
        CHECK (status IN ('pending', 'accepted', 'rejected', 'countered', 'withdrawn', 'completed'))
);

CREATE INDEX IF NOT EXISTS idx_barter_requests_school_listing
    ON schoolers.barter_requests (school_id, listing_id);
CREATE INDEX IF NOT EXISTS idx_barter_requests_school_requester
    ON schoolers.barter_requests (school_id, requester_user_id);

-- ---------------------------------------------------------------------------
-- 3. Transaction history (retained after listings become unavailable)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schoolers.barter_transactions (
    transaction_id       SERIAL PRIMARY KEY,
    school_id            INTEGER NOT NULL
        REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    listing_id           INTEGER
        REFERENCES schoolers.barter_listings(listing_id) ON DELETE SET NULL,
    request_id           INTEGER
        REFERENCES schoolers.barter_requests(request_id) ON DELETE SET NULL,
    seller_id            INTEGER
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    buyer_id             INTEGER
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    transaction_type     VARCHAR(12) NOT NULL,
    final_price          NUMERIC(12, 2),
    status               VARCHAR(12) NOT NULL DEFAULT 'pending',
    seller_confirmed_at  TIMESTAMP,
    buyer_confirmed_at   TIMESTAMP,
    completed_at         TIMESTAMP,
    created_at           TIMESTAMP NOT NULL DEFAULT now(),
    modified_by          INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at          TIMESTAMP DEFAULT now(),
    CONSTRAINT barter_transactions_type_check
        CHECK (transaction_type IN ('sale', 'exchange', 'free')),
    CONSTRAINT barter_transactions_status_check
        CHECK (status IN ('pending', 'completed', 'cancelled'))
);

CREATE INDEX IF NOT EXISTS idx_barter_transactions_school
    ON schoolers.barter_transactions (school_id, created_at);

-- ---------------------------------------------------------------------------
-- 4. Favourites (one per parent and listing)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schoolers.barter_favourites (
    favourite_id SERIAL PRIMARY KEY,
    school_id    INTEGER NOT NULL
        REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    user_id      INTEGER NOT NULL
        REFERENCES schoolers.users(user_id) ON DELETE CASCADE,
    listing_id   INTEGER NOT NULL
        REFERENCES schoolers.barter_listings(listing_id) ON DELETE CASCADE,
    created_at   TIMESTAMP NOT NULL DEFAULT now(),
    modified_by  INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at  TIMESTAMP DEFAULT now(),
    CONSTRAINT barter_favourites_user_listing_unique UNIQUE (user_id, listing_id)
);

CREATE INDEX IF NOT EXISTS idx_barter_favourites_school_user
    ON schoolers.barter_favourites (school_id, user_id);

-- ---------------------------------------------------------------------------
-- 5. Listing image references (file bytes live in the shared upload storage)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schoolers.barter_images (
    image_id         SERIAL PRIMARY KEY,
    school_id        INTEGER NOT NULL
        REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    listing_id       INTEGER
        REFERENCES schoolers.barter_listings(listing_id) ON DELETE CASCADE,
    uploader_user_id INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    file_url         VARCHAR(255) NOT NULL,
    file_name        VARCHAR(255) NOT NULL,
    created_at       TIMESTAMP NOT NULL DEFAULT now(),
    is_active        BOOLEAN NOT NULL DEFAULT TRUE,
    modified_by      INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at      TIMESTAMP DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_barter_images_school_listing
    ON schoolers.barter_images (school_id, listing_id);

-- Earlier uploads stored a filename in file_url although serve_image accepts
-- only numeric image ids. Repair those rows in place; the condition is false
-- once every row already points at its own id.
UPDATE schoolers.barter_images
    SET file_url = '/api/v1/barter/images/' || image_id::text
    WHERE file_url IS DISTINCT FROM '/api/v1/barter/images/' || image_id::text;

-- ---------------------------------------------------------------------------
-- 6. Listing-specific parent inquiries and moderation reports
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schoolers.barter_inquiries (
    inquiry_id        SERIAL PRIMARY KEY,
    school_id         INTEGER NOT NULL
        REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    listing_id        INTEGER NOT NULL
        REFERENCES schoolers.barter_listings(listing_id) ON DELETE CASCADE,
    sender_user_id    INTEGER
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    recipient_user_id INTEGER
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    status            VARCHAR(10) NOT NULL DEFAULT 'open',
    messages          JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at        TIMESTAMP NOT NULL DEFAULT now(),
    updated_at        TIMESTAMP NOT NULL DEFAULT now(),
    modified_by       INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at       TIMESTAMP DEFAULT now(),
    CONSTRAINT barter_inquiries_status_check CHECK (status IN ('open', 'closed'))
);

CREATE INDEX IF NOT EXISTS idx_barter_inquiries_school
    ON schoolers.barter_inquiries (school_id, updated_at);

CREATE TABLE IF NOT EXISTS schoolers.barter_reports (
    report_id        SERIAL PRIMARY KEY,
    school_id        INTEGER NOT NULL
        REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    listing_id       INTEGER NOT NULL
        REFERENCES schoolers.barter_listings(listing_id) ON DELETE CASCADE,
    reporter_user_id INTEGER
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    reason           VARCHAR(40) NOT NULL,
    details          TEXT,
    status           VARCHAR(12) NOT NULL DEFAULT 'open',
    created_at       TIMESTAMP NOT NULL DEFAULT now(),
    modified_by      INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at      TIMESTAMP DEFAULT now()
);

-- Databases provisioned before these participant columns were made nullable
-- would reject ON DELETE SET NULL. Keep the history rows and let the
-- application, not NOT NULL, enforce live participant checks.
ALTER TABLE schoolers.barter_requests
    ALTER COLUMN requester_user_id DROP NOT NULL,
    ALTER COLUMN owner_user_id DROP NOT NULL;
ALTER TABLE schoolers.barter_transactions
    ALTER COLUMN seller_id DROP NOT NULL,
    ALTER COLUMN buyer_id DROP NOT NULL;
ALTER TABLE schoolers.barter_inquiries
    ALTER COLUMN sender_user_id DROP NOT NULL,
    ALTER COLUMN recipient_user_id DROP NOT NULL;
ALTER TABLE schoolers.barter_reports
    ALTER COLUMN reporter_user_id DROP NOT NULL;

-- A counteroffer revision token lets a buyer bind acceptance to the terms
-- they reviewed. Existing rows start at 0.
ALTER TABLE schoolers.barter_requests
    ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 0;

-- A listing can have at most one accepted request. Enforced by the database
-- so concurrent accepts cannot both win a race.
CREATE UNIQUE INDEX IF NOT EXISTS idx_barter_requests_one_accepted
    ON schoolers.barter_requests (listing_id) WHERE status = 'accepted';

-- The offered side of an exchange must not be promised in two deals either.
CREATE UNIQUE INDEX IF NOT EXISTS idx_barter_requests_one_accepted_offer
    ON schoolers.barter_requests (exchange_listing_id)
    WHERE status = 'accepted' AND exchange_listing_id IS NOT NULL;

-- One active request per buyer and listing, including pending and countered
-- rows. An accepted row always wins, even when a pending duplicate has a
-- higher id; otherwise keep the newest row and reject the rest so an existing
-- database can install the unique index without losing records.
UPDATE schoolers.barter_requests AS duplicate
   SET status = 'rejected', updated_at = now()
 WHERE duplicate.status IN ('pending', 'countered')
   AND duplicate.requester_user_id IS NOT NULL
   AND EXISTS (
       SELECT 1
         FROM schoolers.barter_requests AS keeper
        WHERE keeper.school_id = duplicate.school_id
          AND keeper.listing_id = duplicate.listing_id
          AND keeper.requester_user_id = duplicate.requester_user_id
          AND keeper.status IN ('pending', 'countered', 'accepted')
          AND (
              keeper.status = 'accepted'
              OR keeper.request_id > duplicate.request_id
          )
   );

CREATE UNIQUE INDEX IF NOT EXISTS idx_barter_requests_one_active
    ON schoolers.barter_requests (school_id, listing_id, requester_user_id)
    WHERE status IN ('pending', 'countered', 'accepted');

-- Parent Gallery redesign: real albums, school-managed categories, explicit
-- child associations and a parent report queue. Safe to re-run on both fresh
-- and already-provisioned schoolers databases.

CREATE TABLE IF NOT EXISTS schoolers.gallery_categories (
    category_id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    name VARCHAR(80) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT true,
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now(),
    CONSTRAINT uq_gallery_category_school_name UNIQUE (school_id, name)
);

CREATE TABLE IF NOT EXISTS schoolers.gallery_albums (
    album_id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    title VARCHAR(150) NOT NULL,
    description VARCHAR(500),
    cover_media_id INTEGER,
    category_id INTEGER REFERENCES schoolers.gallery_categories(category_id) ON DELETE SET NULL,
    event_date DATE,
    academic_year_id INTEGER REFERENCES schoolers.academic_years(year_id) ON DELETE SET NULL,
    visibility VARCHAR(20) NOT NULL DEFAULT 'parents',
    publication_status VARCHAR(20) NOT NULL DEFAULT 'published',
    created_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    published_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT now(),
    is_active BOOLEAN NOT NULL DEFAULT true,
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now(),
    CONSTRAINT ck_gallery_album_visibility CHECK (visibility IN ('parents', 'private', 'staff')),
    CONSTRAINT ck_gallery_album_publication CHECK (publication_status IN ('published', 'draft', 'archived'))
);

ALTER TABLE schoolers.gallery_albums ALTER COLUMN published_at DROP DEFAULT;
UPDATE schoolers.gallery_albums
   SET published_at = created_at
 WHERE published_at IS NULL AND publication_status = 'published';

ALTER TABLE schoolers.media ADD COLUMN IF NOT EXISTS description VARCHAR(500);
ALTER TABLE schoolers.media ADD COLUMN IF NOT EXISTS thumbnail_url VARCHAR(255);
ALTER TABLE schoolers.media ADD COLUMN IF NOT EXISTS duration_seconds INTEGER;
ALTER TABLE schoolers.media ADD COLUMN IF NOT EXISTS album_id INTEGER;
ALTER TABLE schoolers.media ADD COLUMN IF NOT EXISTS visibility VARCHAR(20) NOT NULL DEFAULT 'parents';
ALTER TABLE schoolers.media ADD COLUMN IF NOT EXISTS publication_status VARCHAR(20) NOT NULL DEFAULT 'published';
ALTER TABLE schoolers.media ADD COLUMN IF NOT EXISTS allow_download BOOLEAN NOT NULL DEFAULT true;
-- Existing rows must keep their real age; the repository falls back to
-- created_at and only stamps a publication date on an explicit publish.
ALTER TABLE schoolers.media ADD COLUMN IF NOT EXISTS published_at TIMESTAMP;
ALTER TABLE schoolers.media ALTER COLUMN published_at DROP DEFAULT;
UPDATE schoolers.media
   SET published_at = created_at
 WHERE published_at IS NULL AND publication_status = 'published';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'schoolers.media'::regclass AND conname = 'media_album_fk'
    ) THEN
        ALTER TABLE schoolers.media
            ADD CONSTRAINT media_album_fk FOREIGN KEY (album_id)
            REFERENCES schoolers.gallery_albums(album_id) ON DELETE SET NULL;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'schoolers.media'::regclass AND conname = 'ck_gallery_media_visibility'
    ) THEN
        ALTER TABLE schoolers.media
            ADD CONSTRAINT ck_gallery_media_visibility
            CHECK (visibility IN ('parents', 'private', 'staff'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'schoolers.media'::regclass AND conname = 'ck_gallery_media_publication'
    ) THEN
        ALTER TABLE schoolers.media
            ADD CONSTRAINT ck_gallery_media_publication
            CHECK (publication_status IN ('published', 'draft', 'archived'));
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS schoolers.gallery_media_students (
    id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    media_id INTEGER NOT NULL REFERENCES schoolers.media(media_id) ON DELETE CASCADE,
    student_id INTEGER NOT NULL REFERENCES schoolers.students(student_id) ON DELETE CASCADE,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    created_at TIMESTAMP DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now(),
    CONSTRAINT uq_gallery_media_student UNIQUE (media_id, student_id)
);

CREATE TABLE IF NOT EXISTS schoolers.gallery_media_reports (
    report_id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    media_id INTEGER NOT NULL REFERENCES schoolers.media(media_id) ON DELETE CASCADE,
    reported_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    reason VARCHAR(40) NOT NULL,
    description VARCHAR(1000),
    status VARCHAR(20) NOT NULL DEFAULT 'open',
    reviewed_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    reviewed_at TIMESTAMP,
    resolution VARCHAR(500),
    created_at TIMESTAMP DEFAULT now(),
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP DEFAULT now(),
    CONSTRAINT ck_gallery_report_status CHECK (status IN ('open', 'in_review', 'resolved', 'dismissed'))
);

-- Older versions stored audit user ids without the ORM's ON DELETE SET NULL
-- foreign key. Repair both the columns and any already-provisioned tables.
DO $$
DECLARE
    item RECORD;
BEGIN
    FOR item IN
        SELECT table_name, constraint_name FROM (VALUES
            ('gallery_categories', 'gallery_categories_modified_by_fkey'),
            ('gallery_albums', 'gallery_albums_modified_by_fkey'),
            ('gallery_media_students', 'gallery_media_students_modified_by_fkey'),
            ('gallery_media_reports', 'gallery_media_reports_modified_by_fkey')
        ) AS t(table_name, constraint_name)
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
             WHERE conrelid = ('schoolers.' || item.table_name)::regclass
               AND conname = item.constraint_name
        ) THEN
            EXECUTE format(
                'UPDATE schoolers.%I AS g SET modified_by = NULL '
                'WHERE g.modified_by IS NOT NULL AND NOT EXISTS '
                '(SELECT 1 FROM schoolers.users u WHERE u.user_id = g.modified_by)',
                item.table_name
            );
            EXECUTE format(
                'ALTER TABLE schoolers.%I ADD CONSTRAINT %I '
                'FOREIGN KEY (modified_by) REFERENCES schoolers.users(user_id) '
                'ON DELETE SET NULL',
                item.table_name, item.constraint_name
            );
        END IF;
    END LOOP;
END $$;

CREATE INDEX IF NOT EXISTS idx_gallery_category_school ON schoolers.gallery_categories (school_id, is_active);
CREATE INDEX IF NOT EXISTS idx_gallery_album_school_published ON schoolers.gallery_albums (school_id, is_active, event_date);
CREATE INDEX IF NOT EXISTS idx_gallery_media_school_published ON schoolers.media (school_id, is_active, created_at);
CREATE INDEX IF NOT EXISTS idx_gallery_media_album ON schoolers.media (album_id);
CREATE INDEX IF NOT EXISTS idx_gallery_media_student_school ON schoolers.gallery_media_students (school_id, student_id);
CREATE INDEX IF NOT EXISTS idx_gallery_report_school_status ON schoolers.gallery_media_reports (school_id, status, created_at);

-- One active report per parent and media item. Deleted users leave NULL
-- reporter ids, which the partial unique index intentionally permits.
-- Hold a table lock across cleanup and index creation so a report writer
-- cannot insert a duplicate in the gap between the UPDATE and the index.
BEGIN;
LOCK TABLE schoolers.gallery_media_reports IN SHARE ROW EXCLUSIVE MODE;

UPDATE schoolers.gallery_media_reports AS duplicate
   SET status = 'dismissed', reviewed_at = now()
 WHERE duplicate.status IN ('open', 'in_review')
   AND duplicate.reported_by IS NOT NULL
   AND EXISTS (
       SELECT 1
         FROM schoolers.gallery_media_reports AS keeper
        WHERE keeper.school_id = duplicate.school_id
          AND keeper.media_id = duplicate.media_id
          AND keeper.reported_by = duplicate.reported_by
          AND keeper.status IN ('open', 'in_review')
          AND keeper.report_id > duplicate.report_id
   );

CREATE UNIQUE INDEX IF NOT EXISTS idx_gallery_report_active
    ON schoolers.gallery_media_reports (school_id, media_id, reported_by)
    WHERE status IN ('open', 'in_review');

COMMIT;

-- Teacher learning resource library. File bytes live in the media service's
-- existing school-scoped documents storage; metadata stays school-owned.
CREATE TABLE IF NOT EXISTS schoolers.learning_resources (
    resource_id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schoolers.schools(school_id) ON DELETE CASCADE,
    uploader_user_id INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    title VARCHAR(150) NOT NULL,
    description VARCHAR(500),
    category VARCHAR(80) NOT NULL,
    subject_id INTEGER REFERENCES schoolers.subjects(subject_id) ON DELETE SET NULL,
    class_id INTEGER REFERENCES schoolers.classes(class_id) ON DELETE SET NULL,
    academic_year_id INTEGER REFERENCES schoolers.academic_years(year_id) ON DELETE SET NULL,
    visibility VARCHAR(20) NOT NULL DEFAULT 'class'
        CHECK (visibility IN ('class', 'private')),
    original_filename VARCHAR(255) NOT NULL,
    content_type VARCHAR(100) NOT NULL,
    file_size INTEGER NOT NULL CHECK (file_size > 0),
    file_url VARCHAR(255) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    modified_by INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_learning_resources_school_created
    ON schoolers.learning_resources (school_id, is_active, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_learning_resources_class
    ON schoolers.learning_resources (school_id, class_id, is_active);

-- Unified My Profile (wave 1): the account's own profile photo. Stored as the
-- public API URL (/api/v1/auth/avatars/<uuid>.<ext>), never a filesystem path.
-- Mirrors db-migration-my-profile.sql.
ALTER TABLE IF EXISTS schoolers.users
    ADD COLUMN IF NOT EXISTS avatar_url VARCHAR(255);

-- ============================================================================
-- SUPPORT INBOX: ticket activity trail
-- ============================================================================
-- Mirrors db-migration-support-inbox.sql. Append-only "what happened" log
-- behind the Activity tab; never stores message bodies or credentials.

ALTER TABLE IF EXISTS schoolers.support_tickets
    ADD COLUMN IF NOT EXISTS category VARCHAR(60);

CREATE TABLE IF NOT EXISTS schoolers.support_ticket_events (
    event_id      SERIAL PRIMARY KEY,
    ticket_id     INTEGER NOT NULL
                  REFERENCES schoolers.support_tickets(ticket_id) ON DELETE CASCADE,
    actor_user_id INTEGER
                  REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    actor_role    VARCHAR(20),
    actor_name    VARCHAR(100),
    action        VARCHAR(40) NOT NULL,
    details       JSON NOT NULL DEFAULT '{}',
    -- UTC-normalized: an offset-free wall-clock value from a daylight-saving
    -- session timezone could order committed transitions backwards across a
    -- fall-back hour; now() AT TIME ZONE 'UTC' keeps one absolute timeline.
    created_at    TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);

CREATE INDEX IF NOT EXISTS idx_support_ticket_events_ticket_created
    ON schoolers.support_ticket_events (ticket_id, created_at);

-- The actor's role is snapshotted from the ticket's opening message, not the
-- user's current role: an account promoted or deactivated after opening a
-- ticket must still appear as the role it had when it wrote it. Falls back to
-- the user's current role only if a ticket has no messages.
--
-- Timestamps: ticket.created_at and support_ticket_messages.created_at are
-- timezone-naive columns written through the session default now() — they
-- hold wall-clock time from the session's timezone (Asia/Kolkata on this
-- deployment). Live events are written on the UTC timeline
-- (clock_timestamp() AT TIME ZONE 'UTC' in support_service). The backfill
-- therefore converts IST -> UTC explicitly; the double AT TIME ZONE makes
-- the result independent of whichever session runs this migration.

INSERT INTO schoolers.support_ticket_events
    (ticket_id, actor_user_id, actor_role, actor_name, action, details, created_at)
SELECT
    t.ticket_id,
    t.created_by,
    COALESCE(opening.author_role, u.role),
    t.created_by_name,
    'ticket.created',
    json_build_object('subject', t.subject),
    (t.created_at AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'UTC'
FROM schoolers.support_tickets t
LEFT JOIN schoolers.users u ON u.user_id = t.created_by
LEFT JOIN LATERAL (
    SELECT m.author_role
    FROM schoolers.support_ticket_messages m
    WHERE m.ticket_id = t.ticket_id
    ORDER BY m.created_at, m.message_id
    LIMIT 1
) opening ON TRUE
WHERE NOT EXISTS (
    SELECT 1 FROM schoolers.support_ticket_events e
    WHERE e.ticket_id = t.ticket_id AND e.action = 'ticket.created'
);

-- Rows an earlier run inserted as the unchanged naive copy are converted too
-- (the NOT EXISTS guard skips them). Equality with the source keeps the
-- statement idempotent: once shifted, the event no longer matches the naive
-- source value, so a re-run converts nothing twice.
UPDATE schoolers.support_ticket_events e
SET created_at = (e.created_at AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'UTC'
FROM schoolers.support_tickets t
WHERE t.ticket_id = e.ticket_id
  AND e.action = 'ticket.created'
  AND e.created_at = t.created_at;

-- A ticket's first message is its description, recorded live as ticket.created
-- (never message.added), so the backfill replays replies only.
--
-- support_ticket_messages.created_at is session-local (Asia/Kolkata) wall time,
-- converted to UTC like the ticket_created backfill above.

INSERT INTO schoolers.support_ticket_events
    (ticket_id, actor_user_id, actor_role, actor_name, action, details, created_at)
SELECT
    m.ticket_id,
    m.author_user_id,
    m.author_role,
    m.author_name,
    'message.added',
    json_build_object('message_id', m.message_id),
    (m.created_at AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'UTC'
FROM schoolers.support_ticket_messages m
WHERE m.message_id NOT IN (
    SELECT DISTINCT ON (ticket_id) message_id
    FROM schoolers.support_ticket_messages
    ORDER BY ticket_id, created_at, message_id
)
  AND NOT EXISTS (
    SELECT 1 FROM schoolers.support_ticket_events e
    WHERE e.ticket_id = m.ticket_id
      AND e.action = 'message.added'
      AND (e.details->>'message_id') = m.message_id::text
  );

-- Convert the naive copies an earlier run inserted (same guard as above, keyed
-- on the message's created_at).
UPDATE schoolers.support_ticket_events e
SET created_at = (e.created_at AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'UTC'
FROM schoolers.support_ticket_messages m
WHERE m.message_id = (e.details->>'message_id')::integer
  AND e.ticket_id = m.ticket_id
  AND e.action = 'message.added'
  AND e.created_at = m.created_at;
