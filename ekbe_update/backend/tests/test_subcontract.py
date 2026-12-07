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


def test_po_series():
    assert is_subcontract_po("8300005349") and is_processable_po("8300005349")
    assert is_material_po("5100002351") and is_material_po("6100019846") and not is_subcontract_po("5100002351")
    assert is_service_po("8100007531") and is_service_po("8200000001")        # 81 / 82 stay blocked
    assert not is_service_po("8300005349")                                   # 83 is no longer blocked
    assert not is_processable_po("8100007531")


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


def test_material_and_service_unchanged():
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
