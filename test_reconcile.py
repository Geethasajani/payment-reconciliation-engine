from datetime import date

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

import worker
from adapters import parse_orders_csv
from demo_data import DEMO_AS_OF, EXPECTED_PROBLEMS, EXPECTED_REPORT_PROBLEMS, at, load_demo, payment
from ledger import connect, totals
from main import app
from reconcile import run_reconciliation

ORDER_HEADER = "order_ref,amount,method,date\n"


@pytest.fixture
def conn():
    c = connect()
    c.execute(
        "TRUNCATE mismatches, orders, dead_letters, raw_events, payments, "
        "ledger_entries, ledger_transactions RESTART IDENTITY CASCADE"
    )
    yield c
    c.close()


@pytest.fixture
def client(conn):
    return TestClient(app)


def open_problems(conn):
    rows = conn.execute("SELECT type, subject_key FROM mismatches WHERE status = 'open'").fetchall()
    return {(t, s) for t, s in rows}


def add_order(conn, ref, amount, method, day):
    conn.execute(
        "INSERT INTO orders (order_ref, amount_paise, method, ordered_on) VALUES (%s, %s, %s, %s)",
        (ref, amount, method, day),
    )


def add_raw(conn, source, event_id, event_type, payload, when):
    conn.execute(
        "INSERT INTO raw_events (source, external_event_id, event_type, payload, received_at) "
        "VALUES (%s, %s, %s, %s, %s)",
        (source, event_id, event_type, Jsonb(payload), when),
    )


def test_demo_shop_produces_exactly_the_expected_problems(conn):
    load_demo(conn)
    summary = run_reconciliation(conn, as_of=DEMO_AS_OF)
    assert open_problems(conn) == EXPECTED_PROBLEMS
    assert summary["total_open"] == 8
    assert summary["new_this_run"] == 8


def test_the_demo_ledger_still_balances(conn):
    load_demo(conn)
    debit, credit = totals(conn)
    assert debit == credit


def test_running_twice_does_not_duplicate_or_reset_problems(conn):
    load_demo(conn)
    run_reconciliation(conn, as_of=DEMO_AS_OF)
    first = conn.execute("SELECT id, first_seen_at FROM mismatches ORDER BY id").fetchall()
    second_summary = run_reconciliation(conn, as_of=DEMO_AS_OF)
    second = conn.execute("SELECT id, first_seen_at FROM mismatches ORDER BY id").fetchall()
    assert first == second
    assert len(second) == 8
    assert second_summary["new_this_run"] == 0
    assert second_summary["resolved_this_run"] == 0


def test_a_problem_resolves_itself_when_the_missing_money_arrives(conn):
    load_demo(conn)
    run_reconciliation(conn, as_of=DEMO_AS_OF)

    source, event_id, event_type, payload, _ = payment("evt_late", "pay_3", 75000, "ORD-3", at((12, 19)))
    add_raw(conn, source, event_id, event_type, payload, at((12, 19)))
    worker.run_until_empty(conn)
    summary = run_reconciliation(conn, as_of=DEMO_AS_OF)

    status = conn.execute(
        "SELECT status FROM mismatches WHERE type = 'MISSING_PAYMENT' AND subject_key = 'order:ORD-3'"
    ).fetchone()[0]
    assert status == "resolved"
    assert summary["resolved_this_run"] == 1
    assert ("MISSING_PAYMENT", "order:ORD-3") not in open_problems(conn)
    assert ("MISSING_PAYMENT", "order:ORD-6") in open_problems(conn)


def test_a_resolved_problem_reopens_if_it_comes_back(conn):
    load_demo(conn)
    run_reconciliation(conn, as_of=DEMO_AS_OF)
    conn.execute("UPDATE mismatches SET status = 'resolved' WHERE subject_key = 'order:ORD-3'")
    run_reconciliation(conn, as_of=DEMO_AS_OF)
    assert ("MISSING_PAYMENT", "order:ORD-3") in open_problems(conn)


def test_problems_marked_ignored_stay_ignored(conn):
    load_demo(conn)
    run_reconciliation(conn, as_of=DEMO_AS_OF)
    conn.execute("UPDATE mismatches SET status = 'ignored' WHERE subject_key = 'order:ORD-3'")
    run_reconciliation(conn, as_of=DEMO_AS_OF)
    status = conn.execute("SELECT status FROM mismatches WHERE subject_key = 'order:ORD-3'").fetchone()[0]
    assert status == "ignored"


def test_orders_inside_the_grace_period_are_not_flagged(conn):
    add_order(conn, "ORD-A", 10000, "razorpay", "2026-12-18")
    run_reconciliation(conn, as_of=date(2026, 12, 20))
    assert open_problems(conn) == set()
    run_reconciliation(conn, as_of=date(2026, 12, 21))
    assert open_problems(conn) == {("MISSING_PAYMENT", "order:ORD-A")}


def test_cod_orders_get_a_longer_wait_before_being_flagged(conn):
    add_order(conn, "ORD-C", 10000, "cod", "2026-12-01")
    run_reconciliation(conn, as_of=date(2026, 12, 10))
    assert open_problems(conn) == set()
    run_reconciliation(conn, as_of=date(2026, 12, 20))
    assert open_problems(conn) == {("COD_NOT_REMITTED", "order:ORD-C")}


def test_one_upi_credit_can_only_pay_one_order(conn):
    add_order(conn, "ORD-A", 50000, "upi", "2026-12-01")
    add_order(conn, "ORD-B", 50000, "upi", "2026-12-01")
    add_raw(conn, "bank_csv", "b1", "upi.received", {
        "event": "upi.received", "date": "2026-12-01", "reference": "R1",
        "narration": "UPI/CR/1/X", "amount_paise": 50000}, at((12, 1)))
    worker.run_until_empty(conn)
    run_reconciliation(conn, as_of=date(2026, 12, 20))
    assert open_problems(conn) == {("MISSING_PAYMENT", "order:ORD-B")}


def test_a_upi_credit_outside_the_window_does_not_match(conn):
    add_order(conn, "ORD-A", 50000, "upi", "2026-12-01")
    add_raw(conn, "bank_csv", "b1", "upi.received", {
        "event": "upi.received", "date": "2026-12-15", "reference": "R1",
        "narration": "UPI/CR/1/X", "amount_paise": 50000}, at((12, 15)))
    worker.run_until_empty(conn)
    run_reconciliation(conn, as_of=date(2026, 12, 20))
    assert open_problems(conn) == {("MISSING_PAYMENT", "order:ORD-A")}


def test_a_settlement_without_a_payment_list_is_not_math_checked(conn):
    add_raw(conn, "razorpay", "s1", "settlement.processed", {
        "event": "settlement.processed",
        "payload": {"settlement": {"entity": {"id": "setl_x", "amount": 1000, "fees": 20}}}}, at((12, 1)))
    worker.run_until_empty(conn)
    run_reconciliation(conn, as_of=date(2026, 12, 20))
    kinds = {t for t, _ in open_problems(conn)}
    assert "SETTLEMENT_MISMATCH" not in kinds
    assert "PAYOUT_NOT_IN_BANK" in kinds


def test_a_settlement_listing_an_unknown_payment_is_flagged(conn):
    add_raw(conn, "razorpay", "s1", "settlement.processed", {
        "event": "settlement.processed",
        "payload": {"settlement": {"entity": {
            "id": "setl_x", "amount": 980, "fees": 20, "payment_ids": ["pay_ghost"], "refund_ids": []}}}},
        at((12, 1)))
    worker.run_until_empty(conn)
    run_reconciliation(conn, as_of=date(2026, 12, 2))
    assert ("SETTLEMENT_MISMATCH", "settlement:setl_x") in open_problems(conn)


def test_orders_that_are_fully_paid_and_settled_raise_nothing(conn):
    add_order(conn, "ORD-OK", 100000, "razorpay", "2026-12-01")
    source, event_id, event_type, payload, _ = payment("evt_1", "pay_ok", 100000, "ORD-OK", at((12, 1)))
    add_raw(conn, source, event_id, event_type, payload, at((12, 1)))
    add_raw(conn, "razorpay", "s1", "settlement.processed", {
        "event": "settlement.processed",
        "payload": {"settlement": {"entity": {
            "id": "setl_ok", "amount": 98000, "fees": 2000, "payment_ids": ["pay_ok"], "refund_ids": []}}}},
        at((12, 3)))
    add_raw(conn, "bank_csv", "b1", "bank.gateway_payout", {
        "event": "bank.gateway_payout", "date": "2026-12-04", "reference": "R1",
        "narration": "RAZORPAY", "amount_paise": 98000}, at((12, 4)))
    worker.run_until_empty(conn)
    conn.execute("UPDATE payments SET created_at = %s", (at((12, 1)),))
    run_reconciliation(conn, as_of=date(2026, 12, 30))
    assert open_problems(conn) == set()


# ---- orders CSV ----------------------------------------------------------------

def test_orders_csv_is_parsed():
    result = parse_orders_csv(ORDER_HEADER + "ORD-1,1499.00,COD,2026-12-01\nORD-2,500,upi,03/12/2026\n")
    assert result.errors == []
    assert result.events == [("ORD-1", 149900, "cod", "2026-12-01", None), ("ORD-2", 50000, "upi", "2026-12-03", None)]


def test_orders_csv_errors_are_reported():
    text = ORDER_HEADER + (
        "ORD-1,100,bitcoin,2026-12-01\n"
        "ORD-2,0,upi,2026-12-01\n"
        ",100,upi,2026-12-01\n"
        "ORD-4,100,upi,2026-12-01\n"
        "ORD-4,100,upi,2026-12-01\n"
    )
    result = parse_orders_csv(text)
    assert len(result.errors) == 4
    assert len(result.events) == 1


def test_uploading_orders_twice_stores_them_once(client, conn):
    text = ORDER_HEADER + "ORD-1,100.00,upi,2026-12-01\nORD-2,200.00,cash,2026-12-02\n"
    first = client.post("/ingest/orders", content=text.encode(), headers={"Content-Type": "text/csv"})
    second = client.post("/ingest/orders", content=text.encode(), headers={"Content-Type": "text/csv"})
    assert first.json() == {"new": 2, "duplicate": 0}
    assert second.json() == {"new": 0, "duplicate": 2}
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 2


def test_changing_an_existing_order_is_rejected_and_saves_nothing(client, conn):
    ok = ORDER_HEADER + "ORD-1,100.00,upi,2026-12-01\n"
    client.post("/ingest/orders", content=ok.encode(), headers={"Content-Type": "text/csv"})
    changed = ORDER_HEADER + "ORD-1,999.00,upi,2026-12-01\nORD-2,50.00,cash,2026-12-02\n"
    r = client.post("/ingest/orders", content=changed.encode(), headers={"Content-Type": "text/csv"})
    assert r.status_code == 422
    assert "ORD-1" in r.json()["detail"]["errors"][0]
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


# ---- API -----------------------------------------------------------------------

def test_reconcile_and_mismatches_endpoints(client, conn):
    load_demo(conn)
    r = client.post("/reconcile", params={"as_of": "2026-12-20"})
    assert r.status_code == 200
    body = r.json()
    assert body["total_open"] == 8
    assert body["open_by_type"]["MISSING_PAYMENT"] == 2

    rows = client.get("/mismatches", params={"status": "open"}).json()
    assert len(rows) == 8
    assert {"type", "subject_key", "expected_paise", "actual_paise", "details", "status"} <= set(rows[0])
    assert client.get("/mismatches", params={"status": "resolved"}).json() == []
    assert client.get("/mismatches", params={"status": "nonsense"}).status_code == 422
