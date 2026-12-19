from datetime import date as date_type
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from adapters import ParseResult, parse_bank_csv, parse_cod_csv, parse_orders_csv, parse_settlement_report_csv
from ledger import connect

router = APIRouter(prefix="/ingest")


def store_events(source, events):
    """Save events into raw_events. Returns (new, duplicate). All or nothing."""
    new = 0
    with connect() as conn:
        with conn.transaction():
            for event_id, event_type, payload in events:
                row = conn.execute(
                    """
                    INSERT INTO raw_events (source, external_event_id, event_type, payload)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (source, external_event_id) DO NOTHING
                    RETURNING id
                    """,
                    (source, event_id, event_type, Jsonb(payload)),
                ).fetchone()
                if row is not None:
                    new += 1
    return new, len(events) - new


def decode_csv(body):
    if not body.strip():
        raise HTTPException(status_code=422, detail={"errors": ["The file is empty"]})
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Save the file as CSV UTF-8 text")


def require_clean(result: ParseResult):
    if result.errors:
        raise HTTPException(status_code=422, detail={"errors": result.errors})


class CashSale(BaseModel):
    reference: str = Field(min_length=1, max_length=100)
    amount_rupees: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    order_ref: str | None = None
    date: date_type | None = None


@router.post("/cash")
async def ingest_cash(sale: CashSale):
    day = (sale.date or date_type.today()).isoformat()
    payload = {
        "event": "cash.received", "reference": sale.reference, "order_ref": sale.order_ref,
        "date": day, "amount_paise": int(sale.amount_rupees * 100),
    }
    new, _ = await run_in_threadpool(
        store_events, "cash", [(sale.reference, "cash.received", payload)]
    )
    return {"status": "received" if new else "duplicate"}


@router.post("/bank-statement")
async def ingest_bank_statement(request: Request):
    result = parse_bank_csv(decode_csv(await request.body()))
    require_clean(result)
    new, duplicate = await run_in_threadpool(store_events, "bank_csv", result.events)
    return {
        "new": new,
        "duplicate": duplicate,
        "debits_skipped": result.debits_skipped,
        "needs_review": sum(1 for e in result.events if e[1] == "bank.unclassified"),
    }


@router.post("/cod-report")
async def ingest_cod_report(request: Request):
    result = parse_cod_csv(decode_csv(await request.body()))
    require_clean(result)
    new, duplicate = await run_in_threadpool(store_events, "cod_csv", result.events)
    return {"new": new, "duplicate": duplicate}


class OrderConflicts(Exception):
    pass


def store_orders(rows):
    """Save orders. Same order again is a duplicate; different details are a conflict."""
    new = duplicate = 0
    conflicts = []
    with connect() as conn:
        with conn.transaction():
            for ref, amount, method, day, rzp_id in rows:
                inserted = conn.execute(
                    """
                    INSERT INTO orders (order_ref, amount_paise, method, ordered_on, razorpay_order_id)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (order_ref) DO NOTHING
                    RETURNING id
                    """,
                    (ref, amount, method, day, rzp_id),
                ).fetchone()
                if inserted is not None:
                    new += 1
                    continue
                existing = conn.execute(
                    "SELECT amount_paise, method, ordered_on, razorpay_order_id FROM orders WHERE order_ref = %s", (ref,)
                ).fetchone()
                if existing == (amount, method, date_type.fromisoformat(day), rzp_id):
                    duplicate += 1
                else:
                    conflicts.append(f"{ref}: already exists with different details")
            if conflicts:
                raise OrderConflicts(conflicts)
    return new, duplicate


@router.post("/orders")
async def ingest_orders(request: Request):
    result = parse_orders_csv(decode_csv(await request.body()))
    require_clean(result)
    try:
        new, duplicate = await run_in_threadpool(store_orders, result.events)
    except OrderConflicts as e:
        raise HTTPException(status_code=422, detail={"errors": e.args[0]})
    return {"new": new, "duplicate": duplicate}


@router.post("/settlement-report")
async def ingest_settlement_report(request: Request, amounts_in: str = "rupees"):
    if amounts_in not in ("rupees", "paise"):
        raise HTTPException(status_code=422, detail="amounts_in must be rupees or paise")
    result = parse_settlement_report_csv(decode_csv(await request.body()), amounts_in)
    require_clean(result)
    new, duplicate = await run_in_threadpool(store_events, "settlement_report", result.events)
    return {"new": new, "duplicate": duplicate}
