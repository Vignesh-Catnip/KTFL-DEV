"""Dec-2026 SAP MIRO rules: INR only, EKKO.BSART mapping (yellow = pending), EKBE 102 rule, service invoices (SES, one amount)."""
import json
import re

from app.config import get_settings
from app.services import policy, sap
from app.services.normalize import new_header
from app.services.textutil import is_service_invoice_po, is_valid_po, norm_key
from app.services.validate import validate


def _row(po, grn, bwart="101", lfbnr="", bewtp="E", dmbtr=1000.0, belnr=None, inv="INV-1", item="00010"):
    return {"EBELN": po, "EBELP": item, "BELNR": belnr or grn, "GJAHR": "2026", "BUZEI": "0001", "BEWTP": bewtp, "BWART": bwart,
            "LFBNR": lfbnr, "LFGJA": "2026", "BUDAT": "2026-08-17", "WERKS": "2001", "XBLNR": inv, "MENGE": 1.0,
            "DMBTR": dmbtr, "WRBTR": dmbtr, "MWSKZ": None}


class Gw:
    def __init__(self, ekbe, bsart="NB", ekpo=None):
        self.ekbe, self.bsart, self.ekpo, self.tables = ekbe, bsart, ekpo or [], []

    def mandt(self, a): return ""
    def hsn_columns(self): return {"MSEG": [], "EKPO": []}

    def rows(self, sql, **p):
        t = re.search(r"FROM dbo\.(\w+)", sql).group(1).upper()
        self.tables.append(t)
        if t == "EKKO":
            return [{"EBELN": p["po"], "BSART": self.bsart}] if self.bsart is not None else []
        if t == "EKBE":
            out = self.ekbe
            if "po" in p: out = [r for r in out if r["EBELN"] == p["po"]]
            if "inv" in p: out = [r for r in out if norm_key(r["XBLNR"]) == p["inv"] and r["BEWTP"] == "E" and r["BWART"] == "101"]
            return list(out)
        if t == "EKPO":
            return [r for r in self.ekpo if r["EBELN"] in p["pos"]] if "pos" in p else list(self.ekpo)
        raise AssertionError(t)


def _mapfile(tmp_path, monkeypatch, types):
    f = tmp_path / "map.json"
    f.write_text(json.dumps({"doc_types": types}))
    monkeypatch.setattr(get_settings(), "po_doc_type_file", str(f), raising=False)
    policy._MAP_CACHE.update(path=None, mtime=None, data=None)


# ---------------------------------------------------------------------------------------------------- currency
def test_currency_inr_only():
    assert policy.currency_exception({"currency": "INR"}) is None
    assert policy.currency_exception({"currency": ""}) is None
    assert policy.currency_exception({"currency": "Rs."}) is None
    r = policy.currency_exception({"currency": "USD"})
    assert r and r[0] == "currency_not_inr"


# ---------------------------------------------------------------------------------------------------- BSART
def test_bsart_mapping_confirmed_pending_unknown(tmp_path, monkeypatch):
    _mapfile(tmp_path, monkeypatch, {"NB": {"status": "confirmed"}, "ZP": {"status": "pending"}})
    h = {"po_number": "5100000001"}
    assert policy.bsart_exception(h, "NB") is None
    assert policy.bsart_exception(h, "ZP")[0] == "po_doc_type_pending"
    assert policy.bsart_exception(h, "XX")[0] == "po_doc_type_not_allowed"
    assert policy.bsart_exception(h, "")[0] == "po_doc_type_unreadable"


def test_bsart_off_without_mapping(monkeypatch):
    monkeypatch.setattr(get_settings(), "po_doc_type_file", "", raising=False)
    policy._MAP_CACHE.update(path=None, mtime=None, data=None)
    gw = Gw([], bsart="ZZ")
    h = {"po_number": "5100000001", "grn_number": ""}
    exc, notes = policy.sap_policy_exception(gw, h)
    assert exc is None and h["po_doc_type"] == "ZZ" and "not validated" in " ".join(notes)


def test_sap_policy_bsart_not_allowed_and_reads_only_ekko_ekbe(tmp_path, monkeypatch):
    _mapfile(tmp_path, monkeypatch, {"NB": {"status": "confirmed"}})
    gw = Gw([_row("5100000001", "5000000001")], bsart="ZZ")
    exc, _ = policy.sap_policy_exception(gw, {"po_number": "5100000001", "grn_number": "5000000001"})
    assert exc[0] == "po_doc_type_not_allowed"
    assert set(gw.tables) <= {"EKKO", "EKBE"}


# ---------------------------------------------------------------------------------------------------- EKBE 102
def test_ekbe_reference_twice_with_102_other_belnr_is_exception():
    rows = [_row("P", "5000000001", lfbnr=""), _row("P", "5000000001", belnr="4900000009", bwart="102", lfbnr="5000000001"),
            _row("P", "5000000001", belnr="5105600001", bwart="", bewtp="Q", lfbnr="5000000001")]
    assert policy.evaluate_references(rows, "5000000001")["ok"] is False


def test_ekbe_reference_twice_no_102_is_fine():
    rows = [_row("P", "5000000001"), _row("P", "5000000001", belnr="5105600001", bwart="", bewtp="Q", lfbnr="5000000001"),
            _row("P", "5000000001", belnr="4900000009", bwart="543", bewtp="O", lfbnr="5000000001")]
    assert policy.evaluate_references(rows, "5000000001")["ok"] is True


def test_ekbe_service_entry_sheet_reversal():
    rows = [_row("P", "5000000001", lfbnr="2000042605"), _row("P", "5000000007", belnr="5000000007", bwart="102", lfbnr="2000042605")]
    r = policy.evaluate_references(rows, "5000000001", "2000042605")
    assert not r["ok"] and "Service Entry Sheet" in r["message"]


# ---------------------------------------------------------------------------------------------------- service
SVC_PO, SVC_GRN, SES = "7100017346", "5000343156", "2000042605"


def _svc_h(**kw):
    h = new_header("MPI.pdf")
    h.update({"invoice_number": "45/2026-27", "po_number": SVC_PO, "grn_number": SVC_GRN, "subtotal": 461746.48, "total": 544860.48,
              "cgst": 41557.0, "sgst": 41557.0, "gstin": "27ALLPR0998Q1ZW", "vendor": "EXCELLENCE NDT", "invoice_date": "31.07.2026",
              "hsn_sac": "998599", "currency": "INR"})
    h.update(kw)
    return h


SVC_LINES = [{"item": "MPI bill", "quantity": 1, "amount": 435686.48, "hsn_sac": "998599"},
             {"item": "Miscellaneous allowance", "quantity": 1, "amount": 6060.0, "hsn_sac": "998599"},
             {"item": "MPI machine rent", "quantity": 1, "amount": 20000.0, "hsn_sac": "998599"}]


def test_service_po_series():
    assert is_valid_po(SVC_PO) and is_service_invoice_po(SVC_PO) and is_service_invoice_po("8100000001")
    assert not is_service_invoice_po("5100000001") and not is_service_invoice_po("8300000001")


def test_service_enrich_one_consolidated_amount_and_ses():
    gw = Gw([_row(SVC_PO, SVC_GRN, lfbnr=SES, dmbtr=461746.48)])
    h, lines = _svc_h(), [dict(l) for l in SVC_LINES]
    notes = sap.sap_enrich(gw, h, lines)
    assert h["service_entry_sheet"] == SES and h["grn_in_sap"] and h["grn_amount"] == 461746.48
    assert h["line_mismatches"] == []                                  # never line by line
    assert any("Service amount OK" in n for n in notes)
    assert set(gw.tables) <= {"EKBE", "EKPO"}
    validate(h, lines)
    assert not [i for i in h["issues"] if i["code"] in ("SERVICE_AMOUNT_MISMATCH", "SERVICE_SES_MISSING", "GRN_VALUE_MISMATCH")]


def test_service_amount_mismatch_and_missing_ses_flagged():
    gw = Gw([_row(SVC_PO, SVC_GRN, lfbnr="", dmbtr=400000.0)])
    h, lines = _svc_h(), [dict(l) for l in SVC_LINES]
    sap.sap_enrich(gw, h, lines)
    validate(h, lines)
    codes = {i["code"] for i in h["issues"]}
    assert "SERVICE_AMOUNT_MISMATCH" in codes and "SERVICE_SES_MISSING" in codes
    assert h["service_entry_sheet"] == ""                                # never guessed


def test_service_grn_not_guessed_when_ambiguous():
    gw = Gw([_row(SVC_PO, "5000000001", lfbnr=SES, dmbtr=461746.48, inv="X"), _row(SVC_PO, "5000000002", lfbnr="2000000002", dmbtr=461746.48, inv="Y")])
    h, lines = _svc_h(grn_number=""), [dict(l) for l in SVC_LINES]
    sap.sap_enrich(gw, h, lines)
    assert h["grn_number"] == "" and h["grn_ambiguous"]


def test_real_business_list_confirmed_and_pending(monkeypatch):
    from pathlib import Path
    f = Path(__file__).resolve().parents[1] / "data" / "po_doc_types.json"
    monkeypatch.setattr(get_settings(), "po_doc_type_file", str(f), raising=False)
    policy._MAP_CACHE.update(path=None, mtime=None, data=None)
    h = {"po_number": "5100000001"}
    for ok in ("ZRDO", "ZDOM", "ZSCN", "ZCAP", "ZTRF"):
        assert policy.bsart_exception(h, ok) is None
    assert policy.bsart_exception(h, "ZSER") is None and policy.bsart_exception(h, "ZCAS") is None   # service types confirmed by the business
    assert policy.bsart_exception(h, "NB")[0] == "po_doc_type_not_allowed"


def test_whatever_po_comes_the_document_type_decides_the_invoice_type(tmp_path, monkeypatch):
    _mapfile(tmp_path, monkeypatch, {"ZRDO": {"status": "confirmed", "type": "MATERIAL"}, "ZSCN": {"status": "confirmed", "type": "SUBCONTRACT"},
                                      "ZSER": {"status": "confirmed", "type": "SERVICE"}})
    for bsart, want in (("ZRDO", "MATERIAL"), ("ZSCN", "SUBCONTRACT"), ("ZSER", "SERVICE")):
        h = {"po_number": "5100000001"}                           # same 51 PO number, the document type differs
        policy.resolve_type(Gw([], bsart=bsart), h)
        assert h["po_doc_type"] == bsart and policy.invoice_type(h) == want
    h = {"po_number": "8300000001"}                               # type not readable -> PO series fallback
    policy.resolve_type(Gw([], bsart=None), h)
    assert policy.invoice_type(h) == "SUBCONTRACT"


def test_service_flow_runs_for_a_zser_po_with_any_number():
    gw = Gw([_row("5100000009", SVC_GRN, lfbnr=SES, dmbtr=461746.48)])
    h, lines = _svc_h(po_number="5100000009", invoice_type="SERVICE"), [dict(l) for l in SVC_LINES]
    sap.sap_enrich(gw, h, lines)
    assert h["service_entry_sheet"] == SES
