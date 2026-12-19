# Payment Reconciliation Engine

![Tests](https://github.com/Geethasajani/payment-reconciliation-engine/actions/workflows/tests.yml/badge.svg)

A backend for small Indian sellers who get paid through UPI, Razorpay, cash and COD. It records every payment event in a **double-entry ledger** that stays correct even when webhooks arrive **duplicated, late, or out of order**.

## The problem

A small seller has three records of the same sale that rarely agree: the **order**, the **payment**, and the **settlement** that finally reaches the bank (minus fees, refunds and chargebacks). Today this is matched by hand in Excel, and money goes missing without anyone noticing.

This project automates the intake, keeps a ledger that can be trusted, and runs a **reconciliation job** that compares orders, payments, settlements and the bank statement, then lists exactly what needs attention.

## What works today

| Phase | What it does | Status |
|---|---|---|
| 1. Ledger | Double-entry ledger in PostgreSQL. Amounts are integer paise, entries must balance, and posting is idempotent. | Done |
| 2. Webhook endpoint | FastAPI endpoint with HMAC-SHA256 signature verification. Saves the raw event and ignores duplicates. | Done |
| 3. Worker | Turns saved events into ledger entries, with retries and exponential backoff, a dead-letter table, and handling for events that arrive before their parent. | Done |
| 4. Other sources | Bank statement CSV, COD remittance CSV and cash entry endpoints. Each source is converted into the same event format and flows through the same worker and ledger. | Done |
| 5. Reconciliation job | Matches orders to payments, settlements and the bank statement, and records every problem found. Safe to run repeatedly. | Done |
| 5.1 Settlement reports | Imports Razorpay's settlement reconciliation report, so each settlement is tied to the exact payments and refunds it covers. Payouts are matched to the bank statement by UTR. | Done |
| 6. Dashboard | React view of mismatches and the ledger | Planned |

## How it works

```
Razorpay webhook --> POST /webhooks/razorpay --+
Bank statement CSV --> POST /ingest/bank-statement --+--> raw_events --> worker --> ledger
COD report CSV --> POST /ingest/cod-report ----------+    (UNIQUE id,    (retries,   (balanced
Cash sale --> POST /ingest/cash ----------------------+     dedup)        DLQ)        entries)
```

Key design decisions:

- **Store first, process later.** The endpoint only verifies and saves the raw event, then replies `200`. If processing crashes, the raw event is still there to replay.
- **Idempotency is enforced by the database.** `UNIQUE (source, external_event_id)` on `raw_events` and a unique `idempotency_key` on ledger transactions mean a replayed event cannot be counted twice, even with two workers running at once.
- **Money is stored as integer paise**, never floats. Floats are rejected in code, and negative amounts are rejected by a database `CHECK`.
- **Every ledger transaction is all-or-nothing.** Debits must equal credits, and a failure part-way rolls the whole transaction back.
- **Out-of-order events wait.** A refund that arrives before its payment is parked as `waiting` and retried. If the payment never arrives, it ends in the dead-letter table.
- **Failures retry with backoff** (1s, 5s, 30s, 2min, 10min), then go to a dead-letter table for a human to inspect.
- **Every source becomes the same event format.** Small adapters (`adapters.py`) turn CSV rows into events, so the worker and ledger do not care where money came from. Re-uploading a file, or uploading overlapping bank statements, cannot double-count a row.
- **CSV imports are all-or-nothing.** If any row is invalid, nothing is saved and the response lists every bad line, so the file can be fixed and re-uploaded.
- **CSV amounts are parsed with `Decimal`**, so `1,250.50` becomes exactly 125050 paise.
- **Workers can run in parallel.** Events are claimed with `SELECT ... FOR UPDATE SKIP LOCKED`.

## What the reconciliation job finds

| Problem | Meaning |
|---|---|
| `MISSING_PAYMENT` | An order has no matching payment after a grace period |
| `COD_NOT_REMITTED` | A COD order was never paid out by the courier |
| `AMOUNT_MISMATCH` | The money received for an order is not the order amount |
| `DUPLICATE_PAYMENT` | More money than the order amount arrived, in several payments |
| `UNSETTLED_PAYMENT` | A captured payment is in no settlement after a few days |
| `SETTLEMENT_MISMATCH` | A settlement's payout does not equal its payments minus refunds |
| `PAYOUT_NOT_IN_BANK` | A settlement was paid, but the bank statement has no matching credit |
| `PAYOUT_AMOUNT_MISMATCH` | The bank credit for a settlement (found by its UTR) is a different amount |

The job is **idempotent**: running it again does not create duplicates. A problem that disappears (for example, the late payment finally arrives) is marked `resolved` automatically, and a problem someone marked `ignored` stays ignored. Orders are matched to payments by `order_ref` for cash and COD. For Razorpay payments the order can be linked three ways: its own `order_ref`, an optional `razorpay_order_id` column in the orders file, or the receipt in a settlement report. UPI payments are matched by exact amount within a date window.

**Settlement reports.** `POST /ingest/settlement-report` takes a Razorpay settlement reconciliation report as CSV (add `?amounts_in=paise` if the amounts are in paise, as in the API). Each settlement becomes one event with its payments, refunds, fees, payout and UTR. If the same settlement also arrives as a webhook, it is posted to the ledger only once, and a disagreement between the two is held back for review instead of being overwritten. Only payment and refund rows are supported so far; a file containing adjustments or transfers is rejected with the line numbers.

Run it with `python reconcile.py`, or call `POST /reconcile` and `GET /mismatches?status=open`.

## Tests

`pytest` runs 99 tests, including:

- unbalanced, float and negative-amount entries are rejected and leave nothing saved
- the same event replayed 10 times leaves the ledger unchanged
- forged, missing and tampered webhook signatures are rejected
- 5 webhooks, each sent 3 times in shuffled order, are stored exactly 5 times
- a refund arriving before its payment waits, then succeeds
- a broken event is retried with backoff and then dead-lettered
- shuffled payments, a refund and a settlement end in the same ledger as a clean run
- two workers running at the same time process 40 events with no event handled twice
- the same bank statement, COD report or cash sale submitted twice is stored once
- overlapping bank statements do not double-count rows
- a CSV with one bad row is rejected completely, with the line number reported
- bank, COD and cash data together produce a balanced ledger with the expected totals
- a made-up shop with 10 orders produces exactly the 8 expected problems
- running the reconciliation twice creates no duplicates, and a problem resolves itself once the missing money arrives
- one UPI credit can only pay one order
- a settlement report becomes the right ledger entries, fees and settlement records, and uploading it twice changes nothing
- a webhook and a report for the same settlement are posted once; a report that disagrees with the webhook is held back
- a payout is matched to the bank statement by UTR even when the wording is unrecognisable, and a different amount is flagged
- orders are matched through the Razorpay order id and through the report's receipt

A load test with `many_webhooks.py` sends 36 unique events twice, in shuffled order. After the worker finishes, the ledger matches the expected totals to the paisa.

## Run it locally

Requires Python 3.12+ and PostgreSQL.

```powershell
# 1. Create a database called "recon" in PostgreSQL, then load the tables
psql -U postgres -d recon -f schema.sql
psql -U postgres -d recon -f schema_phase2.sql
psql -U postgres -d recon -f schema_phase3.sql
psql -U postgres -d recon -f schema_phase4.sql
psql -U postgres -d recon -f schema_phase5.sql
psql -U postgres -d recon -f schema_phase5b.sql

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

To see the reconciliation job on a made-up shop (this empties the database, so use a practice one): `python seed_demo.py --yes`.

To try the other sources, start the server and run `python upload_samples.py`. It uploads the files in `samples/` (each twice, to show deduplication) and a cash sale, then `python worker.py --once` posts them to the ledger.

## Project layout

| File | Purpose |
|---|---|
| `schema.sql` to `schema_phase5b.sql` | Database tables, applied in order |
| `ledger.py` | `post_transaction`: validates, posts and deduplicates ledger entries |
| `main.py` | FastAPI app and Razorpay webhook endpoint |
| `adapters.py` | Parses bank and COD CSV files into events (pure functions, no database) |
| `ingest.py` | Endpoints for CSV uploads and cash sales |
| `worker.py` | Event processing, retries, backoff, dead letters |
| `send_fake_webhook.py`, `many_webhooks.py` | Send signed test webhooks to the local server |
| `reconcile.py` | The reconciliation job and its report |
| `demo_data.py`, `seed_demo.py` | A made-up shop with deliberate problems, for the demo and tests |
| `upload_samples.py`, `samples/` | Demo: uploads sample CSV files |
| `test_*.py` | Test suite |

## Limitations and roadmap

- The `/ingest/*` endpoints have no authentication yet. A real deployment needs an API key or login.
- Bank statement formats differ by bank. The CSV columns and the narration rules that tell UPI payments from gateway payouts are simple assumptions, and each bank needs its own adapter. Bank debits are skipped for now.
- Matching a settlement to the payments it covers needs the settlement report. Razorpay's settlement webhook alone does not list the payments. I built the importer from the field names in Razorpay's documentation and could not check it against a real downloaded file, so column names and units (rupees or paise) may need a small adjustment. The live Settlement Recon API is not called yet because it needs merchant credentials.
- Settlement reports with adjustments, transfers or disputes are not supported yet.
- UPI payments are matched to orders by exact amount and date window, one credit per order. Two orders with the same amount close together can be matched the wrong way round, and a customer who pays the wrong amount shows up as a missing payment.
- Dates use when an event was received, not when the gateway or bank processed it.
- Refunds that are missing from a settlement are not checked yet.
- Only Razorpay-style gateway events are handled so far. Real Razorpay payloads have more fields (tax, method, notes) than this project reads.
- Settlements are recorded as a single net amount plus fees. Matching a settlement back to the individual payments it covers is the job of the reconciliation phase.
- The ledger is append-only by convention, but nothing yet stops someone from editing rows directly in the database.
- Next: a dashboard to see and mark off problems.
