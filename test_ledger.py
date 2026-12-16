import psycopg
import pytest
from ledger import connect, post_transaction, totals, account_balance, UnbalancedTransaction


@pytest.fixture
def conn():
    c = connect()
    c.execute("TRUNCATE ledger_entries, ledger_transactions RESTART IDENTITY")
    yield c
    c.close()


SALE = [("Gateway receivable", 100000, 0), ("Sales revenue", 0, 100000)]


def test_balanced_transaction_is_saved(conn):
    tx_id, created = post_transaction(conn, "evt_1", "Payment pay_A", SALE)
    assert created is True
    assert totals(conn) == (100000, 100000)
    assert account_balance(conn, "Gateway receivable") == 100000


def test_unbalanced_transaction_is_rejected_and_nothing_is_saved(conn):
    bad = [("Gateway receivable", 100000, 0), ("Sales revenue", 0, 99000)]
    with pytest.raises(UnbalancedTransaction):
        post_transaction(conn, "evt_2", "Bad", bad)
    assert totals(conn) == (0, 0)


def test_floats_are_rejected(conn):
    bad = [("Gateway receivable", 1000.5, 0), ("Sales revenue", 0, 1000.5)]
    with pytest.raises(TypeError):
        post_transaction(conn, "evt_3", "Float", bad)


def test_same_event_posted_twice_changes_nothing(conn):
    first_id, first_created = post_transaction(conn, "evt_1", "Payment", SALE)
    second_id, second_created = post_transaction(conn, "evt_1", "Payment", SALE)
    assert first_created is True and second_created is False
    assert first_id == second_id
    assert totals(conn) == (100000, 100000)


def test_replaying_many_duplicates_keeps_ledger_correct(conn):
    for _ in range(10):
        post_transaction(conn, "evt_1", "Payment", SALE)
    assert account_balance(conn, "Gateway receivable") == 100000


def test_database_refuses_negative_amounts_even_if_python_is_bypassed(conn):
    conn.execute("INSERT INTO ledger_transactions (idempotency_key) VALUES ('raw')")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO ledger_entries (transaction_id, account_id, debit_paise, credit_paise) "
            "VALUES (1, 1, -500, 0)"
        )


def test_unknown_account_is_rejected_and_nothing_is_saved(conn):
    bad = [("Nonexistent", 500, 0), ("Sales revenue", 0, 500)]
    with pytest.raises(psycopg.errors.NotNullViolation):
        post_transaction(conn, "evt_9", "Bad account", bad)
    assert totals(conn) == (0, 0)
    n = conn.execute("SELECT COUNT(*) FROM ledger_transactions").fetchone()[0]
    assert n == 0
