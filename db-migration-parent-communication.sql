-- Parent Portal Communication module.
--
-- Extends the existing `broadcasts` feed with announcement metadata and adds
-- per-parent notification state. It deliberately reuses `parent_student` for
-- the parent/child relationship and `email_deliveries` for outbound email;
-- no duplicate broadcast, parent-child, or email log is introduced.
--
-- Every statement is idempotent, so this file is safe to run more than once.

-- ---------------------------------------------------------------------------
-- 0. Prerequisites for the announcement foreign keys. A database restored from
-- the base schema alone needs these tables; the definitions mirror the
-- academic-calendar and examination-setup migrations.
-- ---------------------------------------------------------------------------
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
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 2. Parent notification inbox
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 3. Delivery tracking (independent of read/unread)
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 4. Persistent parent preferences
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 5. Announcement acknowledgements
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 6. Secure announcement attachment metadata
-- ---------------------------------------------------------------------------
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
