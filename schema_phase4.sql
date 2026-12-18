INSERT INTO ledger_accounts (name, type) VALUES
    ('Courier fees', 'expense')
ON CONFLICT (name) DO NOTHING;
