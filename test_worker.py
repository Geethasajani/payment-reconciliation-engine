import random
import threading

import pytest
from psycopg.types.json import Jsonb

import worker
from ledger import connect, account_balance, totals


@pytest.fixture
def conn():
    c = connect()
    c.execute(
        "TRUNCATE dead_letters, raw_events, payments, ledger_entries, ledger_transactions "
        "RESTART IDENTITY CASCADE"
    )
    yield c
    c.close()


def payment_event(n, amount=100000):
    payload = {"event": "payment.captured", "payload": {"payment": {"entity": {
        "id": f"pay_{n}", "amount": amount, "order_id": f"order_{n}"}}}}
    return f"evt_pay_{n}", "payment.captured", payload


def refund_event(n, payment_n, amount):
    payload = {"event": "refund.processed", "payload": {"refund": {"entity": {
        "id": f"rfnd_{n}", "payment_id": f"pay_{payment_n}", "amount": amount}}}}
    return f"evt_rfnd_{n}", "refund.processed", payload


def settlement_event(n, net, fees):
    payload = {"event": "settlement.processed", "payload": {"settlement": {"entity": {
        "id": f"setl_{n}", "amount": net, "fees": fees}}}}
    return f"evt_setl_{n}", "settlement.processed", payload


def add_event(conn, event):
    event_id, event_type, payload = event
    conn.execute(
        "INSERT INTO raw_events (source, external_event_id, event_type, payload) "
        "VALUES ('razorpay', %s, %s, %s)",
        (event_id, event_type, Jsonb(payload)),
    )


def fast_forward(conn):
    conn.execute("UPDATE raw_events SET next_attempt_at = now() WHERE status IN ('failed', 'waiting')")


def settle_all(conn, max_rounds=40):
    for _ in range(max_rounds):
        fast_forward(conn)
        if worker.run_until_empty(conn) == 0:
            return


def event_row(conn, event_id):
    return conn.execute(
        "SELECT status, attempts, last_error FROM raw_events WHERE external_event_id = %s",
        (event_id,),
    ).fetchone()


def test_payment_becomes_balanced_ledger_entries(conn):
    add_event(conn, payment_event(1))
    worker.run_until_empty(conn)
    assert event_row(conn, "evt_pay_1")[0] == "processed"
    assert totals(conn) == (100000, 100000)
    assert account_balance(conn, "Gateway receivable") == 100000
    assert account_balance(conn, "Sales revenue") == -100000


def test_processing_the_same_event_twice_changes_nothing(conn):
    add_event(conn, payment_event(1))
    worker.run_until_empty(conn)
    conn.execute("UPDATE raw_events SET status = 'received', next_attempt_at = now()")
    worker.run_until_empty(conn)
    n = conn.execute("SELECT COUNT(*) FROM ledger_transactions").fetchone()[0]
    assert n == 1
    assert totals(conn) == (100000, 100000)


def test_refund_arriving_before_its_payment_waits_then_succeeds(conn):
    add_event(conn, refund_event(1, 1, 20000))
    worker.run_until_empty(conn)
    status, attempts, error = event_row(conn, "evt_rfnd_1")
    assert status == "waiting"
    assert totals(conn) == (0, 0)

    add_event(conn, payment_event(1))
    settle_all(conn)
    assert event_row(conn, "evt_rfnd_1")[0] == "processed"
    assert account_balance(conn, "Gateway receivable") == 80000
    assert account_balance(conn, "Refunds") == 20000


def test_refund_whose_payment_never_arrives_ends_in_dead_letters(conn):
    add_event(conn, refund_event(1, 99, 20000))
    settle_all(conn)
    assert event_row(conn, "evt_rfnd_1")[0] == "dead"
    dead = conn.execute("SELECT error FROM dead_letters").fetchall()
    assert len(dead) == 1 and "Parent never arrived" in dead[0][0]
    assert totals(conn) == (0, 0)


def test_broken_event_is_retried_with_backoff_then_dead_lettered(conn):
    broken = ("evt_bad", "payment.captured",
              {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_x"}}}})
    add_event(conn, broken)

    worker.run_until_empty(conn)
    status, attempts, error = event_row(conn, "evt_bad")
    assert status == "failed" and attempts == 1 and "KeyError" in error
    in_future = conn.execute(
        "SELECT next_attempt_at > now() FROM raw_events WHERE external_event_id = 'evt_bad'"
    ).fetchone()[0]
    assert in_future is True
    assert worker.run_until_empty(conn) == 0

    for _ in range(worker.MAX_ATTEMPTS - 1):
        fast_forward(conn)
        worker.run_until_empty(conn)

    status, attempts, _ = event_row(conn, "evt_bad")
    assert status == "dead" and attempts == worker.MAX_ATTEMPTS
    assert conn.execute("SELECT COUNT(*) FROM dead_letters").fetchone()[0] == 1
    assert totals(conn) == (0, 0)
    assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0


def test_settlement_records_bank_money_and_fees(conn):
    add_event(conn, payment_event(1, 50000))
    add_event(conn, settlement_event(1, 49000, 1000))
    settle_all(conn)
    assert account_balance(conn, "Bank") == 49000
    assert account_balance(conn, "Gateway fees") == 1000
    assert account_balance(conn, "Gateway receivable") == 0
    debit, credit = totals(conn)
    assert debit == credit


def test_settlement_with_zero_fees_still_balances(conn):
    add_event(conn, payment_event(1, 50000))
    add_event(conn, settlement_event(1, 50000, 0))
    settle_all(conn)
    assert account_balance(conn, "Bank") == 50000
    assert account_balance(conn, "Gateway receivable") == 0


def test_unsupported_event_types_are_marked_processed_and_ignored(conn):
    add_event(conn, ("evt_other", "order.paid", {"event": "order.paid"}))
    worker.run_until_empty(conn)
    assert event_row(conn, "evt_other")[0] == "processed"
    assert totals(conn) == (0, 0)


def test_shuffled_events_end_in_the_same_ledger_as_a_clean_run(conn):
    events = [
        payment_event(1, 100000),
        payment_event(2, 50000),
        refund_event(1, 1, 20000),
        settlement_event(1, 49000, 1000),
        payment_event(3, 75000),
    ]
    random.shuffle(events)
    for event in events:
        add_event(conn, event)
    settle_all(conn)

    assert conn.execute("SELECT COUNT(*) FROM raw_events WHERE status = 'processed'").fetchone()[0] == 5
    assert account_balance(conn, "Gateway receivable") == 155000
    assert account_balance(conn, "Bank") == 49000
    assert account_balance(conn, "Gateway fees") == 1000
    assert account_balance(conn, "Refunds") == 20000
    assert account_balance(conn, "Sales revenue") == -225000
    debit, credit = totals(conn)
    assert debit == credit


def test_two_workers_at_the_same_time_never_process_an_event_twice(conn):
    for n in range(1, 41):
        add_event(conn, payment_event(n, 100000))

    errors = []

    def run_worker():
        try:
            c = connect()
            worker.run_until_empty(c)
            c.close()
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=run_worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert conn.execute("SELECT COUNT(*) FROM ledger_transactions").fetchone()[0] == 40
    assert conn.execute("SELECT COUNT(*) FROM raw_events WHERE status = 'processed'").fetchone()[0] == 40
    assert account_balance(conn, "Gateway receivable") == 4000000
