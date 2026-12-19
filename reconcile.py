import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from ledger import connect

TYPES = [
    "MISSING_PAYMENT", "COD_NOT_REMITTED", "AMOUNT_MISMATCH", "DUPLICATE_PAYMENT",
    "UNSETTLED_PAYMENT", "SETTLEMENT_MISMATCH", "PAYOUT_NOT_IN_BANK", "PAYOUT_AMOUNT_MISMATCH",
]


def rs(paise):
    return f"Rs {paise / 100:,.2f}"


@dataclass
class Order:
    ref: str
    amount: int
    method: str
    day: date
    razorpay_order_id: str | None = None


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
    utr: str | None
    payment_ids: list | None
    refund_ids: list
    item_amounts: dict = field(default_factory=dict)


@dataclass
class Credit:
    amount: int
    day: date
    kind: str = ""
    reference: str = ""
    narration: str = ""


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
    payments_by_receipt: dict = field(default_factory=lambda: defaultdict(list))
    bank_credits: list = field(default_factory=list)
    upi_credits: list = field(default_factory=list)
    gateway_payouts: list = field(default_factory=list)


def load_data(conn):
    d = Data()
    for ref, amount, method, day, rzp in conn.execute(
        "SELECT order_ref, amount_paise, method, ordered_on, razorpay_order_id "
        "FROM orders ORDER BY ordered_on, order_ref"
    ):
        d.orders.append(Order(ref, amount, method, day, rzp))

    for external_id, order_ref, amount, created in conn.execute(
        "SELECT external_id, order_ref, amount_paise, created_at FROM payments ORDER BY id"
    ):
        p = Payment(external_id, order_ref, amount, created.date())
        d.payments.append(p)
        d.payments_by_id[external_id] = p
        if order_ref:
            d.payments_by_order[order_ref].append(p)

    webhook_lists = {}
    rows = conn.execute(
        "SELECT event_type, payload, received_at FROM raw_events WHERE status = 'processed' ORDER BY id"
    ).fetchall()
    for event_type, payload, received_at in rows:
        if event_type == "refund.processed":
            e = payload["payload"]["refund"]["entity"]
            d.refunds[e["id"]] = Refund(e["id"], e["amount"])
        elif event_type == "settlement.processed":
            e = payload["payload"]["settlement"]["entity"]
            webhook_lists.setdefault(e["id"], (e.get("payment_ids"), e.get("refund_ids") or []))
        elif event_type == "cash.received" and payload.get("order_ref"):
            d.cash_by_order[payload["order_ref"]].append(payload["amount_paise"])
        elif event_type == "cod.remitted" and payload.get("order_ref"):
            d.cod_by_order[payload["order_ref"]].append(payload["cod_amount_paise"])
        elif event_type in ("upi.received", "bank.gateway_payout", "bank.unclassified"):
            d.bank_credits.append(Credit(
                payload["amount_paise"], date.fromisoformat(payload["date"]), event_type,
                payload.get("reference") or "", payload.get("narration") or ""))

    d.bank_credits.sort(key=lambda c: c.day)
    d.upi_credits = [c for c in d.bank_credits if c.kind == "upi.received"]
    d.gateway_payouts = [c for c in d.bank_credits if c.kind == "bank.gateway_payout"]

    items_by_settlement = defaultdict(list)
    for settlement_id, entity_id, kind, amount, receipt in conn.execute(
        "SELECT settlement_id, entity_id, kind, amount_paise, order_receipt FROM settlement_items ORDER BY id"
    ):
        items_by_settlement[settlement_id].append((entity_id, kind, amount))
        if kind == "payment" and receipt and entity_id in d.payments_by_id:
            d.payments_by_receipt[receipt].append(d.payments_by_id[entity_id])

    for settlement_id, utr, settled_on, net, fees in conn.execute(
        "SELECT settlement_id, utr, settled_on, net_paise, fees_paise FROM settlements ORDER BY settled_on, id"
    ):
        items = items_by_settlement.get(settlement_id, [])
        if items:
            payment_ids = [i[0] for i in items if i[1] == "payment"]
            refund_ids = [i[0] for i in items if i[1] == "refund"]
            item_amounts = {i[0]: i[2] for i in items}
        else:
            payment_ids, refund_ids = webhook_lists.get(settlement_id, (None, []))
            item_amounts = {}
        d.settlements.append(Settlement(
            settlement_id, net, fees, settled_on, utr, payment_ids, refund_ids, item_amounts))
    return d


def check_orders(d, as_of, grace_days, cod_days, upi_window_days, claimed=frozenset()):
    findings = []
    used_upi = set()
    for o in d.orders:
        if o.method == "razorpay":
            candidates = {}
            for key in (o.ref, o.razorpay_order_id):
                for p in d.payments_by_order.get(key, []) if key else []:
                    candidates[p.external_id] = p
            for p in d.payments_by_receipt.get(o.ref, []):
                candidates[p.external_id] = p
            paid = [p.amount for p in candidates.values()]
        elif o.method == "cash":
            paid = list(d.cash_by_order.get(o.ref, []))
        elif o.method == "cod":
            paid = list(d.cod_by_order.get(o.ref, []))
        else:
            paid = []
            for i, credit in enumerate(d.upi_credits):
                if i in used_upi or id(credit) in claimed or credit.amount != o.amount:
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
        differing = []
        for pid in s.payment_ids:
            p = d.payments_by_id.get(pid)
            if p is not None and pid in s.item_amounts and s.item_amounts[pid] != p.amount:
                differing.append(f"{pid} captured {rs(p.amount)} but the report says {rs(s.item_amounts[pid])}")
        actual = s.net + s.fees
        if expected != actual or unknown or differing:
            note = f"Settlement {s.external_id} covers {rs(expected)} of payments less refunds but pays out {rs(actual)} including fees"
            if unknown:
                note += f"; unknown ids: {', '.join(unknown)}"
            if differing:
                note += f"; {'; '.join(differing)}"
            findings.append(Finding("SETTLEMENT_MISMATCH", f"settlement:{s.external_id}", None, expected, actual, note))
    return findings


def match_payouts(d, as_of, bank_window_days):
    """Match each settlement to a bank credit. Returns (findings, claimed bank credits)."""
    findings = []
    claimed = set()

    def claim(settlement, credit):
        claimed.add(id(credit))
        if credit.amount != settlement.net:
            findings.append(Finding(
                "PAYOUT_AMOUNT_MISMATCH", f"settlement:{settlement.external_id}", None, settlement.net, credit.amount,
                f"Bank credit {credit.reference or credit.narration} for settlement {settlement.external_id} "
                f"is {rs(credit.amount)}, expected {rs(settlement.net)}"))

    leftovers = []
    for s in d.settlements:
        match = None
        if s.utr:
            needle = s.utr.lower()
            for c in d.bank_credits:
                if id(c) not in claimed and (needle in c.reference.lower() or needle in c.narration.lower()):
                    match = c
                    break
        if match is not None:
            claim(s, match)
        else:
            leftovers.append(s)

    for s in leftovers:
        match = None
        for c in d.gateway_payouts:
            if id(c) in claimed or c.amount != s.net:
                continue
            if -1 <= (c.day - s.day).days <= bank_window_days:
                match = c
                break
        if match is not None:
            claimed.add(id(match))
            continue
        age = (as_of - s.day).days
        if age >= bank_window_days:
            findings.append(Finding(
                "PAYOUT_NOT_IN_BANK", f"settlement:{s.external_id}", None, s.net, 0,
                f"Settlement {s.external_id} of {rs(s.net)} is not in the bank statement {age} days later"))
    return findings, claimed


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
        payout_findings, claimed = match_payouts(d, as_of, bank_window_days)
        findings = []
        findings += check_orders(d, as_of, grace_days, cod_days, upi_window_days, claimed)
        findings += check_unsettled_payments(d, as_of, settle_days)
        findings += check_settlements(d)
        findings += payout_findings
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
