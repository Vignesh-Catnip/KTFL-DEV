"""PO series 83 (subcontract): EKBE GRN check, default HSN, PO routing. Material (51/61) behaviour must not change."""
from app.config import get_settings
from app.services import subcontract as sc
from app.services.textutil import is_material_po, is_processable_po, is_service_po, is_subcontract_po
from app.services.validate import validate

# the EKBE screen the customer sent: GRN 5000194256 appears once; GRN 5000213192 is referenced twice and the
# second row (material document 5000213457) is movement type 102 = reversal
EKBE = [
    {"BELNR": "5000194256", "BEWTP": "E", "BWART": "101", "LFBNR": "5000194256", "GJAHR": "2026", "BUZEI": "0001"},
    {"BELNR": "5000194261", "BEWTP": "E", "BWART": "101", "LFBNR": "5000194261", "GJAHR": "2026", "BUZEI": "0001"},
    {"BELNR": "5000213192", "BEWTP": "E", "BWART": "101", "LFBNR": "5000213192", "GJAHR": "2026", "BUZEI": "0001"},
    {"BELNR": "5000213457", "BEWTP": "E", "BWART": "102", "LFBNR": "5000213192", "GJAHR": "2026", "BUZEI": "0001"},
    {"BELNR": "5000999999", "BEWTP": "Q", "BWART": "101", "LFBNR": "5000999999", "GJAHR": "2026", "BUZEI": "0001"},  # invoice receipt (not E)
]


def test_po_series(monkeypatch):
    from app.config import get_settings
    assert is_subcontract_po("8300005349") and is_processable_po("8300005349")
    assert is_material_po("5100002351") and is_material_po("6100019846") and not is_subcontract_po("5100002351")
    # every series is allowed by default: 81 / 82 / 21 ... (51, 61, 83 and others)
    assert is_processable_po("8100007531") and is_processable_po("2100000122") and not is_service_po("8100007531")
    assert not is_processable_po("5000355461")                               # a GRN (50...) is never a PO
    assert not is_processable_po("9876543210")                               # phone-like number
    monkeypatch.setattr(get_settings(), "blocked_po_series", "81,82")        # the old rule is one setting away
    assert is_service_po("8100007531") and is_service_po("8200000001") and not is_service_po("8300005349")
    assert not is_processable_po("8100007531")
    monkeypatch.setattr(get_settings(), "blocked_po_series", "")
    monkeypatch.setattr(get_settings(), "po_series", "51,61,83")             # only the listed series
    assert is_processable_po("5100002351") and is_processable_po("8300005349") and not is_processable_po("2100000122")


def test_ekbe_rules():
    assert sc.evaluate_ekbe(EKBE, "5000194256")["ok"]                        # once -> proceed
    r = sc.evaluate_ekbe(EKBE, "5000213192")                                 # twice, second is 102 -> exception
    assert not r["ok"] and r["code"] == "SUBCON_GRN_REVERSED" and "5000213457" in r["message"]
    r = sc.evaluate_ekbe(EKBE, "5000111111")                                 # not a 101 / E row of this PO
    assert not r["ok"] and r["code"] == "SUBCON_GRN_NOT_IN_EKBE"
    assert not sc.evaluate_ekbe(EKBE, "5000999999")["ok"]                    # history category Q is not a goods receipt
    twice_ok = EKBE[:1] + [{"BELNR": "5000194300", "BEWTP": "E", "BWART": "101", "LFBNR": "5000194256", "GJAHR": "2026"}]
    assert sc.evaluate_ekbe(twice_ok, "5000194256")["ok"]                    # twice but no 102 -> not stopped


class Gw:
    def __init__(self, rows=None, boom=False): self.rows_, self.boom, self.sql = rows or [], boom, ""
    def mandt(self, a): return ""
    def rows(self, sql, **p):
        self.sql = sql
        if self.boom:
            raise RuntimeError("no EKBE")
        return [r for r in self.rows_]


def test_check_ekbe_only_for_83():
    h = {"po_number": "5100002351", "grn_number": "5000213192"}
    assert sc.check_ekbe(Gw(EKBE), h) == [] and "ekbe_check" not in h        # material: untouched
    h = {"po_number": "8300005349", "grn_number": "5000213192"}
    gw = Gw(EKBE)
    sc.check_ekbe(gw, h)
    assert "EKBE" in gw.sql and h["ekbe_check"]["code"] == "SUBCON_GRN_REVERSED"
    h = {"po_number": "8300005349", "grn_number": "5000194256"}
    sc.check_ekbe(Gw(EKBE), h)
    assert h["ekbe_check"]["ok"]
    h = {"po_number": "8300005349", "grn_number": "5000194256"}
    sc.check_ekbe(Gw(boom=True), h)
    assert not h["ekbe_check"]["checked"] and h["ekbe_check"]["code"] == "SUBCON_EKBE_NOT_CHECKED"


def test_default_hsn_from_env(monkeypatch):
    h = {"po_number": "8300005349", "hsn_sac": "7318", "field_sources": {}}
    lines = [{"hsn_sac": "7318"}, {"hsn_sac": ""}]
    assert sc.apply_default_hsn(h, lines) and h["hsn_sac"] == "998898" and {l["hsn_sac"] for l in lines} == {"998898"}
    m = {"po_number": "5100002351", "hsn_sac": "7318"}
    ml = [{"hsn_sac": "7318"}]
    assert not sc.apply_default_hsn(m, ml) and m["hsn_sac"] == "7318" and ml[0]["hsn_sac"] == "7318"   # material untouched
    monkeypatch.setenv("SUBCONTRACT_DEFAULT_HSN", "999999")
    from app.config import reset_settings_cache
    reset_settings_cache()
    try:
        assert sc.default_hsn() == "999999"
    finally:
        monkeypatch.delenv("SUBCONTRACT_DEFAULT_HSN")
        reset_settings_cache()


def _inv(po, **kw):
    h = {"invoice_number": "INV1", "invoice_date": "01.09.2026", "vendor": "V", "gstin": "27AABCK0618A1Z7",
         "po_number": po, "grn_number": "5000213192", "sap_checked": True, "field_sources": {},
         "hsn_sac": "7318", "subtotal": 100.0, "total_tax": 18.0, "total": 118.0, "cgst": 9.0, "sgst": 9.0, "igst": 0.0,
         "sap_hsn": "9999"}
    h.update(kw)
    return h, [{"item": "x", "hsn_sac": "7318", "amount": 100.0, "quantity": 1}]


def test_validate_83():
    # reversed GRN -> BLOCKED (goes to the ocr_error exception folder, never posted)
    h, l = _inv("8300005349", ekbe_check={"checked": True, "ok": False, "code": "SUBCON_GRN_REVERSED", "message": "reversed"})
    validate(h, l)
    assert h["queue"] == "BLOCKED" and any(i["code"] == "SUBCON_GRN_REVERSED" for i in h["issues"])
    # good GRN -> default HSN, no HSN mismatch against SAP, not blocked by the PO series
    h, l = _inv("8300005349", ekbe_check={"checked": True, "ok": True, "code": "", "message": "ok"})
    validate(h, l)
    codes = {i["code"] for i in h["issues"]}
    assert h["hsn_sac"] == "998898" and l[0]["hsn_sac"] == "998898"
    assert not codes & {"SERVICE_PO_NOT_ALLOWED", "HSN_MISMATCH", "SUBCON_GRN_REVERSED", "SUBCON_EKBE_NOT_CHECKED"}
    # EKBE could not be read -> not posted blindly
    h, l = _inv("8300005349", ekbe_check={"checked": False, "ok": False, "code": "SUBCON_EKBE_NOT_CHECKED", "message": "x"})
    validate(h, l)
    assert any(i["code"] == "SUBCON_EKBE_NOT_CHECKED" for i in h["issues"]) and h["queue"] != "MATCHED"


def test_material_and_service_unchanged(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "blocked_po_series", "81,82")       # service POs stay blocked when the series is listed
    h, l = _inv("5100002351")
    validate(h, l)
    assert h["hsn_sac"] == "7318" and not any(i["code"].startswith("SUBCON") for i in h["issues"])
    h, l = _inv("8100007531")
    validate(h, l)
    assert h["queue"] == "BLOCKED" and any(i["code"] == "SERVICE_PO_NOT_ALLOWED" for i in h["issues"])


# real EKBE rows of PO 8300005096 (customer data): the GRN row 101/E, and the component consumption row 543/O that
# carries the same GRN in LFBNR - appears twice, but the second is not a 102 -> must pass
REAL = [
    {"BELNR": "5000342189", "BUZEI": "0001", "BEWTP": "E", "BWART": "101", "LFBNR": "5000342189", "GJAHR": "2026"},
    {"BELNR": "5000342189", "BUZEI": "0002", "BEWTP": "O", "BWART": "543", "LFBNR": "5000342189", "GJAHR": "2026"},
]


def test_real_sample_543_second_row_passes():
    r = sc.evaluate_ekbe(REAL, "5000342189")
    assert r["ok"], r
    rev = REAL + [{"BELNR": "5000342200", "BUZEI": "0001", "BEWTP": "E", "BWART": "102", "LFBNR": "5000342189", "GJAHR": "2026"}]
    assert sc.evaluate_ekbe(rev, "5000342189")["code"] == "SUBCON_GRN_REVERSED"
    assert sc.evaluate_ekbe([dict(r, BWART="102") if r["BEWTP"] == "E" else r for r in REAL], "5000342189")["code"] == "SUBCON_GRN_NOT_IN_EKBE"


def test_lebnr_alias_and_sql_has_no_bewtp_filter():
    alias = [{"BELNR": "1", "BEWTP": "E", "BWART": "101", "LEBNR": "1"},
             {"BELNR": "2", "BEWTP": "E", "BWART": "102", "LEBNR": "1"}]
    assert sc.evaluate_ekbe(alias, "1")["code"] == "SUBCON_GRN_REVERSED"
    gw, h = Gw(REAL), {"po_number": "8300005096", "grn_number": "5000342189"}
    sc.check_ekbe(gw, h)
    assert "LFBNR" in gw.sql and "BEWTP =" not in gw.sql and h["ekbe_check"]["ok"]


# ---- 83 series: EKBE is the ONLY SAP table read -------------------------------------------------------------
from app.services import sap as sapmod


class SqlGw:
    grn_types = ("101", "105")
    def __init__(self, rows=None, boom=False, ekpo=None): self.rows_, self.boom, self.sqls, self.ekpo = rows or [], boom, [], ekpo or []
    def mandt(self, a): return ""
    def hsn_columns(self): raise AssertionError("HSN columns (MSEG/EKPO) must not be read for 83")
    def rows(self, sql, **p):
        self.sqls.append(sql)
        if self.boom: raise RuntimeError("down")
        if "dbo.EKPO" in sql:
            return [{"EBELN": p["po"], "EBELP": "00010", "MWSKZ": "I3"}]
        if "dbo.EKPO" in sql: return self.ekpo
        return [dict(r, EBELN=p["po"], WERKS="2028", BUDAT="2026-08-04") for r in self.rows_]


def _h(po="8300005096", grn="5000342189"):
    return {"po_number": po, "grn_number": grn, "invoice_number": "X1", "field_sources": {}, "subtotal": 100.0,
            "multi_po_flag": False}


def test_83_reads_only_ekbe():
    gw, h = SqlGw([dict(r, MWSKZ="I3") for r in REAL]), _h()      # tax code present in EKBE -> EKPO is not needed
    notes = sapmod.sap_enrich(gw, h, [])
    assert "EKBE" in gw.sqls[0] and len(gw.sqls) == 2
    assert not any(t in " ".join(gw.sqls) for t in ("MSEG", "EKKO"))
    assert [q for q in gw.sqls if "EKPO" in q] and h["sap_tax_code"] == "I3"      # tax code only from EKPO
    assert h["po_in_sap"] and h["grn_in_sap"] and h["plant_code"] == "2028" and h["grn_date"] == "04.08.2026"
    assert h["ekbe_check"]["ok"] and h["sap_mismatches"] == [] and h["line_mismatches"] == []


def test_83_validation_issues_come_from_ekbe_only():
    h = _h()
    sapmod.sap_enrich(SqlGw([r for r in REAL if r["BEWTP"] == "E"]
                            + [{"BELNR": "5000342200", "BUZEI": "1", "BEWTP": "E", "BWART": "102", "LFBNR": "5000342189", "GJAHR": "2026"}]), h, [])
    codes = {i["code"] for i in validate(h, [])["issues"]}
    assert "SUBCON_GRN_REVERSED" in codes and "GRN_NOT_IN_SAP" not in codes and "PO_NOT_IN_SAP" not in codes
    h = _h()
    sapmod.sap_enrich(SqlGw(boom=True), h, [])
    codes = {i["code"] for i in validate(h, [])["issues"]}
    assert "SUBCON_EKBE_NOT_CHECKED" in codes and "PO_NOT_IN_SAP" not in codes and "SAP_NOT_CHECKED" not in codes
    h = _h()
    sapmod.sap_enrich(SqlGw([]), h, [])                                   # PO has no EKBE rows at all
    codes = {i["code"] for i in validate(h, [])["issues"]}
    assert {"PO_NOT_IN_SAP", "SUBCON_GRN_NOT_IN_EKBE"} <= codes


def test_83_grn_found_from_ekbe_when_not_on_invoice():
    rows = [{"BELNR": "5000000001", "BUZEI": "1", "BEWTP": "E", "BWART": "101", "LFBNR": "5000000001", "XBLNR": "OTHER/1", "DMBTR": "500", "MENGE": "5"},
            {"BELNR": "5000342189", "BUZEI": "1", "BEWTP": "E", "BWART": "101", "LFBNR": "5000342189", "XBLNR": "26-27/TX0941", "DMBTR": "40560", "MENGE": "24"},
            {"BELNR": "5000342189", "BUZEI": "2", "BEWTP": "O", "BWART": "543", "LFBNR": "5000342189", "XBLNR": "26-27/TX0941", "DMBTR": "60348.24", "MENGE": "0"}]
    h = _h(grn="")
    h.update(invoice_number="26-27/TX0941", subtotal=40560.0)
    sapmod.sap_enrich(SqlGw(rows), h, [{"amount": 40560.0, "quantity": 24.0, "item": "x"}])
    assert h["grn_number"] == "5000342189" and h["field_sources"]["grn_number"] == "SAP_EKBE" and h["ekbe_check"]["ok"]
    # typed GRN is never replaced
    h = _h(grn="5000000001"); h.update(invoice_number="26-27/TX0941", subtotal=40560.0)
    sapmod.sap_enrich(SqlGw(rows), h, [], allow_grn_switch=False)
    assert h["grn_number"] == "5000000001"
    # a cancelled GRN is never offered; nothing fits -> stays empty
    rev = [dict(rows[1]), {"BELNR": "5000342300", "BEWTP": "E", "BWART": "102", "LFBNR": "5000342189", "DMBTR": "-40560"}]
    h = _h(grn=""); h.update(invoice_number="Z", subtotal=1.0)
    sapmod.sap_enrich(SqlGw(rev), h, [])
    assert h["grn_number"] == ""


def test_83_snapshot_feeds_match_details():
    gw, h = SqlGw([dict(r, MWSKZ="I3", DMBTR="40560.00") for r in REAL]), _h()
    sapmod.sap_enrich(gw, h, [])
    snap = h["sap_snapshot"]
    assert snap["po"]["EBELN"] == "8300005096" and snap["gr_value"] == 40560.0 and snap["gr_tax_code"] == "I3"
    assert snap["gr_rows"][0]["WERKS"] == "2028" and h["grn_in_sap"]


def test_83_tax_code_from_ekpo_when_ekbe_is_null_and_lines_and_value_from_ekbe():
    rows = [dict(r, MWSKZ=None, DMBTR="40560.00", MENGE="24.000", EBELP="00010") for r in REAL]
    gw = SqlGw(rows, ekpo=[{"EBELP": "00010", "MWSKZ": "I3"}])
    h = _h(); h["subtotal"] = 40560.0
    lines = [{"item": "ROTOR SHAFT", "quantity": 24.0, "rate": 1690.0, "amount": 40560.0}]
    sapmod.sap_enrich(gw, h, lines)
    assert h["sap_tax_code"] == "I3" and h["field_sources"]["sap_tax_code"] == "SAP_EKPO"
    assert h["grn_amount"] == 40560.0                                  # E/101 row only, the 543/O row is not counted
    assert h["line_mismatches"] == [] and lines[0]["gr_quantity"] == 24.0 and lines[0]["gr_amount"] == 40560.0
    # wrong quantity / amount on the invoice -> mismatch, shown with the GR figures
    lines = [{"item": "ROTOR SHAFT", "quantity": 20.0, "rate": 1690.0, "amount": 33800.0}]
    h = _h(); h["subtotal"] = 33800.0
    sapmod.sap_enrich(SqlGw(rows, ekpo=[{"EBELP": "00010", "MWSKZ": "I3"}]), h, lines)
    assert h["line_mismatches"] and lines[0]["gr_quantity"] == 24.0
    codes = {i["code"] for i in validate(h, lines)["issues"]}
    assert "GRN_VALUE_MISMATCH" in codes


def test_83_lines_checked_against_ekbe_qty_amount():
    rows = [dict(r, DMBTR="40560.00", MENGE="24.000", EBELP="00010") for r in REAL]
    rows[1].update(DMBTR="60348.24", MENGE="0.000")                      # 543/O consumption row is never a GR row
    ok = [{"item": "WMGRI01864", "quantity": 24.0, "rate": 1690.0, "amount": 40560.0, "source": "VISION"}]
    h = _h(); h["subtotal"] = 40560.0
    sapmod.sap_enrich(SqlGw(rows), h, ok)
    assert h["grn_amount"] == 40560.0 and h["line_mismatches"] == [] and ok[0]["gr_quantity"] == 24.0 and ok[0]["line_status"] == "OK"
    bad = [{"item": "WMGRI01864", "quantity": 20.0, "rate": 1690.0, "amount": 33800.0, "source": "VISION"}]
    h = _h(); h["subtotal"] = 33800.0
    sapmod.sap_enrich(SqlGw(rows), h, bad)
    assert h["line_mismatches"] and bad[0]["gr_quantity"] == 24.0
    codes = {i["code"] for i in validate(h, bad)["issues"]}
    assert "GRN_VALUE_MISMATCH" in codes and {"QTY_MISMATCH", "AMOUNT_MISMATCH"} & codes


def test_83_eight_digit_grn_is_replaced_from_ekbe_with_message():
    rows = [{"BELNR": "5000346410", "BUZEI": "1", "BEWTP": "E", "BWART": "101", "LFBNR": "5000346410",
             "XBLNR": "26-27/0375", "DMBTR": "57771", "MENGE": "630"}]
    h = _h(grn="50001457")                                              # stamp read wrongly: only 8 digits
    h.update(invoice_number="26-27/0375", subtotal=57771.0)
    notes = sapmod.sap_enrich(SqlGw(rows), h, [{"amount": 57771.0, "quantity": 630.0, "item": "x"}])
    assert h["grn_number"] == "5000346410" and h["field_sources"]["grn_number"] == "SAP_EKBE"
    assert any("not a 10-digit number" in n and "taken from SAP SQL" in n for n in notes)
    # a GRN the person typed by hand is never replaced
    h = _h(grn="50001457"); h.update(invoice_number="26-27/0375", subtotal=57771.0)
    sapmod.sap_enrich(SqlGw(rows), h, [], allow_grn_switch=False)
    assert h["grn_number"] == "50001457"


def _ekbe(belnr, ebelp, qty, amt, buzei, bewtp="E", bwart="101"):
    return {"BELNR": belnr, "EBELP": ebelp, "BUZEI": buzei, "BEWTP": bewtp, "BWART": bwart, "LFBNR": belnr,
            "MENGE": str(qty), "DMBTR": str(amt), "XBLNR": "INV/1"}


def test_83_sql_rows_split_are_added_up():
    """Invoice one line 423 / 35,532; EKBE has 3 GR rows 215 + 5 + 203 of the same PO item -> added up, matched."""
    rows = [_ekbe("5000345805", "00010", 215, 18060, "0001"), _ekbe("5000345805", "00010", 5, 420, "0003"),
            _ekbe("5000345805", "00010", 203, 17052, "0005"),
            _ekbe("5000345805", "00010", 215, 0, "0002", "O", "543")]
    h = _h(po="8300001265", grn="5000345805"); h.update(invoice_number="INV/1", subtotal=35532.0)
    sapmod.sap_enrich(SqlGw(rows), h, [{"item": "ROTOR SHAFT 1720", "quantity": 423.0, "amount": 35532.0}])
    assert h["line_mismatches"] == []


def test_83_invoice_lines_split_are_added_up():
    """Invoice 3 lines of the same item 20 + 239 + 1904 = 2163; EKBE one row 2163 -> added up, matched."""
    rows = [_ekbe("5000342643", "00010", 2163, 78949.5, "0001")]
    lines = [{"item": "WMSMC05219 PINION BORGWARNER FIN521", "quantity": 20.0, "amount": 730.0},
             {"item": "WMSMC05219 PINION BORGWARNER FIN521", "quantity": 239.0, "amount": 8723.5},
             {"item": "WMSMC05219 PINION BORGWARNER FIN521", "quantity": 1904.0, "amount": 69496.0}]
    h = _h(po="8300005234", grn="5000342643"); h.update(invoice_number="INV/1", subtotal=78949.5)
    sapmod.sap_enrich(SqlGw(rows), h, lines)
    assert h["line_mismatches"] == []


def test_83_real_difference_still_reported_and_material_unchanged():
    rows = [_ekbe("5000345805", "00010", 215, 18060, "0001")]
    h = _h(po="8300001265", grn="5000345805"); h.update(invoice_number="INV/1", subtotal=35532.0)
    sapmod.sap_enrich(SqlGw(rows), h, [{"item": "ROTOR SHAFT 1720", "quantity": 423.0, "amount": 35532.0}])
    assert h["line_mismatches"] and h["line_mismatches"][0]["code"] == "QTY_MISMATCH"
    from app.services.linematch import compare_lines
    gr = [{"MBLNR": "1", "EBELN": "x", "EBELP": "10", "MENGE": 215, "DMBTR": 18060, "SGTXT": ""},
          {"MBLNR": "1", "EBELN": "x", "EBELP": "10", "MENGE": 208, "DMBTR": 17472, "SGTXT": ""}]
    mm, _ = compare_lines([{"item": "A B C D", "quantity": 423.0, "amount": 35532.0}], gr, None)   # material: NOT added up
    assert mm


def test_printed_83_po_beats_a_handwritten_material_po():
    """DMP invoice: printed 'Buyer's Order No.' 8300008958; the model also 'saw' a handwritten 5100002448 (an example of its
    own prompt). The printed PO must win; a handwritten PO is used only when nothing is printed."""
    from app.services.vlm import adapt_invoice
    d = adapt_invoice({"po_number_raw": "8300008958", "handwritten_po_raw": "5100002448", "invoice_number": "1", "lines": []})
    assert d["po_number"] == "8300008958"
    d = adapt_invoice({"po_number_raw": "", "handwritten_po_raw": "5100002448", "invoice_number": "1", "lines": []})
    assert d["po_number"] == "5100002448"


def test_83_split_invoice_lines_with_different_text_and_heat_codes():
    rows = [_ekbe("5000342643", "00010", 2163, 78949.5, "0001"), _ekbe("5000342643", "00010", 2163, 0, "0002", "O", "543")]
    lines = [{"item": "WMSMC05219 PINION BORGWARNER FIN521 HEAT 11", "quantity": 20.0, "amount": 730.0},
             {"item": "WMSMC05219 PINION BORGWARNER FIN521 HEAT 22", "quantity": 239.0, "amount": 8723.5},
             {"item": "PINION BORGWARNER 521", "quantity": 1904.0, "amount": 69496.0}]   # text differs: still ONE GR row
    h = _h(po="8300005234", grn="5000342643"); h.update(invoice_number="INV/1", subtotal=78949.5)
    sapmod.sap_enrich(SqlGw(rows), h, lines)
    assert h["line_mismatches"] == [] and all(l["line_status"] == "OK" for l in lines)
