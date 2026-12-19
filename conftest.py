import pytest

from ledger import connect

ALL_DATA_TABLES = (
    "settlement_items, settlements, mismatches, orders, dead_letters, raw_events, "
    "payments, ledger_entries, ledger_transactions"
)


@pytest.fixture(autouse=True)
def clean_database():
    """Every test starts with empty tables (the six ledger accounts are kept)."""
    c = connect()
    c.execute(f"TRUNCATE {ALL_DATA_TABLES} RESTART IDENTITY CASCADE")
    c.close()
    yield
