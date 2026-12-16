import os
import psycopg

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://postgres:YOUR_PASSWORD@localhost:5432/recon",
)


class UnbalancedTransaction(Exception):
    pass


def connect():
    return psycopg.connect(DATABASE_URL, autocommit=True)


def post_transaction(conn, idempotency_key, description, entries):
    """
    entries: list of (account_name, debit_paise, credit_paise)
    Returns (transaction_id, created). created is False if this
    idempotency_key was already posted (a duplicate), True otherwise.
    """
    if len(entries) < 2:
        raise UnbalancedTransaction("A transaction needs at least 2 entries")

    for _, debit, credit in entries:
        if not isinstance(debit, int) or not isinstance(credit, int):
            raise TypeError("Amounts must be integers in paise, never floats")

    total_debit = sum(e[1] for e in entries)
    total_credit = sum(e[2] for e in entries)
    if total_debit != total_credit:
        raise UnbalancedTransaction(
            f"Debits {total_debit} != credits {total_credit}"
        )

    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO ledger_transactions (idempotency_key, description)
            VALUES (%s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """,
            (idempotency_key, description),
        ).fetchone()

        if row is None:
            existing = conn.execute(
                "SELECT id FROM ledger_transactions WHERE idempotency_key = %s",
                (idempotency_key,),
            ).fetchone()
            return existing[0], False

        tx_id = row[0]
        for account_name, debit, credit in entries:
            conn.execute(
                """
                INSERT INTO ledger_entries
                    (transaction_id, account_id, debit_paise, credit_paise)
                VALUES (%s, (SELECT id FROM ledger_accounts WHERE name = %s), %s, %s)
                """,
                (tx_id, account_name, debit, credit),
            )
    return tx_id, True


def totals(conn):
    debit, credit = conn.execute(
        "SELECT COALESCE(SUM(debit_paise), 0), COALESCE(SUM(credit_paise), 0) FROM ledger_entries"
    ).fetchone()
    return int(debit), int(credit)


def account_balance(conn, account_name):
    debit, credit = conn.execute(
        """
        SELECT COALESCE(SUM(e.debit_paise), 0), COALESCE(SUM(e.credit_paise), 0)
        FROM ledger_entries e JOIN ledger_accounts a ON a.id = e.account_id
        WHERE a.name = %s
        """,
        (account_name,),
    ).fetchone()
    return int(debit - credit)
