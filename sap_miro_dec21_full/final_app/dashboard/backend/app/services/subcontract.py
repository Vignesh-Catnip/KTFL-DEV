"""Subcontract invoices (PO series 83) - the only places where they differ from material invoices (51 / 61):

  1. GRN check in the SAP data lake table EKBE (PO history), see check_ekbe():
       - the GRN must be a material document (EKBE.BELNR) of the PO with BEWTP = E and BWART = 101;
       - EKBE.LFBNR (reference document) is searched for that GRN: once = fine; a second row with BWART 102
         (reversal) means the GRN was cancelled -> the invoice is BLOCKED (exception folder, never posted).
       - the check runs only when the user confirms the PO (Confirm button / Save), never while scanning or typing.
  2. HSN is always SUBCONTRACT_DEFAULT_HSN (.env, default 998898), whatever the invoice prints.

Everything else (extraction, other validation, the MIRO posting) is the material-invoice logic.
SAP column names used (EKBE): EBELN PO | EBELP item | BELNR material document (= GRN) | GJAHR | BEWTP history
category (screen: HCt) | BWART movement type (screen: MvT) | LFBNR reference document | LFGJA | BUDAT.
"""
from __future__ import annotations

import logging

import re
from datetime import datetime, timezone

from ..config import get_settings
from .linematch import compare_lines
from .textutil import clean, fmt_sap_date, is_subcontract_po, to_float

log = logging.getLogger("clearmatch.subcontract")


def _is_sub_h(h: dict) -> bool:
    from .policy import is_subcontract_h
    return is_subcontract_h(h)


def default_hsn() -> str:
    return (getattr(get_settings(), "subcontract_default_hsn", "") or "998898").strip()


def apply_default_hsn(h: dict, lines: list[dict]) -> bool:
    """83-series invoice: the HSN of the header and of every line becomes the configured default. True if changed."""
    if not _is_sub_h(h):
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


def _ref(r: dict) -> str:
    """Reference document of an EKBE row: LFBNR (SAP name; 'LEBNR' accepted as an alias)."""
    return clean(r.get("LFBNR") or r.get("LEBNR"))


def evaluate_ekbe(rows: list[dict], grn: str) -> dict:
    """Pure rule check on the EKBE rows of one PO (dicts with BELNR, BEWTP, BWART, LFBNR ...).

    Rule 1 - pass: a row with BELNR = GRN, BEWTP = 'E', BWART = '101' exists and the GRN appears only once in the
             reference-document column (LFBNR).
    Rule 2 - exception: the GRN appears in LFBNR more than once and a second (or later) row has BWART = '102'.
             A second row with another movement type (e.g. 543 / category O of the subcontract component posting)
             is not a reversal and does not fail the invoice.
    """
    grn = clean(grn)
    gr = [r for r in rows if clean(r.get("BELNR")) == grn and clean(r.get("BEWTP")).upper() == "E"
          and clean(r.get("BWART")) == "101"]
    if not gr:
        return {"ok": False, "code": "SUBCON_GRN_NOT_IN_EKBE",
                "message": f"GRN {grn} is not a goods receipt (BEWTP = E, BWART = 101) of this PO in "
                           f"SAP table EKBE (BELNR). Invoice cannot be posted."}
    refs = [r for r in rows if _ref(r) == grn]
    if len(refs) <= 1:
        return {"ok": True, "code": "", "message": f"GRN {grn}: EKBE goods receipt 101 found, referenced once - OK"}
    # the goods receipt itself first, then the following references in posting order
    refs.sort(key=lambda r: (0 if clean(r.get("BELNR")) == grn and clean(r.get("BWART")) == "101" else 1,
                             clean(r.get("GJAHR")), clean(r.get("BELNR")), clean(r.get("BUZEI"))))
    rev = [r for r in refs[1:] if clean(r.get("BWART")) == "102"]
    if rev:
        return {"ok": False, "code": "SUBCON_GRN_REVERSED",
                "message": f"GRN {grn} appears {len(refs)} times in the EKBE reference document column and a "
                           f"following row has movement type 102 (reversal, material document {clean(rev[0].get('BELNR'))}) - "
                           f"the goods receipt was cancelled. Invoice moved to the exception folder, not posted."}
    return {"ok": True, "code": "",
            "message": f"GRN {grn}: referenced {len(refs)} times in EKBE, no reversal (102) - OK"}


_EKBE_SQL = ("SELECT e.EBELN, e.EBELP, e.BELNR, e.GJAHR, e.BUZEI, e.BEWTP, e.BWART, e.LFBNR, e.LFGJA, e.BUDAT, e.WERKS, e.XBLNR, e.MENGE, e.DMBTR, e.WRBTR, e.MWSKZ "
             "FROM dbo.EKBE e WHERE e.EBELN = :po")


def _norm(v) -> str:
    return re.sub(r"[^A-Z0-9]", "", clean(v).upper())


def find_grn(rows: list[dict], h: dict, lines: list[dict]) -> tuple[str, list[str]]:
    """GRN not printed on the invoice: pick it from the EKBE rows of the PO (BEWTP E, BWART 101, not cancelled)
    by what the invoice says - vendor invoice no. (EKBE.XBLNR), line amounts (DMBTR), quantities (MENGE).
    Returns (grn, []) when one document fits best, ('', [candidates]) when several fit equally, ('', []) otherwise."""
    cfg = get_settings()
    gr_docs: dict[str, list[dict]] = {}
    for r in rows:
        if clean(r.get("BEWTP")).upper() == "E" and clean(r.get("BWART")) == "101":
            gr_docs.setdefault(clean(r.get("BELNR")), []).append(r)
    cancelled = {_ref(r) for r in rows if clean(r.get("BWART")) == "102"}
    gr_docs = {g: rs for g, rs in gr_docs.items() if g and g not in cancelled}
    if not gr_docs:
        return "", []
    inv_no, sub = _norm(h.get("invoice_number")), to_float(h.get("subtotal"))
    scores: dict[str, float] = {}
    for g, rs in gr_docs.items():
        amts, qtys = [to_float(r.get("DMBTR")) for r in rs], [to_float(r.get("MENGE")) for r in rs]
        sc = 0.0
        if inv_no and any(_norm(r.get("XBLNR")) == inv_no for r in rs):
            sc += 3
        if sub and abs(sum(amts) - sub) <= max(cfg.round_tolerance, sub * cfg.amount_tolerance):
            sc += 3
        for l in lines or []:
            if l.get("amount") and any(abs(l["amount"] - a) <= cfg.round_tolerance for a in amts):
                sc += 1
            if l.get("quantity") and any(abs(l["quantity"] - q) < cfg.qty_tolerance for q in qtys):
                sc += 0.5
        scores[g] = sc
    best = max(scores.values())
    top = sorted(g for g, v in scores.items() if v == best)
    if best <= 0:
        return (next(iter(gr_docs)), []) if len(gr_docs) == 1 else ("", [])
    return (top[0], []) if len(top) == 1 else ("", top)


def enrich_subcontract(gw, h: dict, lines: list[dict], allow_grn_switch: bool = True) -> list[str]:
    """SAP side of an 83-series invoice: ONLY the table EKBE is read (no MSEG / EKKO / EKPO).
    Plus: invoice lines vs the EKBE GR rows (qty / amount, same matcher as material) and the PO-item tax code
    (EKPO.MWSKZ - the only other table, EKBE.MWSKZ is empty). Fills plant (EKBE.WERKS) and GRN date (EKBE.BUDAT) of the goods-receipt row, sets po_in_sap / grn_in_sap from
    EKBE and runs the GRN rules (evaluate_ekbe). Nothing else is compared with SAP."""
    notes: list[str] = []
    src = h.setdefault("field_sources", {})
    h["sap_checked"] = True
    h["sap_mismatches"], h["line_mismatches"], h["grn_ambiguous"] = [], [], []
    h["po_in_sap"], h["grn_in_sap"] = False, False
    snap = {"checked_at": datetime.now(timezone.utc).isoformat(), "grn": clean(h.get("grn_number")),
            "po": {}, "po_items": [], "gr_rows": [], "hsn": {}, "source": "EKBE only (subcontract PO)"}
    po, grn = clean(h.get("po_number")), clean(h.get("grn_number"))
    try:
        rows = gw.rows(_EKBE_SQL + gw.mandt("e"), po=po)
    except Exception as exc:                                     # table / column missing, connection lost ...
        log.warning("EKBE read failed: %s", exc)
        msg = f"EKBE (SAP) could not be read for PO {po}: {type(exc).__name__}"
        h["ekbe_check"] = {"checked": False, "ok": False, "code": "SUBCON_EKBE_NOT_CHECKED", "message": msg}
        h["sap_snapshot"] = snap
        return [msg]
    h["po_in_sap"] = bool(rows)
    gr_docs = {clean(r.get("BELNR")) for r in rows
               if clean(r.get("BEWTP")).upper() == "E" and clean(r.get("BWART")) == "101"}
    ten = bool(re.fullmatch(r"\d{10}", grn))
    if rows and allow_grn_switch and (not grn or not ten or grn not in gr_docs):
        # GRN missing / not exactly 10 digits (a partly read stamp) / not a goods receipt of this PO:
        # find it in EKBE from PO + invoice no + line items. Used only when it is one clear fit AND has 10 digits.
        why = ("not read from the invoice" if not grn else
               f"read as '{grn}' - not a 10-digit number" if not ten else
               f"'{grn}' is not a goods receipt of PO {po} in EKBE")
        found, cands = find_grn(rows, h, lines)
        if found and re.fullmatch(r"\d{10}", found):
            h["grn_number"], src["grn_number"] = found, "SAP_EKBE"
            snap["grn"], grn = found, found
            notes.append(f"GRN {found}: the GRN was {why} - taken from SAP SQL (EKBE: PO {po} / invoice no / "
                         f"line items). Please verify it.")
        elif cands:
            h["grn_ambiguous"] = cands
            notes.append(f"GRN {why}; several EKBE goods receipts fit: {', '.join(cands)}")
        else:
            notes.append(f"GRN {why} and no EKBE goods receipt of PO {po} fits the invoice lines")
    gr = [r for r in rows if clean(r.get("BELNR")) == grn and clean(r.get("BEWTP")).upper() == "E"
          and clean(r.get("BWART")) == "101"]
    h["grn_in_sap"] = bool(gr)
    if rows:
        snap["po"] = {"EBELN": po}
    if gr:
        grn_value = round(sum(to_float(r.get("DMBTR")) for r in gr), 2)
        snap["gr_value"] = grn_value
        if grn_value:
            h["grn_amount"], src["grn_amount"] = grn_value, "SAP_EKBE"          # taxable value vs GRN value (validate)
        # header level tax code: EKBE.MWSKZ, and when EKBE has none (NULL) the PO item tax code EKPO.MWSKZ
        tax = next((clean(r.get("MWSKZ")) for r in gr if clean(r.get("MWSKZ"))), "")
        if not tax:
            try:
                items = {clean(r.get("EBELP")) for r in gr}
                for p in gw.rows("SELECT p.EBELP, p.MWSKZ FROM dbo.EKPO p WHERE p.EBELN = :po" + gw.mandt("p"), po=po):
                    if clean(p.get("MWSKZ")) and (not items or clean(p.get("EBELP")) in items):
                        tax = clean(p.get("MWSKZ"))
                        src["sap_tax_code"] = "SAP_EKPO"
                        break
            except Exception as exc:
                log.warning("EKPO tax code read failed: %s", exc)
                notes.append(f"EKPO tax code could not be read: {type(exc).__name__}")
        else:
            src["sap_tax_code"] = "SAP_EKBE"
        if tax:
            h["sap_tax_code"] = tax
            snap["gr_tax_code"] = tax
        # invoice lines vs the EKBE goods-receipt rows (quantity / amount)
        vision = [l for l in (lines or []) if l.get("source", "VISION") == "VISION"]
        if vision:
            from .linematch import compare_lines
            grr = [{"MBLNR": clean(r.get("BELNR")), "EBELN": clean(r.get("EBELN")) or po, "EBELP": clean(r.get("EBELP")),
                    "MENGE": r.get("MENGE") or 0, "DMBTR": r.get("DMBTR") or 0, "SGTXT": ""} for r in gr]
            h["line_mismatches"], _extra = compare_lines(vision, grr, None, merge=True)
            for m in h["line_mismatches"]:
                notes.append("MISMATCH " + m["message"])
            if not h["line_mismatches"]:
                notes.append(f"All {len(vision)} invoice lines match the EKBE goods receipt (qty and amount)")
        snap["gr_rows"] = [{k: clean(v) for k, v in r.items()} for r in gr]
        werks, budat = clean(gr[0].get("WERKS")), fmt_sap_date(gr[0].get("BUDAT"))
        if werks and not h.get("plant_code"):
            h["plant_code"], src["plant_code"], h["plant_source"] = werks, "SAP_EKBE", "SAP_EKBE"
            notes.append(f"plant_code <- SAP_EKBE: {werks}")
        elif werks and h.get("plant_code") != werks:
            h["plant_code"], src["plant_code"], h["plant_source"] = werks, "SAP_EKBE", "SAP_EKBE"
            notes.append(f"plant_code overwritten by SAP_EKBE: {werks}")
        if budat:
            h["grn_date"] = budat
    # ---- amounts / quantities: invoice lines and taxable value against the EKBE goods-receipt rows ----
    if gr:
        h["grn_amount"] = snap["gr_value"]
        src["grn_amount"] = "SAP_EKBE"
        vision = [l for l in (lines or []) if l.get("source", "VISION") == "VISION"]
        if vision:
            ekbe_rows = [{"MBLNR": clean(r.get("BELNR")), "EBELN": clean(r.get("EBELN")), "EBELP": clean(r.get("EBELP")),
                          "MENGE": r.get("MENGE"), "DMBTR": r.get("DMBTR"), "SGTXT": "", "WERKS": clean(r.get("WERKS"))}
                         for r in gr]
            h["line_mismatches"], extra = compare_lines(vision, ekbe_rows, {}, merge=True)
            for m in h["line_mismatches"]:
                notes.append("MISMATCH " + m["message"])
            if not h["line_mismatches"]:
                notes.append(f"All {len(vision)} invoice lines match the EKBE goods receipt (qty and amount)")
    for l in lines or []:
        if not l.get("plant_code") and h.get("plant_code"):
            l["plant_code"] = h["plant_code"]
    # ---- header data that EKBE does not carry: tax code from the PO item (EKPO.MWSKZ - EKBE.MWSKZ is empty) ----
    try:
        items = gw.rows("SELECT p.EBELN, p.EBELP, p.MWSKZ FROM dbo.EKPO p WHERE p.EBELN = :po" + gw.mandt("p"), po=po)
        snap["po_items"] = [{k: clean(v) for k, v in r.items()} for r in items]
        item_ids = {clean(r.get("EBELP")) for r in gr}
        pick = [r for r in items if clean(r.get("EBELP")) in item_ids and clean(r.get("MWSKZ"))] or \
               [r for r in items if clean(r.get("MWSKZ"))]
        if pick:
            h["sap_tax_code"], src["sap_tax_code"] = clean(pick[0]["MWSKZ"]), "SAP_EKPO"
            snap["gr_tax_code"] = h["sap_tax_code"]
            notes.append(f"sap_tax_code <- SAP_EKPO: {h['sap_tax_code']}")
    except Exception as exc:
        log.warning("EKPO tax code read failed: %s", exc)
        notes.append(f"PO tax code (EKPO) could not be read: {type(exc).__name__}")
    notes += check_ekbe(gw, h, rows=rows)
    h["sap_snapshot"] = snap
    return notes


def check_ekbe(gw, h: dict, rows: list[dict] | None = None) -> list[str]:
    """Runs the EKBE check for an 83-series invoice and stores the result in h['ekbe_check']. Returns audit notes."""
    if not _is_sub_h(h):
        h.pop("ekbe_check", None)
        return []
    grn = clean(h.get("grn_number"))
    if not grn:
        h["ekbe_check"] = {"checked": False, "ok": False, "code": "", "message": ""}   # the normal MISSING_GRN issue covers it
        return []
    try:
        if rows is None:
            rows = gw.rows(_EKBE_SQL + gw.mandt("e"), po=h["po_number"])
    except Exception as exc:                                     # table / column missing, connection lost ...
        log.warning("EKBE check failed: %s", exc)
        msg = f"EKBE (SAP) could not be read for PO {h['po_number']}: {type(exc).__name__}"
        h["ekbe_check"] = {"checked": False, "ok": False, "code": "SUBCON_EKBE_NOT_CHECKED", "message": msg}
        return [msg]
    res = evaluate_ekbe(rows, grn)
    h["ekbe_check"] = {"checked": True, **res, "rows": len(rows)}
    return ["EKBE: " + res["message"]]
