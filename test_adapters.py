import pytest

from adapters import RowError, parse_bank_csv, parse_cod_csv, to_paise

BANK_HEADER = "date,narration,reference,debit,credit\n"


@pytest.mark.parametrize("text, expected", [
    ("1250.50", 125050), ("1,250.50", 125050), ("100", 10000), ("0.1", 10), ("0", 0), (" 75 ", 7500),
])
def test_to_paise_converts_rupees_exactly(text, expected):
    assert to_paise(text) == expected


@pytest.mark.parametrize("text", ["abc", "-5", "10.555", "", "NaN", "Infinity", "1.2.3"])
def test_to_paise_rejects_bad_amounts(text):
    with pytest.raises(RowError):
        to_paise(text)


def test_bank_credits_are_classified():
    csv_text = BANK_HEADER + (
        "2026-12-01,UPI/CR/1/ANITA,R1,,100.00\n"
        "2026-12-02,NEFT-RAZORPAY SOFTWARE PVT LTD,R2,,490.00\n"
        "2026-12-03,CASH DEPOSIT,R3,,300.00\n"
    )
    result = parse_bank_csv(csv_text)
    assert result.errors == []
    assert [e[1] for e in result.events] == ["upi.received", "bank.gateway_payout", "bank.unclassified"]
    assert result.events[0][2]["amount_paise"] == 10000


def test_bank_debits_are_skipped_and_counted():
    csv_text = BANK_HEADER + "2026-12-01,UPI/DR/1/SUPPLIER,R1,300.00,\n2026-12-01,UPI/CR/2/X,R2,,50.00\n"
    result = parse_bank_csv(csv_text)
    assert result.debits_skipped == 1
    assert len(result.events) == 1


def test_indian_date_format_is_normalised():
    result = parse_bank_csv(BANK_HEADER + "04/12/2026,UPI/CR/1/X,R1,,50.00\n")
    assert result.events[0][2]["date"] == "2026-12-04"


def test_bad_rows_are_reported_with_line_numbers():
    csv_text = BANK_HEADER + (
        "2026-12-01,UPI/CR/1/X,R1,,50.00\n"
        "2026-12-02,UPI/CR/2/X,R2,10.00,20.00\n"
        "not-a-date,UPI/CR/3/X,R3,,5.00\n"
        "2026-12-04,UPI/CR/4/X,R4,,1.999\n"
    )
    result = parse_bank_csv(csv_text)
    assert len(result.errors) == 3
    assert result.errors[0].startswith("line 3:")
    assert result.errors[1].startswith("line 4:")
    assert result.errors[2].startswith("line 5:")


def test_missing_column_is_reported():
    result = parse_bank_csv("date,narration,credit\n2026-12-01,x,5\n")
    assert result.events == []
    assert "reference" in result.errors[0] and "debit" in result.errors[0]


def test_identical_rows_in_one_file_get_different_ids_but_reparsing_gives_the_same_ids():
    row = "2026-12-01,UPI/CR/1/X,R1,,50.00\n"
    first = parse_bank_csv(BANK_HEADER + row + row)
    again = parse_bank_csv(BANK_HEADER + row + row)
    ids = [e[0] for e in first.events]
    assert len(set(ids)) == 2
    assert ids == [e[0] for e in again.events]


def test_cod_rows_are_parsed():
    csv_text = (
        "remittance_ref,awb,order_ref,cod_amount,courier_fee,remittance_date\n"
        "UTR1,AWB1,ORD-1,1499.00,60.00,2026-12-05\n"
    )
    result = parse_cod_csv(csv_text)
    assert result.errors == []
    event_id, event_type, payload = result.events[0]
    assert event_id == "UTR1|AWB1" and event_type == "cod.remitted"
    assert payload["cod_amount_paise"] == 149900 and payload["courier_fee_paise"] == 6000


def test_cod_errors_are_reported():
    csv_text = (
        "remittance_ref,awb,order_ref,cod_amount,courier_fee,remittance_date\n"
        "UTR1,AWB1,ORD-1,100.00,150.00,2026-12-05\n"
        "UTR1,,ORD-2,100.00,5.00,2026-12-05\n"
        "UTR1,AWB3,ORD-3,100.00,5.00,2026-12-05\n"
        "UTR1,AWB3,ORD-3,100.00,5.00,2026-12-05\n"
    )
    result = parse_cod_csv(csv_text)
    assert len(result.errors) == 3
    assert len(result.events) == 1
