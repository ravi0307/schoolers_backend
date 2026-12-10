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
    -- UTC-normalized: see the same column in db-migrations.sql.
    created_at    TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);

CREATE INDEX IF NOT EXISTS idx_support_ticket_events_ticket_created
    ON schoolers.support_ticket_events (ticket_id, created_at);

-- ---- Backfill: ticket.created ---------------------------------------------
--
-- The actor's role is snapshotted from the ticket's opening message rather
-- than the user's CURRENT role: a school-admin account promoted to Sub-Master
-- (or deactivated) after opening a ticket must still appear as the role they
-- had when they wrote it. The opening message is the only historical record
-- of that. Falls back to the user's current role only if a ticket somehow has
-- no messages.
--
-- Timestamps: support_tickets.created_at is a naive column written through
-- the session default now(), so it holds the *session-local* wall clock.
-- This deployment's sessions run in Asia/Kolkata, while live events are
-- written on the UTC timeline (clock_timestamp() AT TIME ZONE 'UTC' in
-- support_service). The backfill therefore converts IST -> UTC explicitly;
-- the double AT TIME ZONE makes the result independent of whichever session
-- runs this migration.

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
    SELECT 1
    FROM schoolers.support_ticket_events e
    WHERE e.ticket_id = t.ticket_id
      AND e.action = 'ticket.created'
);

-- Rows an earlier run inserted as the unchanged naive copy are converted too
-- (the NOT EXISTS guard above skips them). Equality with the source keeps the
-- statement idempotent: once shifted, the event no longer matches the naive
-- source value, so a re-run converts nothing twice.
UPDATE schoolers.support_ticket_events e
SET created_at = (e.created_at AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'UTC'
FROM schoolers.support_tickets t
WHERE t.ticket_id = e.ticket_id
  AND e.action = 'ticket.created'
  AND e.created_at = t.created_at;

-- ---- Backfill: message.added ----------------------------------------------
--
-- Each ticket's FIRST message is its description, recorded at creation time —
-- live ticket creation never emits message.added for it (only ticket.created,
-- and attachment.added when files came along). The backfill mirrors that: it
-- replays replies only, so a fresh ticket does not end up with both a
-- "created" and a "replied" entry describing the same text.
--
-- support_ticket_messages.created_at is session-local wall time (Asia/Kolkata
-- on this deployment) — converted to the events' UTC timeline like above.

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
    -- The opening (description) message of every ticket, oldest first.
    SELECT DISTINCT ON (ticket_id) message_id
    FROM schoolers.support_ticket_messages
    ORDER BY ticket_id, created_at, message_id
)
  AND NOT EXISTS (
    SELECT 1
    FROM schoolers.support_ticket_events e
    WHERE e.ticket_id = m.ticket_id
      AND e.action = 'message.added'
      AND (e.details->>'message_id') = m.message_id::text
);

-- Convert the naive copies an earlier run inserted (same idempotency guard
-- as the ticket.created update above, keyed on the message's created_at).
UPDATE schoolers.support_ticket_events e
SET created_at = (e.created_at AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'UTC'
FROM schoolers.support_ticket_messages m
WHERE m.message_id = (e.details->>'message_id')::integer
  AND e.ticket_id = m.ticket_id
  AND e.action = 'message.added'
  AND e.created_at = m.created_at;
