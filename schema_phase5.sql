CREATE TABLE IF NOT EXISTS orders (
    id            BIGSERIAL PRIMARY KEY,
    order_ref     TEXT UNIQUE NOT NULL,
    amount_paise  BIGINT NOT NULL CHECK (amount_paise > 0),
    method        TEXT NOT NULL CHECK (method IN ('razorpay', 'upi', 'cash', 'cod')),
    ordered_on    DATE NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mismatches (
    id              BIGSERIAL PRIMARY KEY,
    type            TEXT NOT NULL CHECK (type IN (
                        'MISSING_PAYMENT', 'COD_NOT_REMITTED', 'AMOUNT_MISMATCH',
                        'DUPLICATE_PAYMENT', 'UNSETTLED_PAYMENT',
                        'SETTLEMENT_MISMATCH', 'PAYOUT_NOT_IN_BANK')),
    subject_key     TEXT NOT NULL,
    order_ref       TEXT,
    expected_paise  BIGINT,
    actual_paise    BIGINT,
    details         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'ignored')),
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at     TIMESTAMPTZ,
    UNIQUE (type, subject_key)
);
