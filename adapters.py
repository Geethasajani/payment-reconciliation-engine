import csv
import hashlib
import io
from dataclasses import dataclass, field
from datetime import datetime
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
    """Events here are plain tuples: (order_ref, amount_paise, method, iso_date)."""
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
        result.events.append((ref, amount, method, day))
    return result
