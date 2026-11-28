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

-- Existing databases need the counteroffer revision too. Old rows start at 0;
-- every subsequent counter increments it under the request row lock.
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
