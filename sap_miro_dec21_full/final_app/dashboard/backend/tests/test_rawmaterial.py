"""Raw material invoices (plant 2002): SAP is read with EKBE + EKPO only. Data = the real SAP rows of the sample invoices."""
import re

from app.services import sap
from app.services.normalize import new_header
from app.services.textutil import norm_key
from app.services.validate import validate


def _gr(po, item, grn, qty, val, inv, werks="2002", bwart="101", lfbnr=None, bewtp="E"):
    return {"EBELN": po, "EBELP": item, "BELNR": grn, "GJAHR": "2026", "BUZEI": "0001", "BEWTP": bewtp, "BWART": bwart,
            "LFBNR": lfbnr or grn, "LFGJA": "2026", "BUDAT": "2026-08-17", "WERKS": werks, "XBLNR": inv, "MENGE": qty,
            "DMBTR": val, "WRBTR": val, "MWSKZ": None}


def _item(po, item, matnr, txt, qty, uom, werks="2002", tax="I3", hsn="76042930"):
    return {"EBELN": po, "EBELP": item, "TXZ01": txt, "MATNR": matnr, "WERKS": werks, "MENGE": qty, "MEINS": uom, "NETPR": 1.0,
            "PEINH": 1.0, "NETWR": 1.0, "BRTWR": 1.0, "MWSKZ": tax, "HSNP_J_1BNBM": hsn}


class Gw:
    """Tiny fake of the data lake: answers only EKBE / EKPO (a MSEG / EKKO query raises = the rule is broken)."""
    def __init__(self, ekbe, ekpo):
        self.ekbe, self.ekpo, self.tables = ekbe, ekpo, []

    def mandt(self, a): return ""
    def hsn_columns(self): return {"MSEG": [], "EKPO": ["J_1BNBM"]}

    def rows(self, sql, **p):
        t = re.search(r"FROM dbo\.(\w+)", sql).group(1).upper()
        self.tables.append(t)
        if t == "EKBE":
            out = self.ekbe
            if "grn" in p: out = [r for r in out if r["BELNR"] == p["grn"] and r["BEWTP"] == "E" and r["BWART"] == "101"]
            if "inv" in p: out = [r for r in out if norm_key(r["XBLNR"]) == p["inv"] and r["BEWTP"] == "E" and r["BWART"] == "101"]
            if "po" in p: out = [r for r in out if r["EBELN"] == p["po"]]
            return list(out)
        if t == "EKPO":
            return [r for r in self.ekpo if r["EBELN"] in p["pos"]]
        raise AssertionError(f"table {t} must not be read for a raw material invoice")


def _h(**kw):
    h = new_header("x.pdf")
    h.update({"invoice_number": "GB26Y-03682", "subtotal": 8374105.65, "po_number": "5100002266", "grn_number": "5000355461",
              "gstin": "27AAACG7398C1ZI", "vendor": "GLOBAL", "invoice_date": "18.08.2026", "total": 9881445.0, "hsn_sac": "76042930",
              "cgst": 0, "sgst": 0, "igst": 1507339.02, "freight_charge": 60330.0, "loading_packing_charge": 20110.0,
              "insurance_charge": 4022.0})
    h.update(kw)
    return h


GLOBAL_EKPO = [_item("5100002266", "00010", "R18008076D", "AA 6061 3J T6 - 76.2 DIA", 140000.0, "KG", tax="I8", hsn="72284000")]
GLOBAL_EKBE = [_gr("5100002266", "00010", "5000355461", 20110.0, 8374206.20, "GB26Y-03682")]
LINE = {"item": "Aluminium Bars & Rods", "quantity": 20110.0, "uom": "KG", "rate": 416.4, "amount": 8374105.65, "hsn_sac": "76042930"}


def test_global_aluminium_full_row_amount_matches_ekbe_and_only_ekbe_ekpo_are_read():
    gw, h, lines = Gw(GLOBAL_EKBE, GLOBAL_EKPO), _h(), [dict(LINE)]
    notes = sap.sap_enrich(gw, h, lines)
    assert set(gw.tables) <= {"EKBE", "EKPO"} and "EKBE" in gw.tables
    assert h["line_mismatches"] == [] and h["grn_in_sap"] and h["grn_amount"] == 8374206.2
    assert h["sap_tax_code"] == "I8" and h["plant_code"] == "2002" and h["sap_hsn"] == "72284000"
    assert any("EKBE + EKPO only" in n for n in notes)
    r = validate(h, lines)
    assert "AMOUNT_MISMATCH" not in [i["code"] for i in r["issues"]] and "GRN_VALUE_MISMATCH" not in [i["code"] for i in r["issues"]]


def test_po_blank_is_taken_from_ekbe_by_grn_with_message():
    gw, h, lines = Gw(GLOBAL_EKBE, GLOBAL_EKPO), _h(po_number=""), [dict(LINE)]
    notes = sap.sap_enrich(gw, h, lines)
    assert h["po_number"] == "5100002266" and h["field_sources"]["po_number"] == "SAP_EKBE"
    assert any("was NOT read from the invoice - taken from SAP SQL" in n and "Please verify" in n for n in notes)


def test_wrong_po_and_wrong_grn_are_found_by_vendor_invoice_no():
    gw, h, lines = Gw(GLOBAL_EKBE, GLOBAL_EKPO), _h(po_number="", grn_number="5000355999"), [dict(LINE)]
    notes = sap.sap_enrich(gw, h, lines)
    assert h["po_number"] == "5100002266" and h["grn_number"] == "5000355461" and h["grn_in_sap"]
    assert any("taken from SAP SQL" in n and "invoice no" in n for n in notes)


def test_mukand_three_gr_rows_one_po_misread_po_is_not_a_raw_plant_po():
    ekbe = [_gr("5100002224", "00010", "5000341294", 16.469, 4644258.0, "262700020"),
            _gr("5100002224", "00010", "5000341294", 6.164, 1738248.0, "262700020"),
            _gr("5100002224", "00010", "5000341294", 6.784, 1913088.0, "262700020")]
    ekpo = [_item("5100002224", "00010", "R16001060D", "304 KLAHS - 60 DIA", 27.88, "TO")]
    gw = Gw(ekbe, ekpo)
    h = _h(invoice_number="262700020", po_number="", grn_number="", subtotal=8302080.0, freight_charge=0, loading_packing_charge=0,
           insurance_charge=0, hsn_sac="72221112")
    lines = [{"item": "304KLAHS STAINLESS STEEL ROUNDS 060", "quantity": q, "uom": "MT", "rate": 282000.0, "amount": a, "hsn_sac": "72221112"}
             for q, a in ((16.492, 4650744.0), (6.164, 1738248.0), (6.784, 1913088.0))]
    notes = sap.sap_enrich(gw, h, lines)
    assert h["po_number"] == "5100002224" and h["grn_number"] == "5000341294"
    assert [m["code"] for m in h["line_mismatches"]] == ["QTY_MISMATCH"]          # 16.492 vs 16.469 is a real difference
    assert h["sap_hsn"] == "76042930"


def test_other_plant_stays_on_the_material_path_when_ekbe_only_is_off(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "sap_ekbe_only", False)
    ekpo = [_item("5100001212", "00010", "T15023115215D", "W360", 83.1, "KG", werks="2201")]
    gw = Gw([], ekpo)
    h = _h(po_number="5100001212", grn_number="")
    assert not sap.is_raw_material(gw, h)


def test_every_invoice_uses_ekbe_and_ekpo_only_by_default(monkeypatch):
    """raw material, material (any plant): EKBE + EKPO - MSEG / EKKO are never queried."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "sap_ekbe_only", True)
    class Spy(Gw):
        def rows(self, sql, **p):
            assert "MSEG" not in sql and "EKKO" not in sql, sql
            return super().rows(sql, **p)
    ekpo = [_item("5100001212", "00010", "T15023115215D", "W360", 83.1, "KG", werks="2201")]
    gw = Spy([], ekpo)
    h = _h(po_number="5100001212", grn_number="")
    assert sap.is_raw_material(gw, h)
    sap.sap_enrich(gw, h, [dict(LINE)])


def test_cancelled_grn_is_not_matched():
    ekbe = GLOBAL_EKBE + [_gr("5100002266", "00010", "5000355999", 20110.0, 8374206.20, "GB26Y-03682", bwart="102", lfbnr="5000355461")]
    gw, h, lines = Gw(ekbe, GLOBAL_EKPO), _h(), [dict(LINE)]
    sap.sap_enrich(gw, h, lines)
    assert not h["grn_in_sap"]


def test_grn_of_another_vendor_document_is_replaced_by_the_one_carrying_the_invoice_no():
    """Mukand case: PO / GRN misread; the GRN read belongs to vendor doc 6000054499, the invoice no is on another goods receipt."""
    ekbe = [_gr("5100002223", "00010", "5000343559", 16.469, 1000.0, "262700020"),
            _gr("5100001999", "00010", "5000341274", 5.0, 500.0, "6000054499")]
    ekpo = [_item("5100002223", "00010", "M1", "Bright bar", 100.0, "TO"), _item("5100001999", "00010", "M2", "Other", 10.0, "TO")]
    gw = Gw(ekbe, ekpo)
    h, lines = _h(invoice_number="262700020", po_number="5100001999", grn_number="5000341274", subtotal=1000.0), []
    notes = sap.sap_enrich(gw, h, lines)
    assert h["po_number"] == "5100002223" and h["grn_number"] == "5000343559"
    assert any("belongs to another vendor document" in n and "Please verify" in n for n in notes)
    assert set(gw.tables) <= {"EKBE", "EKPO"}


def test_po_and_grn_misread_but_vendor_invoice_no_is_on_one_goods_receipt():
    """Hindalco case: PO 5100001212 exists in SAP (another material), GRN 5000348152 does not -> found by the invoice no."""
    ekbe = [_gr("5100002127", "00010", "5000348815", 8009.3, 3859134.38, "KLALP2610002241"),
            _gr("5100001212", "00010", "5000300001", 10.0, 100.0, "OTHER")]
    ekpo = [_item("5100002127", "00010", "M1", "AR162", 1.0, "KG"), _item("5100001212", "00010", "M2", "W360", 1.0, "KG")]
    gw = Gw(ekbe, ekpo)
    h = _h(invoice_number="KLALP2610002241", po_number="5100001212", grn_number="5000348152", subtotal=3859134.38)
    notes = sap.sap_enrich(gw, h, [])
    assert h["po_number"] == "5100002127" and h["grn_number"] == "5000348815" and h["grn_in_sap"]
    assert any(("do not fit SAP" in n or "another vendor document" in n) and "Please verify" in n for n in notes)


def test_handwritten_po_differing_from_sap_po_is_flagged():
    from app.services.validate import validate
    gw = Gw(GLOBAL_EKBE, GLOBAL_EKPO)
    h, lines = _h(handwritten_references="PO 5100002223"), [dict(LINE, quantity=999.0)]      # lines do NOT fit the goods receipt
    h["po_hand"] = ["5100002223"]
    sap.sap_enrich(gw, h, lines)
    assert "PO_HANDWRITTEN_DIFF" in [i["code"] for i in validate(h, lines)["issues"]]
    h3, lines3 = _h(handwritten_references="PO 5100002221"), [dict(LINE)]                    # lines fit = SAP PO confirmed: hand misread
    h3["po_hand"] = ["5100002221"]
    sap.sap_enrich(gw, h3, lines3)
    assert "PO_HANDWRITTEN_DIFF" not in [i["code"] for i in validate(h3, lines3)["issues"]]
    h2, lines2 = _h(handwritten_references="PO 5100002266"), [dict(LINE)]
    sap.sap_enrich(gw, h2, lines2)
    assert "PO_HANDWRITTEN_DIFF" not in [i["code"] for i in validate(h2, lines2)["issues"]]


def test_misread_rate_is_corrected_from_the_goods_receipt():
    """KSL-2 case: quantity and amount are right (= goods receipt), the rate was misread -> no 'Quantity x rate' message."""
    ekbe = [_gr("5100002173", "00040", "5000353462", 34.05, 2832891.9, "9043043858")]
    ekpo = [_item("5100002173", "00040", "R07003048D", "42CRMO4 - 48 DIA", 500.0, "TO", tax="I8", hsn="72283029")]
    h = _h(invoice_number="9043043858", po_number="5100002173", grn_number="5000353462", subtotal=2832891.9, total=3342812.45,
           freight_charge=0.0, loading_packing_charge=0.0, insurance_charge=0.0, igst=509920.55, hsn_sac="72286099")
    line = {"item": "FFV-42CrMo4-48 ROUND", "quantity": 34.05, "uom": "TO", "rate": 38198.0, "amount": 2832891.9, "hsn_sac": "72286099"}
    notes = sap.sap_enrich(Gw(ekbe, ekpo), h, [line])
    assert line["rate"] == 83198.0 and any("rate corrected" in n for n in notes)
    assert "LINE_QTY_RATE_MISMATCH" not in [i["code"] for i in validate(h, [line])["issues"]]


def test_misread_quantity_is_fixed_by_amount_over_rate():
    from app.services.normalize import normalize
    d = {"vendor": "GLOBAL", "invoice_number": "X1", "subtotal": 3489812.19, "total": 4118000.0, "igst": 628000.0,
         "lines": [{"item": "Aluminium Bars & Rods\n1140\nLength :", "quantity": 846.5, "uom": "KG", "rate": 412.22, "amount": 3489812.19}]}
    h, lines = normalize(d, "x.pdf")
    assert lines[0]["quantity"] == 8466.0 and "\n" not in lines[0]["item"]
    assert any("quantity corrected" in n for n in h["evidence_notes"])


def test_misread_handwritten_po_is_not_a_mismatch_when_the_grn_confirms_the_sap_po():
    from app.services.validate import validate
    gw = Gw(GLOBAL_EKBE, GLOBAL_EKPO)
    h, lines = _h(handwritten_references="PO 5100002261"), [dict(LINE)]          # 5100002266 written, 6 read as 1
    h["po_hand"] = ["5100002261"]
    sap.sap_enrich(gw, h, lines)
    assert "PO_HANDWRITTEN_DIFF" not in [i["code"] for i in validate(h, lines)["issues"]]


def test_one_unit_quantity_misread_is_corrected_from_the_goods_receipt_when_the_amount_fits():
    """Global Al-2: quantity read 8465, SAP goods receipt 8466, amount 3,489,812.19 = 8466 x 412.22."""
    ekbe = [_gr("5100002266", "00010", "5000364007", 8466.0, 3489854.52, "GB26Y-03916")]
    ekpo = [_item("5100002266", "00010", "R18008076D", "AA 6061 3J T6 - 76.2 DIA", 140000.0, "KG", tax="I8", hsn="72284000")]
    h = _h(invoice_number="GB26Y-03916", po_number="5100002266", grn_number="5000364007", subtotal=3489812.19)
    line = {"item": "Aluminium Bars & Rods", "quantity": 8465.0, "uom": "KG", "rate": 412.22, "amount": 3489812.19}
    notes = sap.sap_enrich(Gw(ekbe, ekpo), h, [line])
    assert line["quantity"] == 8466.0 and any("quantity digit misread" in n for n in notes)
    assert not [m for m in h["line_mismatches"] if m.get("code") == "QTY_MISMATCH"]


def test_a_real_quantity_difference_is_not_corrected():
    """Mukand: 16.492 invoiced vs 16.469 received - the amount fits the INVOICE quantity, so it stays a mismatch."""
    ekbe = [_gr("5100002223", "00010", "5000343559", 16.469, 4644258.0, "262700020")]
    ekpo = [_item("5100002223", "00010", "R16001060D", "304 KLAHS - 60 DIA", 60.0, "TO", tax="I3", hsn="76042930")]
    h = _h(invoice_number="262700020", po_number="5100002223", grn_number="5000343559", subtotal=4650744.0)
    line = {"item": "304KLAHS", "quantity": 16.492, "uom": "MT", "rate": 282000.0, "amount": 4650744.0}
    sap.sap_enrich(Gw(ekbe, ekpo), h, [line])
    assert line["quantity"] == 16.492


def test_po_with_misread_last_digit_is_replaced_by_the_po_of_the_grn_that_fits_the_invoice():
    """Mukand (1): PO written 51/2223, read 5100002222 (a real PO of another plant); GRN 5000343559 is of PO 5100002223."""
    ekbe = [_gr("5100002223", "00010", "5000343559", 16.469, 4644258.0, "SOMETHING ELSE"),
            _gr("5100002223", "00010", "5000343559", 6.164, 1738248.0, "SOMETHING ELSE"),
            _gr("5100002223", "00010", "5000343559", 6.784, 1913088.0, "SOMETHING ELSE")]
    ekpo = [_item("5100002223", "00010", "R16001060D", "304 KLAHS - 60 DIA", 60.0, "TO"), _item("5100002222", "00010", "NMCAIF01FG", "MOULD", 1.0, "PC")]
    h = _h(invoice_number="262700020", po_number="5100002222", grn_number="5000343559", subtotal=8302080.0)
    notes = sap.sap_enrich(Gw(ekbe, ekpo), h, [])
    assert h["po_number"] == "5100002223" and h["grn_in_sap"] and h["grn_number"] == "5000343559"
    assert any("is not the PO of GRN" in n and "Please verify" in n for n in notes)
    h2 = _h(invoice_number="262700020", po_number="5100002222", grn_number="5000343559", subtotal=1000.0)       # GRN does not fit at all
    ekbe2 = [_gr("5100009999", "00010", "5000343559", 1.0, 5.0, "X")]
    sap.sap_enrich(Gw(ekbe2, ekpo), h2, [])
    assert h2["po_number"] == "5100002222"
