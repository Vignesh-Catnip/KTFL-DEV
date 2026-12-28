"""Dec-25 fixes: complete-read detection, proven amount corrections, any PO series, SQL GRN / PO confirm, SAP tax code."""
from sqlalchemy import create_engine, text

from app.services import gst, validate as V
from app.services.pipeline import _reconcile_amounts
from app.services.sapconfirm import confirm_grn_po, own_rows, ref_grns
from app.services.textutil import is_ktfl_po
from app.services.vlm import adapt_invoice, is_complete


def rows(*a):
    return [{"amount": x, "item": f"r{i}", "quantity": 0} for i, x in enumerate(a)]


def test_complete_read():
    d = {"lines": rows(2518187, 167122, 43286, 171411), "subtotal": 2900006, "cgst": 261001, "sgst": 261001, "total": 3422008}
    assert is_complete(d)
    assert not is_complete(dict(d, lines=rows(2518187, 167122)))
    freight = rows(31000, 29067, 2000, 27258, 2000, 31093, 2000, 400)
    assert is_complete({"lines": freight, "total": 124818})
    assert not is_complete({"lines": freight[:6], "total": 124818})


def test_igst_put_in_cgst_box_is_moved():
    h = {"gstin": "36AAACG7398C1ZI", "subtotal": 8374105.65, "cgst": 1507339.02, "sgst": 0.33, "igst": 0, "total": 9881445.0}
    _reconcile_amounts(h, rows(8374105.65))
    assert (h["igst"], h["cgst"], h["sgst"], h["round_off"]) == (1507339.02, 0, 0, 0.33)
    h = {"gstin": "36AAACG7398C1ZI", "subtotal": 7258113.46, "cgst": 1306460.42, "sgst": 1306460.42, "igst": 0,
         "round_off": 0.12, "total": 8564574.0}
    _reconcile_amounts(h, rows(7258113.46))
    assert h["igst"] == 1306460.42 and h["cgst"] == 0


def test_taxable_read_as_total_is_fixed_only_when_proven():
    h = {"gstin": "32AAACH1201R1ZW", "subtotal": 9454675.65, "igst": 1442238.66, "total": 9454675.65}
    _reconcile_amounts(h, rows(3859134.38, 4153302.61))
    assert h["subtotal"] == 8012436.99
    h = {"gstin": "", "subtotal": 0, "total": 124818}
    _reconcile_amounts(h, rows(120818))                      # rows missing -> nothing is made up
    assert h["subtotal"] == 0


def test_any_po_series_but_not_phone_or_grn():
    for po in ("5100002266", "7100017260", "8300000123", "9100000123", "4500012345", "7500001234"):
        assert is_ktfl_po(po), po
    for n in ("9850737351", "7020069608", "5000343559"):
        assert not is_ktfl_po(n), n
    assert "9100000123" in adapt_invoice({"handwritten_references": "PO 9100000123"})["po_number"]


class Gw:
    def __init__(self):
        self.e = create_engine("sqlite://")
        self.c = self.e.connect()
        self.c.execute(text("ATTACH ':memory:' AS dbo"))
        self.c.execute(text("CREATE TABLE dbo.EKBE (EBELN, EBELP, BELNR, GJAHR, BUZEI, BEWTP, BWART, LFBNR, LFGJA, BUDAT,"
                            " WERKS, XBLNR, MENGE, DMBTR, WRBTR, MWSKZ)"))

    def add(self, po, grn, inv, amt):
        self.c.execute(text("INSERT INTO dbo.EKBE (EBELN, EBELP, BELNR, BEWTP, BWART, XBLNR, DMBTR, MENGE) VALUES "
                            "(:p, '00010', :g, 'E', '101', :i, :a, 1)"), {"p": po, "g": grn, "i": inv, "a": amt})

    def rows(self, sql, **kw):
        return [dict(r._mapping) for r in self.c.execute(text(sql), kw)]

    def mandt(self, a):
        return ""

    def hsn_columns(self):
        return {"EKPO": []}


def test_grn_from_handwriting_and_po_from_sql():
    gw = Gw()
    gw.add("7100017260", "5000344066", "SE/26-27/236", 1172586.10)
    h = {"grn_number": "5000540001", "po_number": "", "invoice_number": "SE/26-27/236", "subtotal": 1172586.10,
         "handwritten_references": "5000344066, PO 7100017260"}
    confirm_grn_po(gw, h, rows(1172586.10))
    assert (h["grn_number"], h["po_number"]) == ("5000344066", "7100017260")
    assert ref_grns(h) == ["5000344066"]


def test_wrong_po_replaced_by_the_grn_po_that_fits():
    gw = Gw()
    gw.add("5100002266", "5000355561", "GB26Y-03682", 8374105.65)
    gw.add("5100009999", "5000355561", "OTHER", 100)
    h = {"grn_number": "5000355561", "po_number": "5100002223", "invoice_number": "GB26Y-03682", "subtotal": 8374105.65}
    confirm_grn_po(gw, h, rows(8374105.65))
    assert h["po_number"] == "5100002266"
    h = {"grn_number": "5000355561", "po_number": "5100002223", "invoice_number": "X", "subtotal": 5}
    confirm_grn_po(gw, h, rows(5))
    assert h["po_number"] == "5100002223"                    # no evidence -> not changed


def test_only_this_invoices_rows_of_a_shared_grn():
    r = [{"XBLNR": "A1"}, {"XBLNR": "B2"}]
    assert own_rows(r, "a1") == r[:1] and own_rows(r, "zz") == r


def test_sap_tax_code_only_when_taxable_agrees(db):
    base = {"sap_tax_code": "I8", "grn_amount": 100000.0, "subtotal": 100000.0, "gst_tax_code": "", "tax_code": "",
            "field_sources": {}}
    h = dict(base, field_sources={})
    gst._sap_tax_fallback(db, h, [])
    assert h["gst_tax_code"] == "I8" and h["tax_code_match"] is True
    h = dict(base, subtotal=90000.0, field_sources={})
    gst._sap_tax_fallback(db, h, [])
    assert h["gst_tax_code"] == ""


def test_review_flags_proven_elsewhere_are_dropped():
    h = {"po_in_sap": True, "grn_in_sap": True, "gstin": "27AABCK0618A1Z7", "subtotal": 100.0, "igst": 18.0, "total": 118.0}
    assert V._flag_proven("po_number", "faint", h, [])
    assert V._flag_proven("cgst", "not printed", h, [])
    assert V._flag_proven("subtotal", "faint", h, rows(100))
    assert not V._flag_proven("subtotal", "faint", h, rows(60))
    assert not V._flag_proven("invoice_number", "blurred digit", h, [])
