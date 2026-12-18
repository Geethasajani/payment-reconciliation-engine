import pytest
from fastapi.testclient import TestClient

import worker
from ledger import connect, account_balance, totals
from main import app

BANK_HEADER = "date,narration,reference,debit,credit\n"
COD_HEADER = "remittance_ref,awb,order_ref,cod_amount,courier_fee,remittance_date\n"


@pytest.fixture
def conn():
    c = connect()
    c.execute(
        "TRUNCATE dead_letters, raw_events, payments, ledger_entries, ledger_transactions "
        "RESTART IDENTITY CASCADE"
    )
    yield c
    c.close()


@pytest.fixture
def client(conn):
    return TestClient(app)


def post_csv(client, path, text):
    return client.post(path, content=text.encode(), headers={"Content-Type": "text/csv"})


def count_events(conn):
    return conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]


def test_cash_sale_is_stored_once_even_if_submitted_twice(client, conn):
    body = {"reference": "R-1001", "amount_rupees": "500.00"}
    assert client.post("/ingest/cash", json=body).json() == {"status": "received"}
    assert client.post("/ingest/cash", json=body).json() == {"status": "duplicate"}
    assert count_events(conn) == 1


@pytest.mark.parametrize("body", [
    {"reference": "R1", "amount_rupees": "0"},
    {"reference": "R1", "amount_rupees": "-5"},
    {"reference": "R1", "amount_rupees": "10.555"},
    {"reference": "", "amount_rupees": "10"},
    {"amount_rupees": "10"},
])
def test_bad_cash_requests_are_rejected(client, conn, body):
    assert client.post("/ingest/cash", json=body).status_code == 422
    assert count_events(conn) == 0


def test_cash_sale_reaches_the_ledger(client, conn):
    client.post("/ingest/cash", json={"reference": "R-1", "amount_rupees": 500.5})
    worker.run_until_empty(conn)
    assert account_balance(conn, "Cash") == 50050
    assert account_balance(conn, "Sales revenue") == -50050


def test_bank_upload_twice_stores_each_row_once(client, conn):
    text = BANK_HEADER + "2026-12-01,UPI/CR/1/X,R1,,100.00\n2026-12-02,UPI/DR/2/Y,R2,40.00,\n"
    first = post_csv(client, "/ingest/bank-statement", text).json()
    second = post_csv(client, "/ingest/bank-statement", text).json()
    assert first == {"new": 1, "duplicate": 0, "debits_skipped": 1, "needs_review": 0}
    assert second == {"new": 0, "duplicate": 1, "debits_skipped": 1, "needs_review": 0}
    assert count_events(conn) == 1


def test_overlapping_statements_do_not_double_count(client, conn):
    rows = [f"2026-12-0{d},UPI/CR/{d}/X,R{d},,{d}00.00\n" for d in range(1, 7)]
    post_csv(client, "/ingest/bank-statement", BANK_HEADER + "".join(rows[0:4]))
    post_csv(client, "/ingest/bank-statement", BANK_HEADER + "".join(rows[2:6]))
    assert count_events(conn) == 6
    worker.run_until_empty(conn)
    assert account_balance(conn, "Bank") == (100 + 200 + 300 + 400 + 500 + 600) * 100


def test_file_with_a_bad_row_is_rejected_completely(client, conn):
    text = BANK_HEADER + "2026-12-01,UPI/CR/1/X,R1,,100.00\n2026-12-02,UPI/CR/2/X,R2,,oops\n"
    r = post_csv(client, "/ingest/bank-statement", text)
    assert r.status_code == 422
    assert "line 3" in r.json()["detail"]["errors"][0]
    assert count_events(conn) == 0


def test_empty_and_non_utf8_files_are_rejected(client, conn):
    assert post_csv(client, "/ingest/bank-statement", "").status_code == 422
    r = client.post("/ingest/bank-statement", content=b"\xff\xfe\x00bad", headers={"Content-Type": "text/csv"})
    assert r.status_code == 400
    assert count_events(conn) == 0


def test_gateway_payouts_and_unclassified_credits_post_nothing_to_the_ledger(client, conn):
    text = BANK_HEADER + (
        "2026-12-02,NEFT-RAZORPAY SOFTWARE PVT LTD,R1,,490.00\n"
        "2026-12-02,CASH DEPOSIT BRANCH,R2,,100.00\n"
    )
    r = post_csv(client, "/ingest/bank-statement", text).json()
    assert r["needs_review"] == 1
    worker.run_until_empty(conn)
    assert conn.execute("SELECT COUNT(*) FROM raw_events WHERE status = 'processed'").fetchone()[0] == 2
    assert totals(conn) == (0, 0)


def test_cod_report_reaches_the_ledger_with_courier_fees(client, conn):
    text = COD_HEADER + (
        "UTR1,AWB1,ORD-1,1499.00,60.00,2026-12-05\n"
        "UTR1,AWB2,ORD-2,899.00,60.00,2026-12-05\n"
    )
    assert post_csv(client, "/ingest/cod-report", text).json() == {"new": 2, "duplicate": 0}
    assert post_csv(client, "/ingest/cod-report", text).json() == {"new": 0, "duplicate": 2}
    worker.run_until_empty(conn)
    assert account_balance(conn, "Bank") == (149900 - 6000) + (89900 - 6000)
    assert account_balance(conn, "Courier fees") == 12000
    assert account_balance(conn, "Sales revenue") == -(149900 + 89900)
    debit, credit = totals(conn)
    assert debit == credit


def test_all_sources_together_balance_and_match_expected_totals(client, conn):
    bank = open("samples/bank_statement.csv").read()
    cod = open("samples/cod_report.csv").read()
    for _ in range(2):
        post_csv(client, "/ingest/bank-statement", bank)
        post_csv(client, "/ingest/cod-report", cod)
        client.post("/ingest/cash", json={"reference": "R-1001", "amount_rupees": "500.00"})
    worker.run_until_empty(conn)

    assert account_balance(conn, "Bank") == 919750
    assert account_balance(conn, "Cash") == 50000
    assert account_balance(conn, "Courier fees") == 20000
    assert account_balance(conn, "Sales revenue") == -989750
    debit, credit = totals(conn)
    assert debit == credit
