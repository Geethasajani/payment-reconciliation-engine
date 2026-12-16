ALTER TABLE raw_events DROP CONSTRAINT IF EXISTS raw_events_status_check;
ALTER TABLE raw_events ADD CONSTRAINT raw_events_status_check
    CHECK (status IN ('received', 'processing', 'processed', 'failed', 'waiting', 'dead'));

ALTER TABLE raw_events ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE raw_events ADD COLUMN IF NOT EXISTS last_error TEXT;

CREATE INDEX IF NOT EXISTS idx_raw_events_pending
    ON raw_events (next_attempt_at)
    WHERE status IN ('received', 'failed', 'waiting');

CREATE TABLE IF NOT EXISTS payments (
    id            BIGSERIAL PRIMARY KEY,
    external_id   TEXT UNIQUE NOT NULL,
    order_ref     TEXT,
    amount_paise  BIGINT NOT NULL CHECK (amount_paise > 0),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS dead_letters (
    id            BIGSERIAL PRIMARY KEY,
    raw_event_id  BIGINT UNIQUE NOT NULL REFERENCES raw_events(id),
    error         TEXT NOT NULL,
    failed_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
