"""Subcontract invoices (PO series 83) - the only places where they differ from material invoices (51 / 61):

  1. GRN check in the SAP data lake table EKBE (PO history), see check_ekbe():
       - the GRN must be a material document (EKBE.BELNR) of the PO with history category E (EKBE.BEWTP)
         and movement type 101 (EKBE.BWART);
       - EKBE.LFBNR (reference document) is searched for that GRN: once = fine; a further row with movement
         type 102 (reversal) means the GRN was cancelled -> the invoice is BLOCKED (exception folder, never posted).
  2. HSN is always SUBCONTRACT_DEFAULT_HSN (.env, default 998898), whatever the invoice prints.

Everything else (extraction, other validation, the MIRO posting) is the material-invoice logic.
SAP column names used (EKBE): EBELN PO | EBELP item | BELNR material document (= GRN) | GJAHR | BEWTP history
category (screen: HCt) | BWART movement type (screen: MvT) | LFBNR reference document | LFGJA | BUDAT.
"""
from __future__ import annotations

import logging

from ..config import get_settings
from .textutil import clean, is_subcontract_po

log = logging.getLogger("clearmatch.subcontract")


def default_hsn() -> str:
    return (getattr(get_settings(), "subcontract_default_hsn", "") or "998898").strip()


def apply_default_hsn(h: dict, lines: list[dict]) -> bool:
    """83-series invoice: the HSN of the header and of every line becomes the configured default. True if changed."""
    if not is_subcontract_po(h.get("po_number")):
        return False
    hsn, changed = default_hsn(), False
    if h.get("hsn_sac") != hsn:
        h["hsn_sac"], changed = hsn, True
    for l in lines:
        if l.get("hsn_sac") != hsn:
            l["hsn_sac"], changed = hsn, True
    (h.setdefault("field_sources", {}))["hsn_sac"] = "SUBCONTRACT_DEFAULT"
    h["sap_hsn"] = ""                                            # the HSN comparison with SAP does not apply
    return changed


def evaluate_ekbe(rows: list[dict], grn: str) -> dict:
    """Pure rule check on the EKBE rows of one PO (dicts with BELNR, BEWTP, BWART, LFBNR ...)."""
    grn = clean(grn)
    e_rows = [r for r in rows if clean(r.get("BEWTP")).upper() == "E"]
    gr = [r for r in e_rows if clean(r.get("BELNR")) == grn and clean(r.get("BWART")) == "101"]
    if not gr:
        return {"ok": False, "code": "SUBCON_GRN_NOT_IN_EKBE",
                "message": f"GRN {grn} is not a goods receipt (history category E, movement type 101) of this PO in "
                           f"SAP table EKBE (MAT_DOCUMENT). Invoice cannot be posted."}
    refs = [r for r in e_rows if clean(r.get("LFBNR")) == grn]
    if len(refs) <= 1:
        return {"ok": True, "code": "", "message": f"GRN {grn}: EKBE goods receipt 101 found, referenced once - OK"}
    refs = sorted(refs, key=lambda r: (clean(r.get("GJAHR")), clean(r.get("BELNR")), clean(r.get("BUZEI"))))
    rev = [r for r in refs[1:] if clean(r.get("BWART")) == "102"]       # the second (and any later) reference row
    if rev:
        return {"ok": False, "code": "SUBCON_GRN_REVERSED",
                "message": f"GRN {grn} appears {len(refs)} times in the EKBE reference document column and the "
                           f"second row has movement type 102 (reversal, material document {clean(rev[0].get('BELNR'))}) - "
                           f"the goods receipt was cancelled. Invoice moved to the exception folder, not posted."}
    return {"ok": True, "code": "", "message": f"GRN {grn}: referenced {len(refs)} times in EKBE, no reversal (102) - OK"}


def check_ekbe(gw, h: dict) -> list[str]:
    """Runs the EKBE check for an 83-series invoice and stores the result in h['ekbe_check']. Returns audit notes."""
    if not is_subcontract_po(h.get("po_number")):
        h.pop("ekbe_check", None)
        return []
    grn = clean(h.get("grn_number"))
    if not grn:
        h["ekbe_check"] = {"checked": False, "ok": False, "code": "", "message": ""}   # the normal MISSING_GRN issue covers it
        return []
    try:
        rows = gw.rows("SELECT e.EBELN, e.EBELP, e.BELNR, e.GJAHR, e.BUZEI, e.BEWTP, e.BWART, e.LFBNR, e.LFGJA, e.BUDAT "
                       "FROM dbo.EKBE e WHERE e.EBELN = :po AND e.BEWTP = 'E'" + gw.mandt("e"), po=h["po_number"])
    except Exception as exc:                                     # table / column missing, connection lost ...
        log.warning("EKBE check failed: %s", exc)
        msg = f"EKBE (SAP) could not be read for PO {h['po_number']}: {type(exc).__name__}"
        h["ekbe_check"] = {"checked": False, "ok": False, "code": "SUBCON_EKBE_NOT_CHECKED", "message": msg}
        return [msg]
    res = evaluate_ekbe(rows, grn)
    h["ekbe_check"] = {"checked": True, **res, "rows": len(rows)}
    return ["EKBE: " + res["message"]]
