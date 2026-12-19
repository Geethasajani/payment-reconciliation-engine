ALTER TABLE orders ADD COLUMN IF NOT EXISTS razorpay_order_id TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_razorpay_order_id
    ON orders (razorpay_order_id) WHERE razorpay_order_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS settlements (
    id             BIGSERIAL PRIMARY KEY,
    settlement_id  TEXT UNIQUE NOT NULL,
    utr            TEXT,
    settled_on     DATE NOT NULL,
    net_paise      BIGINT NOT NULL,
    fees_paise     BIGINT NOT NULL DEFAULT 0 CHECK (fees_paise >= 0),
    source         TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS settlement_items (
    id              BIGSERIAL PRIMARY KEY,
    settlement_id   TEXT NOT NULL REFERENCES settlements (settlement_id),
    entity_id       TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('payment', 'refund')),
    amount_paise    BIGINT NOT NULL CHECK (amount_paise > 0),
    credit_paise    BIGINT NOT NULL DEFAULT 0 CHECK (credit_paise >= 0),
    debit_paise     BIGINT NOT NULL DEFAULT 0 CHECK (debit_paise >= 0),
    order_ref       TEXT,
    order_receipt   TEXT,
    UNIQUE (settlement_id, entity_id)
);

-- settlements that were already posted from webhooks before this table existed
INSERT INTO settlements (settlement_id, utr, settled_on, net_paise, fees_paise, source)
SELECT payload->'payload'->'settlement'->'entity'->>'id',
       NULL,
       received_at::date,
       (payload->'payload'->'settlement'->'entity'->>'amount')::bigint,
       COALESCE((payload->'payload'->'settlement'->'entity'->>'fees')::bigint, 0),
       'webhook'
FROM raw_events
WHERE event_type = 'settlement.processed' AND status = 'processed'
ON CONFLICT (settlement_id) DO NOTHING;

ALTER TABLE mismatches DROP CONSTRAINT IF EXISTS mismatches_type_check;
ALTER TABLE mismatches ADD CONSTRAINT mismatches_type_check CHECK (type IN (
    'MISSING_PAYMENT', 'COD_NOT_REMITTED', 'AMOUNT_MISMATCH', 'DUPLICATE_PAYMENT',
    'UNSETTLED_PAYMENT', 'SETTLEMENT_MISMATCH', 'PAYOUT_NOT_IN_BANK', 'PAYOUT_AMOUNT_MISMATCH'));
