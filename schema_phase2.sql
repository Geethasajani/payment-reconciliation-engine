CREATE TABLE IF NOT EXISTS raw_events (
    id                 BIGSERIAL PRIMARY KEY,
    source             TEXT NOT NULL,
    external_event_id  TEXT NOT NULL,
    event_type         TEXT,
    payload            JSONB NOT NULL,
    status             TEXT NOT NULL DEFAULT 'received'
                       CHECK (status IN ('received', 'processing', 'processed', 'failed', 'dead')),
    attempts           INT NOT NULL DEFAULT 0,
    received_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source, external_event_id)
);
