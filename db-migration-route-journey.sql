-- Vehicle Running Status and Journey Progress (no GPS).
--
-- Adds journey tracking to the transport / routes module:
--   * route journey columns (current stop, delay reason, last update)
--   * route status history (append-only audit trail)
--   * stop-wise progress (arrival / pickup / drop timestamps)
--   * extended status vocabulary for routes and trips
--
-- Every statement is idempotent, so this file is safe to run more than once.

-- ---------------------------------------------------------------------------
-- 1. Route journey columns
-- ---------------------------------------------------------------------------
ALTER TABLE IF EXISTS schoolers.routes
    ADD COLUMN IF NOT EXISTS current_stop_id INTEGER
        REFERENCES schoolers.route_stops(stop_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS delay_reason VARCHAR(255),
    ADD COLUMN IF NOT EXISTS last_status_update TIMESTAMP;

-- ---------------------------------------------------------------------------
-- 2. Retired stops
-- ---------------------------------------------------------------------------
-- Removed stops are soft-deleted, not deleted, so live route/timetable views
-- keep their reference. RouteStop.is_active is read by every transport route
-- query, so deployments upgrading an existing database need this column even
-- when they only apply the journey migration.
ALTER TABLE IF EXISTS schoolers.route_stops
    ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT true;

-- ---------------------------------------------------------------------------
-- 3. Extend the route status vocabulary (keep legacy "On route" / "Inactive")
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'schoolers' AND table_name = 'routes'
          AND column_name = 'status'
    ) THEN
        -- Only rebuild the check constraint if it doesn't already cover the
        -- new journey statuses. We cannot drop/recreate a named check
        -- constraint idempotently without knowing its name, so we add the
        -- missing values only when the constraint exists with the old set.
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'schoolers.routes'::regclass
              AND conname = 'routes_status_check'
              AND pg_get_constraintdef(oid) LIKE '%starting_soon%'
        ) THEN
            ALTER TABLE schoolers.routes
                DROP CONSTRAINT IF EXISTS routes_status_check;
            ALTER TABLE schoolers.routes
                ADD CONSTRAINT routes_status_check
                    CHECK (status IN (
                        'Scheduled', 'Starting Soon', 'Running', 'On route',
                        'Delayed', 'At Stop', 'Completed', 'Cancelled', 'Inactive'
                    ));
        END IF;
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 4. Route status history (append-only audit trail)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schoolers.route_status_history (
    history_id    SERIAL PRIMARY KEY,
    route_id      INTEGER NOT NULL REFERENCES schoolers.routes(route_id) ON DELETE CASCADE,
    from_status   VARCHAR(15),
    to_status     VARCHAR(15) NOT NULL,
    action        VARCHAR(60),
    reason        VARCHAR(255),
    changed_by    INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    changed_at    TIMESTAMP NOT NULL DEFAULT now(),
    modified_by   INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at   TIMESTAMP NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS route_status_history_route_idx
    ON schoolers.route_status_history (route_id, changed_at DESC);

ALTER TABLE IF EXISTS schoolers.route_status_history
    ADD COLUMN IF NOT EXISTS action VARCHAR(60);

-- ---------------------------------------------------------------------------
-- 5. Stop-wise progress (no GPS; arrival / pickup / drop timestamps)
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 6. Immutable stop identity for completed trips
-- ---------------------------------------------------------------------------
-- Trip-stop progress records the stop name/order at write time. Retiring,
-- renaming or reordering a RouteStop must not rewrite trip history, while the
-- live route/timetable views keep reading RouteStop. db-migrations.sql owns
-- the table and its backfill; this idempotent repair keeps standalone journey
-- deployments in sync.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
         WHERE table_schema = 'schoolers' AND table_name = 'trip_stop_progress'
    ) THEN
        ALTER TABLE schoolers.trip_stop_progress
            ADD COLUMN IF NOT EXISTS stop_name VARCHAR(120),
            ADD COLUMN IF NOT EXISTS stop_order INTEGER;

        UPDATE schoolers.trip_stop_progress tsp
           SET stop_name = COALESCE(tsp.stop_name, rs.name),
               stop_order = COALESCE(tsp.stop_order, rs.stop_order)
          FROM schoolers.route_stops rs
         WHERE tsp.stop_id = rs.stop_id
           AND (tsp.stop_name IS NULL OR tsp.stop_order IS NULL);
    END IF;
END $$;
