import httpx

BASE = "http://127.0.0.1:8000"


def upload(path, url):
    with open(path, "rb") as f:
        r = httpx.post(BASE + url, content=f.read(), headers={"Content-Type": "text/csv"})
    print(f"{path} -> {r.status_code} {r.json()}")


print("--- bank statement (uploaded twice) ---")
upload("samples/bank_statement.csv", "/ingest/bank-statement")
upload("samples/bank_statement.csv", "/ingest/bank-statement")

print("--- COD report (uploaded twice) ---")
upload("samples/cod_report.csv", "/ingest/cod-report")
upload("samples/cod_report.csv", "/ingest/cod-report")

print("--- cash sale (submitted twice) ---")
for _ in range(2):
    r = httpx.post(BASE + "/ingest/cash", json={"reference": "R-1001", "amount_rupees": "500.00"})
    print(f"cash R-1001 -> {r.status_code} {r.json()}")
