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

-- Derive a sortable price from the legacy display string where possible.
UPDATE schoolers.barter_listings
   SET price_amount = NULLIF(regexp_replace(price, '[^0-9.]', '', 'g'), '')::numeric
 WHERE price_amount IS NULL
   AND NULLIF(regexp_replace(price, '[^0-9.]', '', 'g'), '') IS NOT NULL;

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
    requester_user_id   INTEGER NOT NULL
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    owner_user_id       INTEGER NOT NULL
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    request_type        VARCHAR(12) NOT NULL DEFAULT 'purchase',
    offered_price       NUMERIC(12, 2),
    exchange_listing_id INTEGER
        REFERENCES schoolers.barter_listings(listing_id) ON DELETE SET NULL,
    message             TEXT,
    counter_price       NUMERIC(12, 2),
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
    seller_id            INTEGER NOT NULL
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    buyer_id             INTEGER NOT NULL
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
    sender_user_id    INTEGER NOT NULL
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    recipient_user_id INTEGER NOT NULL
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
    reporter_user_id INTEGER NOT NULL
        REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    reason           VARCHAR(40) NOT NULL,
    details          TEXT,
    status           VARCHAR(12) NOT NULL DEFAULT 'open',
    created_at       TIMESTAMP NOT NULL DEFAULT now(),
    modified_by      INTEGER REFERENCES schoolers.users(user_id) ON DELETE SET NULL,
    modified_at      TIMESTAMP DEFAULT now()
);

-- A listing can have at most one accepted request. Enforced by the database
-- so concurrent accepts cannot both win a race.
CREATE UNIQUE INDEX IF NOT EXISTS idx_barter_requests_one_accepted
    ON schoolers.barter_requests (listing_id) WHERE status = 'accepted';

-- The offered side of an exchange must not be promised in two deals either.
CREATE UNIQUE INDEX IF NOT EXISTS idx_barter_requests_one_accepted_offer
    ON schoolers.barter_requests (exchange_listing_id)
    WHERE status = 'accepted' AND exchange_listing_id IS NOT NULL;
