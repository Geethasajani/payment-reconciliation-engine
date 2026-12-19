from datetime import date

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

import worker
from adapters import parse_settlement_report_csv
from demo_data import DEMO_AS_OF, EXPECTED_REPORT_PROBLEMS, at, load_demo, payment
from ledger import connect, account_balance, totals
from main import app
from reconcile import run_reconciliation

HEADER = "entity_id,type,debit,credit,amount,fee,tax,settled_at,settlement_id,settlement_utr,order_id,order_receipt\n"
GOOD = HEADER + (
    "pay_1,payment,0,485.00,500.00,15.00,0,2026-12-10,setl_1,UTR1,order_A,ORD-1\n"
    "pay_2,payment,0,291.00,300.00,9.00,0,2026-12-10,setl_1,UTR1,order_B,ORD-2\n"
    "rfnd_1,refund,50.00,0,50.00,0,0,2026-12-10,setl_1,UTR1,order_B,ORD-2\n"
)


@pytest.fixture
def conn():
    c = connect()
    yield c
    c.close()


@pytest.fixture
def client():
    return TestClient(app)


def post_report(client, text, **params):
    return client.post("/ingest/settlement-report", params=params, content=text.encode(),
                       headers={"Content-Type": "text/csv"})


def open_problems(conn):
    return {(t, s) for t, s in conn.execute("SELECT type, subject_key FROM mismatches WHERE status = 'open'")}


def add_raw(conn, source, event_id, event_type, payload, when):
    conn.execute(
        "INSERT INTO raw_events (source, external_event_id, event_type, payload, received_at) "
        "VALUES (%s, %s, %s, %s, %s)", (source, event_id, event_type, Jsonb(payload), when))


# ---- parser ---------------------------------------------------------------------

def test_report_becomes_one_settlement_with_net_fees_and_items():
    result = parse_settlement_report_csv(GOOD)
    assert result.errors == []
    event_id, event_type, payload = result.events[0]
    entity = payload["payload"]["settlement"]["entity"]
    assert (event_id, event_type) == ("setl_1", "settlement.processed")
    assert entity["amount"] == 72600
    assert entity["fees"] == 2400
    assert entity["utr"] == "UTR1" and entity["settled_on"] == "2026-12-10"
    assert entity["payment_ids"] == ["pay_1", "pay_2"] and entity["refund_ids"] == ["rfnd_1"]
    assert len(entity["items"]) == 3


def test_report_with_two_settlements_gives_two_events():
    text = GOOD + "pay_3,payment,0,98.00,100.00,2.00,0,2026-12-11,setl_2,UTR2,order_C,ORD-3\n"
    result = parse_settlement_report_csv(text)
    assert [e[0] for e in result.events] == ["setl_1", "setl_2"]


def test_report_in_paise_and_with_unix_timestamps():
    text = HEADER + "pay_1,payment,0,97100,100000,2900,0,1568176960,setl_1,UTR1,order_A,\n"
    result = parse_settlement_report_csv(text, amounts_in="paise")
    entity = result.events[0][2]["payload"]["settlement"]["entity"]
    assert entity["amount"] == 97100 and entity["fees"] == 2900
    assert entity["settled_on"] == "2019-09-11"


@pytest.mark.parametrize("row, message", [
    ("adj_1,adjustment,0,10.00,10.00,0,0,2026-12-10,setl_1,UTR1,,\n", "not supported"),
    ("pay_1,payment,0,600.00,500.00,0,0,2026-12-10,setl_1,UTR1,,\n", "credit"),
    ("rfnd_1,refund,40.00,0,50.00,0,0,2026-12-10,setl_1,UTR1,,\n", "debit"),
    ("pay_1,payment,0,abc,500.00,0,0,2026-12-10,setl_1,UTR1,,\n", "not a valid amount"),
    ("pay_1,payment,0,485.00,500.00,0,0,yesterday,setl_1,UTR1,,\n", "not a date"),
    (",payment,0,485.00,500.00,0,0,2026-12-10,setl_1,UTR1,,\n", "required"),
])
def test_bad_report_rows_are_rejected(row, message):
    result = parse_settlement_report_csv(HEADER + row)
    assert result.events == []
    assert message in result.errors[0] and result.errors[0].startswith("line 2:")


def test_a_payout_that_is_not_positive_is_rejected():
    text = HEADER + (
        "pay_1,payment,0,48.50,50.00,1.50,0,2026-12-10,setl_1,UTR1,,\n"
        "rfnd_1,refund,60.00,0,60.00,0,0,2026-12-10,setl_1,UTR1,,\n"
    )
    assert "zero or less" in parse_settlement_report_csv(text).errors[0]


def test_missing_columns_and_repeated_rows_are_reported():
    assert "Missing column" in parse_settlement_report_csv("entity_id,type\npay_1,payment\n").errors[0]
    twice = GOOD + "pay_1,payment,0,485.00,500.00,15.00,0,2026-12-10,setl_1,UTR1,order_A,ORD-1\n"
    assert "appears twice" in parse_settlement_report_csv(twice).errors[0]


# ---- upload, ledger and settlement records ----------------------------------------

def test_uploaded_report_reaches_the_ledger_and_the_settlement_tables(client, conn):
    assert post_report(client, GOOD).json() == {"new": 1, "duplicate": 0}
    worker.run_until_empty(conn)

    assert account_balance(conn, "Bank") == 72600
    assert account_balance(conn, "Gateway fees") == 2400
    assert account_balance(conn, "Gateway receivable") == -75000
    debit, credit = totals(conn)
    assert debit == credit

    row = conn.execute("SELECT utr, settled_on, net_paise, fees_paise, source FROM settlements").fetchone()
    assert row == ("UTR1", date(2026, 12, 10), 72600, 2400, "settlement_report")
    assert conn.execute("SELECT COUNT(*) FROM settlement_items").fetchone()[0] == 3


def test_uploading_the_same_report_twice_changes_nothing(client, conn):
    post_report(client, GOOD)
    assert post_report(client, GOOD).json() == {"new": 0, "duplicate": 1}
    worker.run_until_empty(conn)
    assert conn.execute("SELECT COUNT(*) FROM settlements").fetchone()[0] == 1
    assert account_balance(conn, "Bank") == 72600


def test_bad_report_uploads_are_rejected_and_save_nothing(client, conn):
    bad = HEADER + "adj_1,adjustment,0,10.00,10.00,0,0,2026-12-10,setl_1,UTR1,,\n"
    assert post_report(client, bad).status_code == 422
    assert post_report(client, GOOD, amounts_in="dollars").status_code == 422
    assert conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 0


def test_a_webhook_and_a_report_for_the_same_settlement_are_posted_only_once(client, conn):
    post_report(client, GOOD)
    worker.run_until_empty(conn)
    add_raw(conn, "razorpay", "evt_webhook", "settlement.processed", {
        "event": "settlement.processed",
        "payload": {"settlement": {"entity": {"id": "setl_1", "amount": 72600, "fees": 2400, "utr": "UTR1"}}}},
        at((12, 11)))
    worker.run_until_empty(conn)
    assert account_balance(conn, "Bank") == 72600
    assert conn.execute("SELECT COUNT(*) FROM ledger_transactions WHERE idempotency_key LIKE 'settlement:%'"
                        ).fetchone()[0] == 1
    assert conn.execute("SELECT status FROM raw_events WHERE external_event_id = 'evt_webhook'"
                        ).fetchone()[0] == "processed"


def test_the_webhook_can_arrive_first_and_the_report_then_adds_the_details(client, conn):
    add_raw(conn, "razorpay", "evt_webhook", "settlement.processed", {
        "event": "settlement.processed",
        "payload": {"settlement": {"entity": {"id": "setl_1", "amount": 72600, "fees": 2400}}}}, at((12, 10)))
    worker.run_until_empty(conn)
    post_report(client, GOOD)
    worker.run_until_empty(conn)
    assert account_balance(conn, "Bank") == 72600
    assert conn.execute("SELECT utr FROM settlements").fetchone()[0] == "UTR1"
    assert conn.execute("SELECT COUNT(*) FROM settlement_items").fetchone()[0] == 3


def test_a_report_that_disagrees_with_the_webhook_is_held_back_for_review(client, conn):
    add_raw(conn, "razorpay", "evt_webhook", "settlement.processed", {
        "event": "settlement.processed",
        "payload": {"settlement": {"entity": {"id": "setl_1", "amount": 70000, "fees": 2400}}}}, at((12, 10)))
    worker.run_until_empty(conn)
    post_report(client, GOOD)
    worker.run_until_empty(conn)
    status, error = conn.execute(
        "SELECT status, last_error FROM raw_events WHERE source = 'settlement_report'").fetchone()
    assert status == "failed" and "already recorded" in error
    assert account_balance(conn, "Bank") == 70000


# ---- reconciliation using the new data --------------------------------------------

def test_demo_with_a_settlement_report_finds_the_expected_problems(conn):
    load_demo(conn, with_report=True)
    run_reconciliation(conn, as_of=DEMO_AS_OF)
    assert open_problems(conn) == EXPECTED_REPORT_PROBLEMS
    debit, credit = totals(conn)
    assert debit == credit


def test_orders_are_matched_through_the_razorpay_order_id_and_the_receipt(conn):
    load_demo(conn, with_report=True)
    run_reconciliation(conn, as_of=DEMO_AS_OF)
    subjects = {s for _, s in open_problems(conn)}
    assert "order:ORD-11" not in subjects   # matched by razorpay_order_id
    assert "order:ORD-12" not in subjects   # matched by the receipt in the settlement report


def test_a_payout_is_matched_by_utr_even_when_the_wording_is_unrecognisable(conn):
    load_demo(conn, with_report=True)
    conn.execute("UPDATE raw_events SET payload = jsonb_set(payload, '{amount_paise}', '147000') "
                 "WHERE external_event_id = 'bank-3'")
    run_reconciliation(conn, as_of=DEMO_AS_OF)
    kinds = {t for t, s in open_problems(conn) if s == "settlement:setl_3"}
    assert kinds == set()


def test_a_report_item_that_differs_from_the_captured_payment_is_flagged(conn):
    load_demo(conn, with_report=True)
    conn.execute("UPDATE payments SET amount_paise = 90000 WHERE external_id = 'pay_11'")
    run_reconciliation(conn, as_of=DEMO_AS_OF)
    assert ("SETTLEMENT_MISMATCH", "settlement:setl_3") in open_problems(conn)
    details = conn.execute(
        "SELECT details FROM mismatches WHERE subject_key = 'settlement:setl_3' AND type = 'SETTLEMENT_MISMATCH'"
    ).fetchone()[0]
    assert "pay_11" in details and "report says" in details


def test_a_utr_match_does_not_also_count_as_a_upi_sale(conn):
    # the credit that carries the settlement UTR must not be reused to pay a UPI order
    load_demo(conn, with_report=True)
    conn.execute(
        "INSERT INTO orders (order_ref, amount_paise, method, ordered_on) VALUES ('ORD-U', 146000, 'upi', '2026-12-12')")
    conn.execute("UPDATE raw_events SET event_type = 'upi.received', payload = jsonb_set(payload, '{event}', '\"upi.received\"') "
                 "WHERE external_event_id = 'bank-3'")
    run_reconciliation(conn, as_of=DEMO_AS_OF)
    assert ("MISSING_PAYMENT", "order:ORD-U") in open_problems(conn)
