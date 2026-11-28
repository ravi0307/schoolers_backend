-- Teacher Portal redesign: responsibilities, attendance workflow, correction
-- requests and a teacher-owned notification inbox.
--
-- Plain SQL migration (the project has no Alembic). Every DDL statement is
-- idempotent so it can be replayed safely during a rolling deployment.

-- 1. Scoped teaching assignments ------------------------------------------------
ALTER TABLE teacher_class_subjects
    ADD COLUMN IF NOT EXISTS academic_year_id INTEGER REFERENCES academic_years(year_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS valid_from DATE,
    ADD COLUMN IF NOT EXISTS valid_to DATE,
    ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;

CREATE INDEX IF NOT EXISTS idx_teacher_load_staff_year
    ON teacher_class_subjects (staff_id, academic_year_id, is_active);
CREATE INDEX IF NOT EXISTS idx_teacher_load_class_subject
    ON teacher_class_subjects (class_id, subject_id, is_active);

-- 2. Explicit class-teacher responsibilities ------------------------------------
CREATE TABLE IF NOT EXISTS class_teacher_assignments (
    assignment_id        SERIAL PRIMARY KEY,
    school_id            INTEGER NOT NULL REFERENCES schools(school_id) ON DELETE CASCADE,
    staff_id             INTEGER NOT NULL REFERENCES staff(staff_id) ON DELETE CASCADE,
    class_id             INTEGER NOT NULL REFERENCES classes(class_id) ON DELETE CASCADE,
    academic_year_id     INTEGER REFERENCES academic_years(year_id) ON DELETE SET NULL,
    responsibility_type  VARCHAR(20) NOT NULL DEFAULT 'primary',
    valid_from           DATE,
    valid_to             DATE,
    is_active            BOOLEAN NOT NULL DEFAULT TRUE,
    modified_by          INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    modified_at          TIMESTAMP DEFAULT now(),
    CONSTRAINT ck_class_teacher_assignment_type
        CHECK (responsibility_type IN ('primary', 'assistant', 'substitute'))
);
CREATE INDEX IF NOT EXISTS idx_class_teacher_staff_school
    ON class_teacher_assignments (staff_id, school_id, is_active);
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_primary_class_teacher
    ON class_teacher_assignments (class_id, academic_year_id)
    WHERE is_active AND responsibility_type = 'primary';
-- NULLs are distinct in PostgreSQL unique indexes; yearless primary rows need
-- their own partial uniqueness guarantee.
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_primary_class_teacher_null_year
    ON class_teacher_assignments (class_id)
    WHERE is_active AND responsibility_type = 'primary' AND academic_year_id IS NULL;

-- Backfill only from the legacy pointer. No history is invented.
INSERT INTO class_teacher_assignments (
    school_id, staff_id, class_id, responsibility_type, is_active
)
SELECT c.school_id, c.class_teacher_staff_id, c.class_id, 'primary', TRUE
FROM classes c
WHERE c.class_teacher_staff_id IS NOT NULL
  -- Any explicit record wins: replay must never re-enable a responsibility an
  -- administrator deactivated, even if the legacy pointer is unchanged.
  AND NOT EXISTS (
      SELECT 1 FROM class_teacher_assignments a
      WHERE a.class_id = c.class_id
  );

-- 3. Explicit teacher capabilities ---------------------------------------------
CREATE TABLE IF NOT EXISTS teacher_permissions (
    permission_id  SERIAL PRIMARY KEY,
    school_id      INTEGER NOT NULL REFERENCES schools(school_id) ON DELETE CASCADE,
    staff_id       INTEGER NOT NULL REFERENCES staff(staff_id) ON DELETE CASCADE,
    permission_key VARCHAR(40) NOT NULL,
    is_active      BOOLEAN NOT NULL DEFAULT TRUE,
    granted_by     INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    granted_at     TIMESTAMP DEFAULT now(),
    modified_by    INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    modified_at    TIMESTAMP DEFAULT now(),
    CONSTRAINT uq_teacher_permission UNIQUE (school_id, staff_id, permission_key),
    CONSTRAINT ck_teacher_permission_key
        CHECK (permission_key IN ('school_broadcast', 'approve_leave', 'manage_timetable'))
);

-- 4. Attendance workflow --------------------------------------------------------
CREATE TABLE IF NOT EXISTS attendance_sessions (
    session_id            SERIAL PRIMARY KEY,
    school_id             INTEGER NOT NULL REFERENCES schools(school_id) ON DELETE CASCADE,
    class_id              INTEGER NOT NULL REFERENCES classes(class_id) ON DELETE CASCADE,
    subject_id            INTEGER REFERENCES subjects(subject_id) ON DELETE SET NULL,
    attendance_date       DATE NOT NULL,
    scope_key             VARCHAR(20) NOT NULL DEFAULT 'class',
    responsible_staff_id  INTEGER REFERENCES staff(staff_id) ON DELETE SET NULL,
    workflow_status       VARCHAR(20) NOT NULL DEFAULT 'draft',
    submitted_at          TIMESTAMP,
    submitted_by          INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    locked_at             TIMESTAMP,
    locked_by             INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    created_at            TIMESTAMP DEFAULT now(),
    modified_by           INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    modified_at           TIMESTAMP DEFAULT now(),
    CONSTRAINT uq_attendance_session UNIQUE (school_id, class_id, attendance_date, scope_key),
    CONSTRAINT ck_attendance_session_status
        CHECK (workflow_status IN ('draft', 'submitted', 'locked'))
);

ALTER TABLE attendance
    ADD COLUMN IF NOT EXISTS workflow_status VARCHAR(20) NOT NULL DEFAULT 'legacy',
    ADD COLUMN IF NOT EXISTS session_id INTEGER REFERENCES attendance_sessions(session_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS updated_by_user INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP DEFAULT now();

-- Existing rows are legacy by construction; never fabricate submitted state.
UPDATE attendance SET workflow_status = 'legacy' WHERE workflow_status IS NULL;
CREATE INDEX IF NOT EXISTS idx_attendance_class_date
    ON attendance (class_id, date, workflow_status);
CREATE INDEX IF NOT EXISTS idx_attendance_session ON attendance (session_id);

CREATE TABLE IF NOT EXISTS attendance_history (
    history_id    SERIAL PRIMARY KEY,
    attendance_id INTEGER NOT NULL REFERENCES attendance(attendance_id) ON DELETE CASCADE,
    student_id    INTEGER NOT NULL REFERENCES students(student_id) ON DELETE CASCADE,
    school_id     INTEGER NOT NULL REFERENCES schools(school_id) ON DELETE CASCADE,
    old_status    VARCHAR(10),
    new_status    VARCHAR(10) NOT NULL,
    changed_by    INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    reason        VARCHAR(1000),
    created_at    TIMESTAMP DEFAULT now(),
    modified_by   INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    modified_at   TIMESTAMP DEFAULT now()
);
-- Widen existing installations: accepted correction reasons are up to 500
-- characters and the approval prefix pushes the history entry past 255.
ALTER TABLE attendance_history ALTER COLUMN reason TYPE VARCHAR(1000);
CREATE INDEX IF NOT EXISTS idx_attendance_history_student
    ON attendance_history (student_id, created_at);
CREATE INDEX IF NOT EXISTS idx_attendance_history_row
    ON attendance_history (attendance_id);

CREATE TABLE IF NOT EXISTS attendance_correction_requests (
    request_id           SERIAL PRIMARY KEY,
    school_id            INTEGER NOT NULL REFERENCES schools(school_id) ON DELETE CASCADE,
    attendance_id        INTEGER NOT NULL REFERENCES attendance(attendance_id) ON DELETE CASCADE,
    student_id           INTEGER NOT NULL REFERENCES students(student_id) ON DELETE CASCADE,
    requested_status     VARCHAR(10) NOT NULL,
    reason               VARCHAR(500) NOT NULL,
    requested_by         INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    requested_by_staff   INTEGER REFERENCES staff(staff_id) ON DELETE SET NULL,
    status               VARCHAR(20) NOT NULL DEFAULT 'pending',
    decided_by           INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    decided_at           TIMESTAMP,
    decision_note        VARCHAR(500),
    created_at           TIMESTAMP DEFAULT now(),
    modified_by          INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    modified_at          TIMESTAMP DEFAULT now(),
    CONSTRAINT ck_attendance_correction_status
        CHECK (status IN ('pending', 'approved', 'rejected'))
);
CREATE INDEX IF NOT EXISTS idx_attendance_correction_school_status
    ON attendance_correction_requests (school_id, status, created_at);

-- 5. Marks correction requests --------------------------------------------------
CREATE TABLE IF NOT EXISTS mark_correction_requests (
    request_id              SERIAL PRIMARY KEY,
    school_id               INTEGER NOT NULL REFERENCES schools(school_id) ON DELETE CASCADE,
    mark_id                 INTEGER NOT NULL REFERENCES marks(mark_id) ON DELETE CASCADE,
    requested_score         INTEGER,
    requested_grade_level_id INTEGER REFERENCES grade_levels(level_id) ON DELETE RESTRICT,
    requested_assessment_status VARCHAR(20),
    reason                  VARCHAR(500) NOT NULL,
    requested_by            INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    requested_by_staff      INTEGER REFERENCES staff(staff_id) ON DELETE SET NULL,
    status                  VARCHAR(20) NOT NULL DEFAULT 'pending',
    decided_by              INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    decided_at              TIMESTAMP,
    decision_note           VARCHAR(500),
    created_at              TIMESTAMP DEFAULT now(),
    modified_by             INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    modified_at             TIMESTAMP DEFAULT now(),
    CONSTRAINT ck_mark_correction_request_status
        CHECK (status IN ('pending', 'approved', 'rejected'))
);
CREATE INDEX IF NOT EXISTS idx_mark_correction_request_school
    ON mark_correction_requests (school_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_mark_correction_request_mark
    ON mark_correction_requests (mark_id);
-- One open proposal per mark: the admin queue must never receive two pending
-- rows that can be approved in sequence and overwrite each other.
CREATE UNIQUE INDEX IF NOT EXISTS uq_mark_correction_request_pending
    ON mark_correction_requests (mark_id)
    WHERE status = 'pending';

-- 6. Teacher notification inbox -------------------------------------------------
CREATE TABLE IF NOT EXISTS teacher_notifications (
    notification_id   SERIAL PRIMARY KEY,
    school_id         INTEGER NOT NULL REFERENCES schools(school_id) ON DELETE CASCADE,
    recipient_user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    category          VARCHAR(30) NOT NULL DEFAULT 'general',
    title             VARCHAR(200) NOT NULL,
    message           TEXT NOT NULL,
    source_module     VARCHAR(40),
    source_type       VARCHAR(40),
    source_event_key  VARCHAR(255),
    deep_link         VARCHAR(255),
    priority          VARCHAR(20) NOT NULL DEFAULT 'normal',
    read_at           TIMESTAMP,
    created_at        TIMESTAMP DEFAULT now(),
    is_active         BOOLEAN NOT NULL DEFAULT TRUE,
    modified_by       INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    modified_at       TIMESTAMP DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_teacher_notification_recipient
    ON teacher_notifications (recipient_user_id, read_at, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_teacher_notification_event
    ON teacher_notifications (recipient_user_id, source_event_key)
    WHERE source_event_key IS NOT NULL;
