# Payment Reconciliation Engine

![Tests](https://github.com/Geethasajani/payment-reconciliation-engine/actions/workflows/tests.yml/badge.svg)

A backend for small Indian sellers who get paid through UPI, Razorpay, cash and COD. It records every payment event in a **double-entry ledger** that stays correct even when webhooks arrive **duplicated, late, or out of order**.

## The problem

A small seller has three records of the same sale that rarely agree: the **order**, the **payment**, and the **settlement** that finally reaches the bank (minus fees, refunds and chargebacks). Today this is matched by hand in Excel, and money goes missing without anyone noticing.

This project automates the intake and keeps a ledger that can be trusted. A reconciliation job that flags mismatches is planned (see Roadmap).

## What works today

| Phase | What it does | Status |
|---|---|---|
| 1. Ledger | Double-entry ledger in PostgreSQL. Amounts are integer paise, entries must balance, and posting is idempotent. | Done |
| 2. Webhook endpoint | FastAPI endpoint with HMAC-SHA256 signature verification. Saves the raw event and ignores duplicates. | Done |
| 3. Worker | Turns saved events into ledger entries, with retries and exponential backoff, a dead-letter table, and handling for events that arrive before their parent. | Done |
| 4. Other sources | Bank statement CSV, COD remittance report, cash entry | Planned |
| 5. Reconciliation job | Flags unsettled payments, amount mismatches, missing COD remittances | Planned |
| 6. Dashboard | React view of mismatches and the ledger | Planned |

## How it works

```
Razorpay webhook --> POST /webhooks/razorpay --> raw_events table --> worker --> ledger
                     (verify signature,          (UNIQUE event id,   (retries,   (balanced
                      save, reply 200 fast)       duplicates ignored) DLQ)        entries)
```

Key design decisions:

- **Store first, process later.** The endpoint only verifies and saves the raw event, then replies `200`. If processing crashes, the raw event is still there to replay.
- **Idempotency is enforced by the database.** `UNIQUE (source, external_event_id)` on `raw_events` and a unique `idempotency_key` on ledger transactions mean a replayed event cannot be counted twice, even with two workers running at once.
- **Money is stored as integer paise**, never floats. Floats are rejected in code, and negative amounts are rejected by a database `CHECK`.
- **Every ledger transaction is all-or-nothing.** Debits must equal credits, and a failure part-way rolls the whole transaction back.
- **Out-of-order events wait.** A refund that arrives before its payment is parked as `waiting` and retried. If the payment never arrives, it ends in the dead-letter table.
- **Failures retry with backoff** (1s, 5s, 30s, 2min, 10min), then go to a dead-letter table for a human to inspect.
- **Workers can run in parallel.** Events are claimed with `SELECT ... FOR UPDATE SKIP LOCKED`.

## Tests

`pytest` runs 24 tests, including:

- unbalanced, float and negative-amount entries are rejected and leave nothing saved
- the same event replayed 10 times leaves the ledger unchanged
- forged, missing and tampered webhook signatures are rejected
- 5 webhooks, each sent 3 times in shuffled order, are stored exactly 5 times
- a refund arriving before its payment waits, then succeeds
- a broken event is retried with backoff and then dead-lettered
- shuffled payments, a refund and a settlement end in the same ledger as a clean run
- two workers running at the same time process 40 events with no event handled twice

A load test with `many_webhooks.py` sends 36 unique events twice, in shuffled order. After the worker finishes, the ledger matches the expected totals to the paisa.

## Run it locally

Requires Python 3.12+ and PostgreSQL.

```powershell
# 1. Create a database called "recon" in PostgreSQL, then load the tables
psql -U postgres -d recon -f schema.sql
psql -U postgres -d recon -f schema_phase2.sql
psql -U postgres -d recon -f schema_phase3.sql

# 2. Install dependencies
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt

# 3. Configure (PowerShell syntax)
$env:DATABASE_URL="postgresql://postgres:YOUR_PASSWORD@localhost:5432/recon"
$env:RAZORPAY_WEBHOOK_SECRET="mysecret123"

# 4. Run the tests
pytest -v
```

Try the whole flow by hand:

```powershell
uvicorn main:app                    # terminal 1: the webhook server
python many_webhooks.py 30          # terminal 2: send 30 payments + refunds, shuffled and duplicated
python worker.py --once             # process them; run again after ~6 seconds for events that were waiting
```

The `many_webhooks.py` script prints the ledger totals to expect, so you can compare them with the worker's output.

## Project layout

| File | Purpose |
|---|---|
| `schema.sql`, `schema_phase2.sql`, `schema_phase3.sql` | Database tables, applied in order |
| `ledger.py` | `post_transaction`: validates, posts and deduplicates ledger entries |
| `main.py` | FastAPI webhook endpoint |
| `worker.py` | Event processing, retries, backoff, dead letters |
| `send_fake_webhook.py`, `many_webhooks.py` | Send signed test webhooks to the local server |
| `test_*.py` | Test suite |

## Limitations and roadmap

- Only Razorpay-style events are handled so far. Real Razorpay payloads have more fields (tax, method, notes) than this project reads.
- Settlements are recorded as a single net amount plus fees. Matching a settlement back to the individual payments it covers is the job of the reconciliation phase.
- The ledger is append-only by convention, but nothing yet stops someone from editing rows directly in the database.
- Next: bank statement and COD report adapters, the reconciliation job, and a dashboard.
