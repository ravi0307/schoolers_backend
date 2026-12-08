-- Support Inbox redesign: ticket activity trail.
--
-- Apply explicitly to the target database (local dev / prod). Every statement
-- is idempotent and safe to re-run. The test suite builds its schema from the
-- SQLAlchemy models, not from this file.
--
-- Adds support_ticket_events, the append-only "what happened" log behind the
-- Activity tab (ticket created, reply added, attachment uploaded, status
-- moved). It never stores message bodies or credentials — only small JSON
-- details such as the subject, message id, filenames, and status transition.
--
-- Also backfills the two events that can be reconstructed from existing rows
-- (ticket.created and message.added) so historical tickets are not blank.
-- Status changes before this migration cannot be reconstructed and are not
-- fabricated.

-- The model has carried support_tickets.category since the master-schools
-- redesign; keep the SQL schema in step for databases created from this file.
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
    created_at    TIMESTAMP NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_support_ticket_events_ticket_created
    ON schoolers.support_ticket_events (ticket_id, created_at);

-- ---- Backfill: ticket.created ---------------------------------------------

INSERT INTO schoolers.support_ticket_events
    (ticket_id, actor_user_id, actor_role, actor_name, action, details, created_at)
SELECT
    t.ticket_id,
    t.created_by,
    u.role,
    t.created_by_name,
    'ticket.created',
    json_build_object('subject', t.subject),
    t.created_at
FROM schoolers.support_tickets t
LEFT JOIN schoolers.users u ON u.user_id = t.created_by
WHERE NOT EXISTS (
    SELECT 1
    FROM schoolers.support_ticket_events e
    WHERE e.ticket_id = t.ticket_id
      AND e.action = 'ticket.created'
);

-- ---- Backfill: message.added ----------------------------------------------

INSERT INTO schoolers.support_ticket_events
    (ticket_id, actor_user_id, actor_role, actor_name, action, details, created_at)
SELECT
    m.ticket_id,
    m.author_user_id,
    m.author_role,
    m.author_name,
    'message.added',
    json_build_object('message_id', m.message_id),
    m.created_at
FROM schoolers.support_ticket_messages m
WHERE NOT EXISTS (
    SELECT 1
    FROM schoolers.support_ticket_events e
    WHERE e.ticket_id = m.ticket_id
      AND e.action = 'message.added'
      AND (e.details->>'message_id') = m.message_id::text
);
