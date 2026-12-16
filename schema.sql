CREATE TABLE IF NOT EXISTS ledger_accounts (
    id    SERIAL PRIMARY KEY,
    name  TEXT UNIQUE NOT NULL,
    type  TEXT NOT NULL CHECK (type IN ('asset', 'liability', 'revenue', 'expense'))
);

CREATE TABLE IF NOT EXISTS ledger_transactions (
    id               BIGSERIAL PRIMARY KEY,
    idempotency_key  TEXT UNIQUE NOT NULL,
    description      TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id              BIGSERIAL PRIMARY KEY,
    transaction_id  BIGINT NOT NULL REFERENCES ledger_transactions(id),
    account_id      INT    NOT NULL REFERENCES ledger_accounts(id),
    debit_paise     BIGINT NOT NULL DEFAULT 0 CHECK (debit_paise  >= 0),
    credit_paise    BIGINT NOT NULL DEFAULT 0 CHECK (credit_paise >= 0),
    CHECK (
        (debit_paise > 0 AND credit_paise = 0) OR
        (credit_paise > 0 AND debit_paise = 0)
    )
);

INSERT INTO ledger_accounts (name, type) VALUES
    ('Gateway receivable', 'asset'),
    ('Bank',               'asset'),
    ('Cash',               'asset'),
    ('Gateway fees',       'expense'),
    ('Refunds',            'expense'),
    ('Sales revenue',      'revenue')
ON CONFLICT (name) DO NOTHING;
