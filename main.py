import hashlib
import hmac
import json
import os

from datetime import date

from fastapi import FastAPI, HTTPException, Request
from psycopg.types.json import Jsonb
from starlette.concurrency import run_in_threadpool

from ingest import router as ingest_router
from ledger import connect
from reconcile import run_reconciliation

app = FastAPI(title="Reconciliation Engine")
app.include_router(ingest_router)


def verify_signature(body: bytes, signature: str, secret: str) -> bool:
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def store_event(source, event_id, event_type, payload) -> bool:
    """Save the raw event. Returns True if new, False if it was a duplicate."""
    with connect() as conn:
        row = conn.execute(
            """
            INSERT INTO raw_events (source, external_event_id, event_type, payload)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (source, external_event_id) DO NOTHING
            RETURNING id
            """,
            (source, event_id, event_type, Jsonb(payload)),
        ).fetchone()
    return row is not None


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request):
    secret = os.environ.get("RAZORPAY_WEBHOOK_SECRET")
    if not secret:
        raise HTTPException(status_code=500, detail="Webhook secret is not configured")

    body = await request.body()
    signature = request.headers.get("X-Razorpay-Signature")
    event_id = request.headers.get("X-Razorpay-Event-Id")

    if not signature or not verify_signature(body, signature, secret):
        raise HTTPException(status_code=401, detail="Invalid signature")

    if not event_id:
        raise HTTPException(status_code=400, detail="Missing event id")

    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="Body is not valid JSON")

    is_new = await run_in_threadpool(
        store_event, "razorpay", event_id, payload.get("event"), payload
    )
    return {"status": "received" if is_new else "duplicate"}


def _reconcile(as_of):
    with connect() as conn:
        return run_reconciliation(conn, as_of=as_of)


@app.post("/reconcile")
async def reconcile(as_of: date | None = None):
    return await run_in_threadpool(_reconcile, as_of)


def _list_mismatches(status):
    with connect() as conn:
        cur = conn.execute(
            """
            SELECT id, type, subject_key, order_ref, expected_paise, actual_paise, details,
                   status, first_seen_at, last_seen_at, resolved_at
            FROM mismatches
            WHERE (%s::text IS NULL OR status = %s)
            ORDER BY id
            """,
            (status, status),
        )
        columns = [c.name for c in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


@app.get("/mismatches")
async def mismatches(status: str | None = None):
    if status not in (None, "open", "resolved", "ignored"):
        raise HTTPException(status_code=422, detail="status must be open, resolved or ignored")
    return await run_in_threadpool(_list_mismatches, status)
