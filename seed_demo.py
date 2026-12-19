import sys

from demo_data import DEMO_AS_OF, load_demo
from ledger import connect
from reconcile import print_report, run_reconciliation
from worker import print_summary

if "--yes" not in sys.argv:
    sys.exit(
        "This EMPTIES all tables in the database and loads a made-up demo shop.\n"
        "Run it only on your practice database:  python seed_demo.py --yes"
    )

conn = connect()
load_demo(conn, with_report=True)
print("Demo shop loaded: 12 orders, payments, refunds, settlements (webhook and report), bank, cash and COD data.")
summary = run_reconciliation(conn, as_of=DEMO_AS_OF)
print_report(conn, summary)
print_summary(conn)
