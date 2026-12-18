import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from ledger import connect

TYPES = [
    "MISSING_PAYMENT", "COD_NOT_REMITTED", "AMOUNT_MISMATCH", "DUPLICATE_PAYMENT",
    "UNSETTLED_PAYMENT", "SETTLEMENT_MISMATCH", "PAYOUT_NOT_IN_BANK",
]


def rs(paise):
    return f"Rs {paise / 100:,.2f}"


@dataclass
class Order:
    ref: str
    amount: int
    method: str
    day: date


@dataclass
class Payment:
    external_id: str
    order_ref: str | None
    amount: int
    day: date


@dataclass
class Refund:
    external_id: str
    amount: int


@dataclass
class Settlement:
    external_id: str
    net: int
    fees: int
    day: date
    payment_ids: list | None
    refund_ids: list


@dataclass
class Credit:
    amount: int
    day: date


@dataclass
class Finding:
    type: str
    subject: str
    order_ref: str | None
    expected: int | None
    actual: int | None
    details: str


@dataclass
class Data:
    orders: list = field(default_factory=list)
    payments: list = field(default_factory=list)
    payments_by_id: dict = field(default_factory=dict)
    payments_by_order: dict = field(default_factory=lambda: defaultdict(list))
    refunds: dict = field(default_factory=dict)
    settlements: list = field(default_factory=list)
    cash_by_order: dict = field(default_factory=lambda: defaultdict(list))
    cod_by_order: dict = field(default_factory=lambda: defaultdict(list))
    upi_credits: list = field(default_factory=list)
    gateway_payouts: list = field(default_factory=list)


def load_data(conn):
    d = Data()
    for ref, amount, method, day in conn.execute(
        "SELECT order_ref, amount_paise, method, ordered_on FROM orders ORDER BY ordered_on, order_ref"
    ):
        d.orders.append(Order(ref, amount, method, day))

    for external_id, order_ref, amount, created in conn.execute(
        "SELECT external_id, order_ref, amount_paise, created_at FROM payments ORDER BY id"
    ):
        p = Payment(external_id, order_ref, amount, created.date())
        d.payments.append(p)
        d.payments_by_id[external_id] = p
        if order_ref:
            d.payments_by_order[order_ref].append(p)

    rows = conn.execute(
        "SELECT event_type, payload, received_at FROM raw_events WHERE status = 'processed' ORDER BY id"
    ).fetchall()
    for event_type, payload, received_at in rows:
        if event_type == "refund.processed":
            e = payload["payload"]["refund"]["entity"]
            d.refunds[e["id"]] = Refund(e["id"], e["amount"])
        elif event_type == "settlement.processed":
            e = payload["payload"]["settlement"]["entity"]
            d.settlements.append(Settlement(
                e["id"], e["amount"], e.get("fees", 0), received_at.date(),
                e.get("payment_ids"), e.get("refund_ids") or []))
        elif event_type == "cash.received" and payload.get("order_ref"):
            d.cash_by_order[payload["order_ref"]].append(payload["amount_paise"])
        elif event_type == "cod.remitted" and payload.get("order_ref"):
            d.cod_by_order[payload["order_ref"]].append(payload["cod_amount_paise"])
        elif event_type == "upi.received":
            d.upi_credits.append(Credit(payload["amount_paise"], date.fromisoformat(payload["date"])))
        elif event_type == "bank.gateway_payout":
            d.gateway_payouts.append(Credit(payload["amount_paise"], date.fromisoformat(payload["date"])))

    d.upi_credits.sort(key=lambda c: c.day)
    d.gateway_payouts.sort(key=lambda c: c.day)
    d.settlements.sort(key=lambda s: s.day)
    return d


def check_orders(d, as_of, grace_days, cod_days, upi_window_days):
    findings = []
    used_upi = set()
    for o in d.orders:
        if o.method == "razorpay":
            paid = [p.amount for p in d.payments_by_order.get(o.ref, [])]
        elif o.method == "cash":
            paid = list(d.cash_by_order.get(o.ref, []))
        elif o.method == "cod":
            paid = list(d.cod_by_order.get(o.ref, []))
        else:
            paid = []
            for i, credit in enumerate(d.upi_credits):
                if i in used_upi or credit.amount != o.amount:
                    continue
                if 0 <= (credit.day - o.day).days <= upi_window_days:
                    used_upi.add(i)
                    paid = [credit.amount]
                    break

        age = (as_of - o.day).days
        if not paid:
            limit = cod_days if o.method == "cod" else grace_days
            if age >= limit:
                kind = "COD_NOT_REMITTED" if o.method == "cod" else "MISSING_PAYMENT"
                findings.append(Finding(
                    kind, f"order:{o.ref}", o.ref, o.amount, 0,
                    f"No {o.method} payment found {age} days after the order"))
            continue

        total = sum(paid)
        if total != o.amount:
            if len(paid) > 1 and total > o.amount:
                findings.append(Finding(
                    "DUPLICATE_PAYMENT", f"order:{o.ref}", o.ref, o.amount, total,
                    f"{len(paid)} payments received, {rs(total)} in total for a {rs(o.amount)} order"))
            else:
                findings.append(Finding(
                    "AMOUNT_MISMATCH", f"order:{o.ref}", o.ref, o.amount, total,
                    f"Order is {rs(o.amount)} but {rs(total)} was received"))
    return findings


def check_unsettled_payments(d, as_of, settle_days):
    settled = {pid for s in d.settlements for pid in (s.payment_ids or [])}
    findings = []
    for p in d.payments:
        age = (as_of - p.day).days
        if age >= settle_days and p.external_id not in settled:
            findings.append(Finding(
                "UNSETTLED_PAYMENT", f"payment:{p.external_id}", p.order_ref, p.amount, 0,
                f"Payment {p.external_id} is in no settlement {age} days after it was captured"))
    return findings


def check_settlements(d):
    findings = []
    for s in d.settlements:
        if s.payment_ids is None:
            continue
        expected = 0
        unknown = []
        for pid in s.payment_ids:
            p = d.payments_by_id.get(pid)
            if p is None:
                unknown.append(pid)
            else:
                expected += p.amount
        for rid in s.refund_ids:
            r = d.refunds.get(rid)
            if r is None:
                unknown.append(rid)
            else:
                expected -= r.amount
        actual = s.net + s.fees
        if expected != actual or unknown:
            note = f"Settlement {s.external_id} covers {rs(expected)} of payments less refunds but pays out {rs(actual)} including fees"
            if unknown:
                note += f"; unknown ids: {', '.join(unknown)}"
            findings.append(Finding("SETTLEMENT_MISMATCH", f"settlement:{s.external_id}", None, expected, actual, note))
    return findings


def check_bank_payouts(d, as_of, bank_window_days):
    findings = []
    used = set()
    for s in d.settlements:
        match = None
        for i, b in enumerate(d.gateway_payouts):
            if i in used or b.amount != s.net:
                continue
            if -1 <= (b.day - s.day).days <= bank_window_days:
                match = i
                break
        if match is not None:
            used.add(match)
            continue
        age = (as_of - s.day).days
        if age >= bank_window_days:
            findings.append(Finding(
                "PAYOUT_NOT_IN_BANK", f"settlement:{s.external_id}", None, s.net, 0,
                f"Settlement {s.external_id} of {rs(s.net)} is not in the bank statement {age} days later"))
    return findings


def save_findings(conn, findings):
    new = 0
    for f in findings:
        row = conn.execute(
            """
            INSERT INTO mismatches (type, subject_key, order_ref, expected_paise, actual_paise, details)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (type, subject_key) DO UPDATE SET
                order_ref = EXCLUDED.order_ref,
                expected_paise = EXCLUDED.expected_paise,
                actual_paise = EXCLUDED.actual_paise,
                details = EXCLUDED.details,
                last_seen_at = now(),
                status = CASE WHEN mismatches.status = 'resolved' THEN 'open' ELSE mismatches.status END,
                resolved_at = CASE WHEN mismatches.status = 'resolved' THEN NULL ELSE mismatches.resolved_at END
            RETURNING (xmax = 0)
            """,
            (f.type, f.subject, f.order_ref, f.expected, f.actual, f.details),
        ).fetchone()
        if row[0]:
            new += 1
    resolved = conn.execute(
        """
        UPDATE mismatches SET status = 'resolved', resolved_at = now()
        WHERE status = 'open' AND last_seen_at < now()
        RETURNING id
        """
    ).fetchall()
    return new, len(resolved)


def run_reconciliation(conn, as_of=None, grace_days=3, cod_days=14, settle_days=3,
                       bank_window_days=5, upi_window_days=7):
    as_of = as_of or date.today()
    with conn.transaction():
        d = load_data(conn)
        findings = []
        findings += check_orders(d, as_of, grace_days, cod_days, upi_window_days)
        findings += check_unsettled_payments(d, as_of, settle_days)
        findings += check_settlements(d)
        findings += check_bank_payouts(d, as_of, bank_window_days)
        new, resolved = save_findings(conn, findings)
        by_type = {t: 0 for t in TYPES}
        for t, n in conn.execute("SELECT type, COUNT(*) FROM mismatches WHERE status = 'open' GROUP BY type"):
            by_type[t] = n
    return {
        "as_of": as_of.isoformat(),
        "total_open": sum(by_type.values()),
        "open_by_type": {t: n for t, n in by_type.items() if n},
        "new_this_run": new,
        "resolved_this_run": resolved,
    }


def print_report(conn, summary):
    print(f"\nReconciliation as of {summary['as_of']}")
    print(f"{summary['total_open']} open problem(s)  |  new this run: {summary['new_this_run']}  |  resolved this run: {summary['resolved_this_run']}")
    current = None
    for t, subject, expected, actual, details in conn.execute(
        """
        SELECT type, subject_key, expected_paise, actual_paise, details
        FROM mismatches WHERE status = 'open' ORDER BY type, id
        """
    ):
        if t != current:
            print(f"\n{t}")
            current = t
        exp = rs(expected) if expected is not None else "-"
        act = rs(actual) if actual is not None else "-"
        print(f"  {subject:22} expected {exp:>12}  found {act:>12}")
        print(f"      {details}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--as-of", help="pretend today is this date (YYYY-MM-DD)")
    args = parser.parse_args()
    as_of = date.fromisoformat(args.as_of) if args.as_of else None
    conn = connect()
    summary = run_reconciliation(conn, as_of=as_of)
    print_report(conn, summary)


if __name__ == "__main__":
    main()
