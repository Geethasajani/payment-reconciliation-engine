"""A small made-up shop with 10 orders and several deliberate problems.

Used by seed_demo.py (to look at the result) and by the tests (to check it).
"""
from datetime import date, datetime, timezone

from psycopg.types.json import Jsonb

import worker
from adapters import parse_settlement_report_csv

DEMO_AS_OF = date(2026, 12, 20)


def at(month_day, hour=10):
    month, day = month_day
    return datetime(2026, month, day, hour, 0, tzinfo=timezone.utc)


def payment(event_id, pay_id, amount, order, when):
    return ("razorpay", event_id, "payment.captured", {
        "event": "payment.captured",
        "payload": {"payment": {"entity": {"id": pay_id, "amount": amount, "order_id": order}}}}, when)


def refund(event_id, refund_id, pay_id, amount, when):
    return ("razorpay", event_id, "refund.processed", {
        "event": "refund.processed",
        "payload": {"refund": {"entity": {"id": refund_id, "payment_id": pay_id, "amount": amount}}}}, when)


def settlement(event_id, setl_id, net, fees, payment_ids, refund_ids, when):
    return ("razorpay", event_id, "settlement.processed", {
        "event": "settlement.processed",
        "payload": {"settlement": {"entity": {
            "id": setl_id, "amount": net, "fees": fees,
            "payment_ids": payment_ids, "refund_ids": refund_ids}}}}, when)


ORDERS = [
    ("ORD-1", 100000, "razorpay", "2026-12-01"),
    ("ORD-2", 50000, "razorpay", "2026-12-01"),
    ("ORD-3", 75000, "razorpay", "2026-12-02"),
    ("ORD-4", 30000, "razorpay", "2026-12-03"),
    ("ORD-5", 125050, "upi", "2026-12-01"),
    ("ORD-6", 200000, "upi", "2026-12-02"),
    ("ORD-7", 50000, "cash", "2026-12-03"),
    ("ORD-8", 149900, "cod", "2026-12-01"),
    ("ORD-9", 89900, "cod", "2026-12-02"),
    ("ORD-10", 60000, "razorpay", "2026-12-04"),
]

EVENTS = [
    payment("evt_p1", "pay_1", 100000, "ORD-1", at((12, 1))),
    payment("evt_p2", "pay_2", 40000, "ORD-2", at((12, 1), 11)),
    payment("evt_p4a", "pay_4a", 30000, "ORD-4", at((12, 3))),
    payment("evt_p4b", "pay_4b", 30000, "ORD-4", at((12, 3), 11)),
    payment("evt_p10", "pay_10", 60000, "ORD-10", at((12, 4))),
    refund("evt_r1", "rfnd_1", "pay_1", 10000, at((12, 4), 12)),
    settlement("evt_s1", "setl_1", 156800, 3200, ["pay_1", "pay_2", "pay_4a"], ["rfnd_1"], at((12, 5))),
    settlement("evt_s2", "setl_2", 28400, 600, ["pay_4b"], [], at((12, 8))),
    ("cash", "R-1001", "cash.received", {
        "event": "cash.received", "reference": "R-1001", "order_ref": "ORD-7",
        "date": "2026-12-03", "amount_paise": 50000}, at((12, 3), 15)),
    ("bank_csv", "bank-1", "upi.received", {
        "event": "upi.received", "date": "2026-12-01", "reference": "REF001",
        "narration": "UPI/CR/400111/ANITA K/PAYMENT", "amount_paise": 125050}, at((12, 2))),
    ("bank_csv", "bank-2", "bank.gateway_payout", {
        "event": "bank.gateway_payout", "date": "2026-12-06", "reference": "REF003",
        "narration": "NEFT-RAZORPAY SOFTWARE PVT LTD", "amount_paise": 156800}, at((12, 7))),
    ("cod_csv", "UTR9001|AWB1001", "cod.remitted", {
        "event": "cod.remitted", "remittance_ref": "UTR9001", "awb": "AWB1001", "order_ref": "ORD-8",
        "date": "2026-12-05", "cod_amount_paise": 149900, "courier_fee_paise": 6000}, at((12, 6))),
]

EXPECTED_PROBLEMS = {
    ("AMOUNT_MISMATCH", "order:ORD-2"),
    ("MISSING_PAYMENT", "order:ORD-3"),
    ("DUPLICATE_PAYMENT", "order:ORD-4"),
    ("MISSING_PAYMENT", "order:ORD-6"),
    ("COD_NOT_REMITTED", "order:ORD-9"),
    ("UNSETTLED_PAYMENT", "payment:pay_10"),
    ("SETTLEMENT_MISMATCH", "settlement:setl_2"),
    ("PAYOUT_NOT_IN_BANK", "settlement:setl_2"),
}


# A second batch, delivered as a Razorpay settlement report (CSV) instead of a webhook.
REPORT_ORDERS = [
    ("ORD-11", 100000, "razorpay", "2026-12-09", "order_RZP11"),
    ("ORD-12", 50000, "razorpay", "2026-12-09", None),
]

REPORT_CSV = """entity_id,type,debit,credit,amount,fee,tax,settled_at,settlement_id,settlement_utr,order_id,order_receipt
pay_11,payment,0,980.00,1000.00,20.00,0,2026-12-12,setl_3,UTR77001,order_RZP11,
pay_12,payment,0,490.00,500.00,10.00,0,2026-12-12,setl_3,UTR77001,order_RZP12,ORD-12
"""

REPORT_EVENTS = [
    payment("evt_p11", "pay_11", 100000, "order_RZP11", at((12, 9))),
    payment("evt_p12", "pay_12", 50000, "order_RZP12", at((12, 9), 11)),
    ("bank_csv", "bank-3", "bank.unclassified", {
        "event": "bank.unclassified", "date": "2026-12-13", "reference": "REF0099",
        "narration": "IMPS/UTR77001/PAYOUT", "amount_paise": 146000}, at((12, 13))),
]

EXPECTED_REPORT_PROBLEMS = EXPECTED_PROBLEMS | {("PAYOUT_AMOUNT_MISMATCH", "settlement:setl_3")}


def load_demo(conn, with_report=False):
    """Empties the project's tables, then loads the demo shop and posts it to the ledger."""
    conn.execute(
        "TRUNCATE settlement_items, settlements, mismatches, orders, dead_letters, raw_events, payments, "
        "ledger_entries, ledger_transactions RESTART IDENTITY CASCADE"
    )
    for ref, amount, method, day in ORDERS:
        conn.execute(
            "INSERT INTO orders (order_ref, amount_paise, method, ordered_on) VALUES (%s, %s, %s, %s)",
            (ref, amount, method, day),
        )
    events = list(EVENTS)
    if with_report:
        for ref, amount, method, day, rzp in REPORT_ORDERS:
            conn.execute(
                "INSERT INTO orders (order_ref, amount_paise, method, ordered_on, razorpay_order_id) "
                "VALUES (%s, %s, %s, %s, %s)",
                (ref, amount, method, day, rzp),
            )
        events += REPORT_EVENTS
        for event_id, event_type, payload in parse_settlement_report_csv(REPORT_CSV).events:
            events.append(("settlement_report", event_id, event_type, payload, at((12, 12))))
    for source, event_id, event_type, payload, when in events:
        conn.execute(
            "INSERT INTO raw_events (source, external_event_id, event_type, payload, received_at) "
            "VALUES (%s, %s, %s, %s, %s)",
            (source, event_id, event_type, Jsonb(payload), when),
        )
    worker.run_until_empty(conn)
    for source, event_id, event_type, payload, when in events:
        if event_type == "payment.captured":
            pay_id = payload["payload"]["payment"]["entity"]["id"]
            conn.execute("UPDATE payments SET created_at = %s WHERE external_id = %s", (when, pay_id))
