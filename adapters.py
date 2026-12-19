import csv
import hashlib
import io
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

BANK_COLUMNS = ["date", "narration", "reference", "debit", "credit"]
ORDER_COLUMNS = ["order_ref", "amount", "method", "date"]
ORDER_METHODS = {"razorpay", "upi", "cash", "cod"}
COD_COLUMNS = ["remittance_ref", "awb", "order_ref", "cod_amount", "courier_fee", "remittance_date"]


class RowError(ValueError):
    pass


@dataclass
class ParseResult:
    events: list = field(default_factory=list)   # (external_event_id, event_type, payload)
    errors: list = field(default_factory=list)   # human-readable messages with line numbers
    debits_skipped: int = 0


def to_paise(text):
    """'1,250.50' -> 125050. Uses Decimal, never float. Empty means zero is handled by callers."""
    cleaned = (text or "").replace(",", "").strip()
    if cleaned == "":
        raise RowError("amount is empty")
    try:
        value = Decimal(cleaned)
        if not value.is_finite():
            raise RowError(f"'{text}' is not a valid amount")
        if value < 0:
            raise RowError(f"'{text}' is negative")
        if value != value.quantize(Decimal("0.01")):
            raise RowError(f"'{text}' has more than 2 decimal places")
    except InvalidOperation:
        raise RowError(f"'{text}' is not a valid amount")
    return int(value * 100)


def optional_paise(text):
    return 0 if (text or "").strip() == "" else to_paise(text)


def parse_date(text):
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    raise RowError(f"'{text}' is not a date (use YYYY-MM-DD or DD/MM/YYYY)")


def read_rows(text, required):
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise ValueError("The file is empty")
    reader.fieldnames = [h.strip().lower() for h in reader.fieldnames]
    missing = [c for c in required if c not in reader.fieldnames]
    if missing:
        raise ValueError(f"Missing column(s): {', '.join(missing)}")
    return reader


def cell(row, name):
    return (row.get(name) or "").strip()


def classify_bank_credit(narration):
    """Rules depend on the bank's wording. Adjust these for your own statements."""
    upper = narration.upper()
    if "RAZORPAY" in upper:
        return "bank.gateway_payout"
    if upper.startswith("UPI"):
        return "upi.received"
    return "bank.unclassified"


def parse_bank_csv(text):
    result = ParseResult()
    try:
        reader = read_rows(text, BANK_COLUMNS)
    except ValueError as e:
        result.errors.append(str(e))
        return result

    seen = {}
    for row in reader:
        line = reader.line_num
        try:
            date = parse_date(cell(row, "date"))
            debit = optional_paise(cell(row, "debit"))
            credit = optional_paise(cell(row, "credit"))
            if debit and credit:
                raise RowError("a row cannot have both a debit and a credit")
            if not debit and not credit:
                raise RowError("a row needs a debit or a credit amount")
        except RowError as e:
            result.errors.append(f"line {line}: {e}")
            continue

        if debit:
            result.debits_skipped += 1
            continue

        narration = cell(row, "narration")
        reference = cell(row, "reference")
        fingerprint = hashlib.sha256(
            "|".join([date, reference, narration, str(credit)]).encode()
        ).hexdigest()[:20]
        seen[fingerprint] = seen.get(fingerprint, 0) + 1
        event_id = f"{fingerprint}#{seen[fingerprint]}"

        event_type = classify_bank_credit(narration)
        result.events.append((event_id, event_type, {
            "event": event_type, "date": date, "reference": reference,
            "narration": narration, "amount_paise": credit,
        }))
    return result


def parse_cod_csv(text):
    result = ParseResult()
    try:
        reader = read_rows(text, COD_COLUMNS)
    except ValueError as e:
        result.errors.append(str(e))
        return result

    seen = set()
    for row in reader:
        line = reader.line_num
        try:
            remittance_ref = cell(row, "remittance_ref")
            awb = cell(row, "awb")
            if not remittance_ref or not awb:
                raise RowError("remittance_ref and awb are required")
            gross = to_paise(cell(row, "cod_amount"))
            if gross <= 0:
                raise RowError("cod_amount must be more than zero")
            fee = optional_paise(cell(row, "courier_fee"))
            if fee > gross:
                raise RowError("courier_fee is larger than cod_amount")
            date = parse_date(cell(row, "remittance_date"))
        except RowError as e:
            result.errors.append(f"line {line}: {e}")
            continue

        event_id = f"{remittance_ref}|{awb}"
        if event_id in seen:
            result.errors.append(f"line {line}: AWB {awb} appears twice under {remittance_ref}")
            continue
        seen.add(event_id)

        result.events.append((event_id, "cod.remitted", {
            "event": "cod.remitted", "remittance_ref": remittance_ref, "awb": awb,
            "order_ref": cell(row, "order_ref"), "date": date,
            "cod_amount_paise": gross, "courier_fee_paise": fee,
        }))
    return result


def parse_orders_csv(text):
    """Events here are plain tuples: (order_ref, amount_paise, method, iso_date, razorpay_order_id or None)."""
    result = ParseResult()
    try:
        reader = read_rows(text, ORDER_COLUMNS)
    except ValueError as e:
        result.errors.append(str(e))
        return result

    seen = set()
    for row in reader:
        line = reader.line_num
        try:
            ref = cell(row, "order_ref")
            if not ref:
                raise RowError("order_ref is required")
            amount = to_paise(cell(row, "amount"))
            if amount <= 0:
                raise RowError("amount must be more than zero")
            method = cell(row, "method").lower()
            if method not in ORDER_METHODS:
                raise RowError(f"method must be one of: {', '.join(sorted(ORDER_METHODS))}")
            day = parse_date(cell(row, "date"))
        except RowError as e:
            result.errors.append(f"line {line}: {e}")
            continue
        if ref in seen:
            result.errors.append(f"line {line}: order {ref} appears twice in the file")
            continue
        seen.add(ref)
        rzp = cell(row, "razorpay_order_id") or None
        result.events.append((ref, amount, method, day, rzp))
    return result


SETTLEMENT_COLUMNS = ["entity_id", "type", "debit", "credit", "amount", "settlement_id", "settled_at"]


def parse_settled_date(text):
    """Accepts a Unix timestamp (as in Razorpay's API) or a date / date-time written out."""
    text = (text or "").strip()
    if text.isdigit() and len(text) >= 9:
        ist = timezone(timedelta(hours=5, minutes=30))
        return datetime.fromtimestamp(int(text), tz=ist).date().isoformat()
    return parse_date(text.replace("T", " ").split(" ")[0])


def parse_settlement_report_csv(text, amounts_in="rupees"):
    """Turns a Razorpay settlement reconciliation report into one settlement event per settlement.

    Amounts are rupees (like a downloaded spreadsheet) or paise (like the API).
    Only payment and refund rows are supported; any other row type is reported as an error.
    """
    result = ParseResult()
    try:
        reader = read_rows(text, SETTLEMENT_COLUMNS)
    except ValueError as e:
        result.errors.append(str(e))
        return result

    def money(value):
        if amounts_in == "paise":
            cleaned = (value or "").strip()
            if cleaned == "":
                return 0
            if not cleaned.isdigit():
                raise RowError(f"'{value}' is not a whole number of paise")
            return int(cleaned)
        return optional_paise(value)

    groups = {}
    seen = set()
    for row in reader:
        line = reader.line_num
        try:
            settlement_id = cell(row, "settlement_id")
            entity_id = cell(row, "entity_id")
            kind = cell(row, "type").lower()
            if not settlement_id or not entity_id:
                raise RowError("settlement_id and entity_id are required")
            if kind not in ("payment", "refund"):
                raise RowError(f"row type '{kind}' is not supported yet (only payment and refund)")
            amount, credit, debit = money(cell(row, "amount")), money(cell(row, "credit")), money(cell(row, "debit"))
            if amount <= 0:
                raise RowError("amount must be more than zero")
            if kind == "payment" and (credit <= 0 or credit > amount):
                raise RowError("a payment's credit must be more than zero and not above its amount")
            if kind == "refund" and debit != amount:
                raise RowError("a refund's debit must equal its amount")
            settled_on = parse_settled_date(cell(row, "settled_at"))
        except RowError as e:
            result.errors.append(f"line {line}: {e}")
            continue

        if (settlement_id, entity_id) in seen:
            result.errors.append(f"line {line}: {entity_id} appears twice in settlement {settlement_id}")
            continue
        seen.add((settlement_id, entity_id))
        group = groups.setdefault(settlement_id, {
            "utr": cell(row, "settlement_utr") or None, "settled_on": settled_on, "items": []})
        group["items"].append({
            "entity_id": entity_id, "kind": kind, "amount_paise": amount,
            "credit_paise": credit if kind == "payment" else 0,
            "debit_paise": debit if kind == "refund" else 0,
            "order_ref": cell(row, "order_id") or None,
            "order_receipt": cell(row, "order_receipt") or None,
        })

    if result.errors:
        return result

    for settlement_id, g in groups.items():
        items = g["items"]
        payments = [i for i in items if i["kind"] == "payment"]
        refunds = [i for i in items if i["kind"] == "refund"]
        net = sum(i["credit_paise"] for i in payments) - sum(i["debit_paise"] for i in refunds)
        fees = sum(i["amount_paise"] - i["credit_paise"] for i in payments)
        if net <= 0:
            result.errors.append(f"settlement {settlement_id}: the payout works out to zero or less")
            continue
        result.events.append((settlement_id, "settlement.processed", {
            "event": "settlement.processed",
            "event_source": "settlement_report",
            "payload": {"settlement": {"entity": {
                "id": settlement_id, "amount": net, "fees": fees,
                "utr": g["utr"], "settled_on": g["settled_on"],
                "payment_ids": [i["entity_id"] for i in payments],
                "refund_ids": [i["entity_id"] for i in refunds],
                "items": items,
            }}},
        }))
    return result
