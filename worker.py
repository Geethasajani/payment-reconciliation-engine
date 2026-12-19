import argparse
import time
from datetime import date

from ledger import connect, post_transaction, account_balance

MAX_ATTEMPTS = 5
BACKOFF_SECONDS = [1, 5, 30, 120, 600]
MAX_WAITS = 20
WAIT_SECONDS = 5

CLAIM_NEXT = """
    SELECT id, source, external_event_id, event_type, payload, attempts, received_at
    FROM raw_events
    WHERE status IN ('received', 'failed', 'waiting')
      AND next_attempt_at <= now()
    ORDER BY id
    LIMIT 1
    FOR UPDATE SKIP LOCKED
"""


class WaitingForParent(Exception):
    pass


def positive_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive whole number of paise, got {value!r}")
    return value


def on_payment_captured(conn, key, payload, received_at):
    payment = payload["payload"]["payment"]["entity"]
    amount = positive_int(payment["amount"], "amount")
    conn.execute(
        """
        INSERT INTO payments (external_id, order_ref, amount_paise)
        VALUES (%s, %s, %s)
        ON CONFLICT (external_id) DO NOTHING
        """,
        (payment["id"], payment.get("order_id"), amount),
    )
    post_transaction(
        conn, key, f"Payment {payment['id']}",
        [("Gateway receivable", amount, 0), ("Sales revenue", 0, amount)],
    )


def on_refund_processed(conn, key, payload, received_at):
    refund = payload["payload"]["refund"]["entity"]
    amount = positive_int(refund["amount"], "amount")
    payment_id = refund["payment_id"]
    known = conn.execute(
        "SELECT 1 FROM payments WHERE external_id = %s", (payment_id,)
    ).fetchone()
    if known is None:
        raise WaitingForParent(payment_id)
    post_transaction(
        conn, key, f"Refund {refund['id']} for {payment_id}",
        [("Refunds", amount, 0), ("Gateway receivable", 0, amount)],
    )


def settlement_date(entity, received_at):
    settled_on = entity.get("settled_on")
    return date.fromisoformat(settled_on) if settled_on else received_at.date()


def on_settlement_processed(conn, key, payload, received_at):
    entity = payload["payload"]["settlement"]["entity"]
    settlement_id = entity["id"]
    net = positive_int(entity["amount"], "amount")
    fees = entity.get("fees", 0)
    if isinstance(fees, bool) or not isinstance(fees, int) or fees < 0:
        raise ValueError(f"fees must be zero or more whole paise, got {fees!r}")
    utr = entity.get("utr")

    first = conn.execute(
        """
        INSERT INTO settlements (settlement_id, utr, settled_on, net_paise, fees_paise, source)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (settlement_id) DO NOTHING
        RETURNING id
        """,
        (settlement_id, utr, settlement_date(entity, received_at), net, fees, payload.get("event_source", "webhook")),
    ).fetchone()

    if first is not None:
        entries = [("Bank", net, 0)]
        if fees:
            entries.append(("Gateway fees", fees, 0))
        entries.append(("Gateway receivable", 0, net + fees))
        post_transaction(conn, f"settlement:{settlement_id}", f"Settlement {settlement_id}", entries)
    else:
        recorded_net, recorded_fees = conn.execute(
            "SELECT net_paise, fees_paise FROM settlements WHERE settlement_id = %s", (settlement_id,)
        ).fetchone()
        if (recorded_net, recorded_fees) != (net, fees):
            raise ValueError(
                f"Settlement {settlement_id} was already recorded as net {recorded_net} / fees {recorded_fees}, "
                f"but this event says net {net} / fees {fees}"
            )
        if utr:
            conn.execute(
                "UPDATE settlements SET utr = COALESCE(utr, %s) WHERE settlement_id = %s", (utr, settlement_id)
            )

    for item in entity.get("items") or []:
        if item["kind"] not in ("payment", "refund"):
            raise ValueError(f"Unsupported settlement item kind {item['kind']!r}")
        conn.execute(
            """
            INSERT INTO settlement_items
                (settlement_id, entity_id, kind, amount_paise, credit_paise, debit_paise, order_ref, order_receipt)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (settlement_id, entity_id) DO NOTHING
            """,
            (settlement_id, item["entity_id"], item["kind"], item["amount_paise"],
             item.get("credit_paise", 0), item.get("debit_paise", 0),
             item.get("order_ref"), item.get("order_receipt")),
        )


def on_cash_received(conn, key, payload, received_at):
    amount = positive_int(payload["amount_paise"], "amount_paise")
    post_transaction(
        conn, key, f"Cash sale {payload['reference']}",
        [("Cash", amount, 0), ("Sales revenue", 0, amount)],
    )


def on_upi_received(conn, key, payload, received_at):
    amount = positive_int(payload["amount_paise"], "amount_paise")
    post_transaction(
        conn, key, f"UPI payment {payload['reference']}",
        [("Bank", amount, 0), ("Sales revenue", 0, amount)],
    )


def on_cod_remitted(conn, key, payload, received_at):
    gross = positive_int(payload["cod_amount_paise"], "cod_amount_paise")
    fee = payload.get("courier_fee_paise", 0)
    if isinstance(fee, bool) or not isinstance(fee, int) or fee < 0 or fee > gross:
        raise ValueError(f"courier_fee_paise must be between 0 and the COD amount, got {fee!r}")
    net = gross - fee
    entries = []
    if net:
        entries.append(("Bank", net, 0))
    if fee:
        entries.append(("Courier fees", fee, 0))
    entries.append(("Sales revenue", 0, gross))
    post_transaction(conn, key, f"COD remittance {payload['awb']}", entries)


def record_only(conn, key, payload, received_at):
    """Kept as evidence for the reconciliation job. Posts nothing to the ledger."""
    return None


HANDLERS = {
    "payment.captured": on_payment_captured,
    "refund.processed": on_refund_processed,
    "settlement.processed": on_settlement_processed,
    "cash.received": on_cash_received,
    "upi.received": on_upi_received,
    "cod.remitted": on_cod_remitted,
    "bank.gateway_payout": record_only,
    "bank.unclassified": record_only,
}


def mark_dead(conn, raw_id, attempts, error):
    conn.execute(
        "UPDATE raw_events SET status = 'dead', attempts = %s, last_error = %s WHERE id = %s",
        (attempts, error, raw_id),
    )
    conn.execute(
        """
        INSERT INTO dead_letters (raw_event_id, error) VALUES (%s, %s)
        ON CONFLICT (raw_event_id) DO NOTHING
        """,
        (raw_id, error),
    )


def process_one(conn):
    """Claim and process one event. Returns False if nothing was ready."""
    with conn.transaction():
        row = conn.execute(CLAIM_NEXT).fetchone()
        if row is None:
            return False

        raw_id, source, external_id, event_type, payload, attempts, received_at = row
        key = f"{source}:{external_id}"
        attempts += 1

        try:
            with conn.transaction():
                handler = HANDLERS.get(event_type)
                if handler is not None:
                    handler(conn, key, payload, received_at)
        except WaitingForParent as e:
            if attempts >= MAX_WAITS:
                mark_dead(conn, raw_id, attempts, f"Parent never arrived: {e}")
            else:
                conn.execute(
                    """
                    UPDATE raw_events
                    SET status = 'waiting', attempts = %s, last_error = %s,
                        next_attempt_at = now() + (%s::int * interval '1 second')
                    WHERE id = %s
                    """,
                    (attempts, f"Waiting for payment {e}", WAIT_SECONDS, raw_id),
                )
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            if attempts >= MAX_ATTEMPTS:
                mark_dead(conn, raw_id, attempts, error)
            else:
                delay = BACKOFF_SECONDS[min(attempts - 1, len(BACKOFF_SECONDS) - 1)]
                conn.execute(
                    """
                    UPDATE raw_events
                    SET status = 'failed', attempts = %s, last_error = %s,
                        next_attempt_at = now() + (%s::int * interval '1 second')
                    WHERE id = %s
                    """,
                    (attempts, error, delay, raw_id),
                )
        else:
            conn.execute(
                "UPDATE raw_events SET status = 'processed', attempts = %s, last_error = NULL WHERE id = %s",
                (attempts, raw_id),
            )
    return True


def run_until_empty(conn):
    count = 0
    while process_one(conn):
        count += 1
    return count


def print_summary(conn):
    print("\nraw_events by status:")
    for status, n in conn.execute(
        "SELECT status, COUNT(*) FROM raw_events GROUP BY status ORDER BY status"
    ):
        print(f"  {status:10} {n}")
    print("\nLedger balances (debit minus credit, in INR):")
    for (name,) in conn.execute("SELECT name FROM ledger_accounts ORDER BY id").fetchall():
        print(f"  {name:20} {account_balance(conn, name) / 100:>12,.2f}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="process everything ready, then exit")
    args = parser.parse_args()

    conn = connect()
    if args.once:
        n = run_until_empty(conn)
        print(f"Processed {n} event(s).")
        print_summary(conn)
        return

    print("Worker started. Press Ctrl+C to stop.")
    while True:
        if not process_one(conn):
            time.sleep(1)


if __name__ == "__main__":
    main()
