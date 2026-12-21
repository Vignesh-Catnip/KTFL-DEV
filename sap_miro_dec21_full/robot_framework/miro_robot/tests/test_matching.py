import pytest

from miro.matching import (MiroDataError, MiroRow, extract_document_number, format_sap_amount,
                           format_sap_date, is_duplicate_message, parse_sap_number, plan_selection)


@pytest.mark.parametrize("txt,sep,val", [
    ("1,23,456.78", ".", 123456.78), ("1.234.567,89", ",", 1234567.89), ("12.000-", ",", -12000.0),
    ("500.00-", ".", -500.0), ("", ".", 0.0), ("  619,763.14 ", ".", 619763.14), ("0,00", ",", 0.0),
])
def test_parse_sap_number(txt, sep, val):
    assert parse_sap_number(txt, sep) == val


def test_format_amount():
    assert format_sap_amount(619763.14) == "619763.14"
    assert format_sap_amount(619763.1, ",") == "619763,10"


@pytest.mark.parametrize("raw", ["04.08.2026", "04/08/2026", "2026-08-04", "04-08-26", "04-Aug-2026"])
def test_format_date(raw):
    assert format_sap_date(raw) == "04.08.2026"


def test_bad_date():
    with pytest.raises(MiroDataError):
        format_sap_date("32.13.2026")


def rows():
    return [MiroRow(0, "5100007531", "10", "5000343863", 100.0, 1),
            MiroRow(1, "5100007531", "20", "5000343900", 50.0, 1),
            MiroRow(2, "5100007531", "30", "005000343863", 200.0, 2),   # leading zeros
            MiroRow(3, "8100009999", "10", "5000343863", 999.0, 1),     # same GRN, other PO
            MiroRow(4)]                                                 # empty padding row


def test_plan_picks_only_grn_rows_of_own_po():
    inv = {"grn_number": "5000343863", "po_number": "5100007531", "subtotal": 300.0}
    p = plan_selection(rows(), inv, 1.0)
    assert p.indexes == [0, 2]
    assert p.selected_amount == 300.0
    assert p.other_grns == ["5000343900"]
    assert any("other" in w.lower() or "skipped" in w for w in p.warnings)


def test_plan_grn_missing():
    with pytest.raises(MiroDataError, match="not found"):
        plan_selection(rows(), {"grn_number": "5000000001", "po_number": "5100007531"})


def test_plan_empty_grn():
    with pytest.raises(MiroDataError, match="empty"):
        plan_selection(rows(), {"grn_number": "", "po_number": "5100007531"})


def test_plan_amount_gap():
    inv = {"grn_number": "5000343863", "po_number": "5100007531", "subtotal": 310.0}
    with pytest.raises(MiroDataError, match="taxable"):
        plan_selection(rows(), inv, 1.0)


def test_plan_no_rows():
    with pytest.raises(MiroDataError, match="no items"):
        plan_selection([MiroRow(0)], {"grn_number": "5000343863", "po_number": "1"})


def test_quantity_warning_only():
    inv = {"grn_number": "5000343863", "po_number": "5100007531", "subtotal": 300.0,
           "lines": [{"quantity": 5, "amount": 300}]}
    p = plan_selection(rows(), inv)
    assert any("Quantity" in w for w in p.warnings)


def test_messages():
    assert extract_document_number("Document no. 5105600123 created") == "5105600123"
    assert extract_document_number("Saved") == ""
    assert is_duplicate_message("Check if invoice already entered under document number 51056")
    assert not is_duplicate_message("Balance not zero")


# ---------------------------------------------------------------- raw material charges (freight / loading & packing / insurance)
def test_charges_are_taken_off_the_taxable_value_before_the_grn_check():
    from miro.matching import charge_parts, extra_charges
    inv = {"grn_number": "5000354561", "po_number": "5100002286", "subtotal": 8374105.65,
           "freight_charge": 60330.0, "loading_packing_charge": 20110.0, "insurance_charge": 4022.0}
    assert extra_charges(inv) == 84462.0 and list(charge_parts(inv)) == ["Freight", "Loading and packing", "Insurance"]
    r = [MiroRow(0, "5100002286", "10", "5000354561", 8289643.65, 20110.0)]
    assert plan_selection(r, inv, 1.0).selected_amount == 8289643.65
    with pytest.raises(MiroDataError, match="material value"):                     # without the charges the old rule reports a difference
        plan_selection([MiroRow(0, "5100002286", "10", "5000354561", 8000000.0, 1)], inv, 1.0)


def test_invoice_without_charges_uses_the_taxable_value_as_before():
    from miro.matching import extra_charges
    inv = {"grn_number": "5000343863", "po_number": "5100007531", "subtotal": 300.0, "freight_charge": "", "insurance_charge": None}
    assert extra_charges(inv) == 0.0
    assert plan_selection(rows(), inv, 1.0).selected_amount == 300.0


# ---------------------------------------------------------------- Dec-2026: raw material charge rows, service lines
from miro.matching import find_charge_rows, is_service   # noqa: E402


def _raw_rows():
    return [MiroRow(0, po="5100002266", po_item="10", ref_doc="5000355461", amount=8_273_665.65, quantity=20110, text="AA 6061 bars"),
            MiroRow(1, po="5100002266", po_item="20", ref_doc="", amount=60330.0, text="Freight charges"),
            MiroRow(2, po="5100002266", po_item="30", ref_doc="", amount=24132.0, text="Loading and packing"),
            MiroRow(3, po="5100002266", po_item="40", ref_doc="", amount=24132.0, text="Other item")]


RAW_INV = {"grn_number": "5000355461", "po_number": "5100002266", "subtotal": 8_358_127.65,
           "freight_charge": 60330.0, "loading_packing_charge": 24132.0}


def test_raw_material_charge_rows_selected_by_text_and_amount_not_by_grn():
    plan = plan_selection(_raw_rows(), dict(RAW_INV), 1.0)
    assert [r.index for r in plan.rows] == [0]                  # GRN rows untouched
    assert [r.index for r in plan.charge_rows] == [1, 2]       # freight + packing rows, no GRN
    assert plan.indexes == [0, 1, 2]                           # row 3 (other item, same amount) is NOT taken


def test_charge_row_ambiguous_or_missing_is_not_guessed():
    rows = _raw_rows() + [MiroRow(4, po="5100002266", ref_doc="", amount=60330.0, text="Freight again")]
    found, warns = find_charge_rows(rows, dict(RAW_INV), "5100002266", {0})
    assert [r.index for r in found] == [2] and any("ambiguous" in w for w in warns)


def test_charges_inside_grn_value_leave_the_rows_alone():
    inv = dict(RAW_INV, subtotal=8_273_665.65)                  # GR already holds the charges: rows + charge rows would be too much
    plan = plan_selection(_raw_rows(), inv, 1.0)
    assert plan.charge_rows == [] and plan.indexes == [0]


SES = "2000042605"
SVC_INV = {"grn_number": "5000343156", "service_entry_sheet": SES, "po_number": "7100017346", "subtotal": 461746.48,
           "lines": [{"amount": 435686.48}, {"amount": 6060.0}, {"amount": 20000.0}]}


def test_service_line_is_selected_by_service_entry_sheet_not_grn():
    rows = [MiroRow(0, po="7100017346", ref_doc="5000343156", amount=1.0), MiroRow(1, po="7100017346", ref_doc=SES, amount=461746.48)]
    assert is_service(SVC_INV)
    plan = plan_selection(rows, dict(SVC_INV), 1.0)
    assert plan.indexes == [1] and plan.ref_used == SES


def test_service_without_ses_stops():
    with pytest.raises(MiroDataError, match="Service Entry Sheet"):
        plan_selection([MiroRow(0, po="7100017346", ref_doc="5000343156", amount=1.0)], dict(SVC_INV, service_entry_sheet=""), 1.0)


def test_service_amount_is_the_sum_of_all_lines():
    rows = [MiroRow(0, po="7100017346", ref_doc=SES, amount=400000.0)]
    with pytest.raises(MiroDataError, match="taxable|total"):
        plan_selection(rows, dict(SVC_INV), 1.0)


def test_service_withholding_tax_is_194c_only():
    from miro.matching import wht_code
    assert wht_code(SVC_INV) == "194C"
    assert wht_code({"po_number": "8300000001"}) == "194C"
    assert wht_code({"po_number": "5100000001"}) == "194Q" and wht_code({"po_number": "6100000001"}) == "194Q"


def test_invoice_type_from_po_doc_type_beats_po_series():
    from miro.matching import is_subcontract, wht_code
    inv = {"po_number": "5100000001", "invoice_type": "SUBCONTRACT"}      # ZSCN PO with a 51 number
    assert is_subcontract(inv) and wht_code(inv) == "194C"
    inv = {"po_number": "8300000001", "invoice_type": "MATERIAL"}
    assert not is_subcontract(inv) and wht_code(inv) == "194Q"
    assert is_service({"po_number": "5100000001", "invoice_type": "SERVICE"})
