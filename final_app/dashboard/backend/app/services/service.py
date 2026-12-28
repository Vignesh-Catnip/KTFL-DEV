"""Service invoices (PO of a service series: 71 / 81 / 82, SERVICE_PO_SERIES). SAP side = EKBE (+ EKPO tax code) only.

  PO                    the PO of the invoice (printed or handwritten) - or, when missing, found through the goods receipt that carries
                        the vendor invoice no (EKBE.XBLNR). Never generated.
  GRN                   10 digits, starts with 5000 (EKBE.BELNR, BEWTP E, BWART 101).
  Service Entry Sheet   EKBE.LFBNR of that goods receipt row (10 digits, starts with 2, e.g. 2000042605). It is NOT the GRN. It is stored
                        in invoices.service_entry_sheet and the robot uses it to find the service line in MIRO.
  Amount                ONE consolidated SQL amount: the sum of EKBE.DMBTR of the goods receipt rows of that GRN. It is compared with
                        the SUM of all invoice line amounts - never line by line.
  WHT                   194C only (robot).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from ..config import get_settings
from .subcontract import find_grn
from .textutil import clean, fmt_sap_date, is_valid_po, to_float, norm_key

log = logging.getLogger("clearmatch.service")

SES_RE = re.compile(r"2\d{9}")


def is_ses(v) -> bool:
    return bool(SES_RE.fullmatch(clean(v)))


def lines_total(lines: list[dict], fallback: float = 0.0) -> float:
    """Sum of ALL invoice line amounts (service invoices are compared as one consolidated amount)."""
    vis = [to_float(l.get("amount")) for l in (lines or []) if l.get("source", "VISION") == "VISION"]
    tot = round(sum(vis), 2)
    return tot if tot else round(fallback or 0.0, 2)


def amount_matches(inv_total: float, sql_total: float) -> bool:
    cfg = get_settings()
    return abs(inv_total - sql_total) <= max(cfg.round_tolerance, abs(sql_total) * cfg.amount_tolerance)


def enrich_service(gw, h: dict, lines: list[dict], allow_grn_switch: bool = True) -> list[str]:
    from .rawmaterial import _ekbe_by_inv, _ekbe_by_po, _ekpo
    notes: list[str] = []
    src = h.setdefault("field_sources", {})
    h["sap_checked"] = True
    h["sap_mismatches"], h["line_mismatches"], h["grn_ambiguous"] = [], [], []
    h["po_in_sap"], h["grn_in_sap"] = False, False
    h["service_entry_sheet"] = ""
    snap = {"checked_at": datetime.now(timezone.utc).isoformat(), "grn": clean(h.get("grn_number")), "po": {}, "po_items": [],
            "gr_rows": [], "hsn": {}, "source": "EKBE only (service invoice; EKPO tax code)"}
    po, grn, inv = clean(h.get("po_number")), clean(h.get("grn_number")), clean(h.get("invoice_number"))
    try:
        rows = _ekbe_by_po(gw, po) if is_valid_po(po) else []
        if not rows and inv and allow_grn_switch:                       # no / unknown PO: the vendor invoice no on the goods receipt
            by_inv = _ekbe_by_inv(gw, inv)
            pos = sorted({clean(r.get("EBELN")) for r in by_inv if clean(r.get("EBELN"))})
            if len(pos) == 1:
                po = pos[0]
                h["po_number"], src["po_number"] = po, "SAP_EKBE"
                rows = _ekbe_by_po(gw, po)
                notes.append(f"PO {po} taken from SAP SQL (EKBE: vendor invoice no {inv}). Please verify it.")
    except Exception as exc:
        log.warning("EKBE read failed: %s", exc)
        msg = f"EKBE (SAP) could not be read for PO {po}: {type(exc).__name__}"
        h["sap_snapshot"] = snap
        h["sap_checked"] = False
        return [msg]
    h["po_in_sap"] = bool(rows)
    gr_docs = {clean(r.get("BELNR")) for r in rows if clean(r.get("BEWTP")).upper() == "E" and clean(r.get("BWART")) == "101"}
    ten = bool(re.fullmatch(r"\d{10}", grn))
    if rows and allow_grn_switch and (not ten or grn not in gr_docs):
        why = "not read from the invoice" if not grn else f"'{grn}' is not a goods receipt of PO {po} in EKBE"
        found, cands = find_grn(rows, h, [])
        if found and re.fullmatch(r"\d{10}", found):
            h["grn_number"], src["grn_number"] = found, "SAP_EKBE"
            grn, snap["grn"] = found, found
            notes.append(f"GRN {found}: the GRN was {why} - taken from SAP SQL (EKBE: PO {po} / invoice no / amount). Please verify it.")
        elif cands:
            h["grn_ambiguous"] = cands
            notes.append(f"GRN {why}; several EKBE goods receipts fit: {', '.join(cands)} - not guessed")
        else:
            notes.append(f"GRN {why} and no EKBE goods receipt of PO {po} fits the invoice - not guessed")
    gr = [r for r in rows if clean(r.get("BELNR")) == grn and clean(r.get("BEWTP")).upper() == "E" and clean(r.get("BWART")) == "101"]
    from .sapconfirm import own_rows
    gr = own_rows(gr, inv)
    h["grn_in_sap"] = bool(gr)
    if rows:
        snap["po"] = {"EBELN": po}
    if gr:
        ses = sorted({clean(r.get("LFBNR") or r.get("LEBNR")) for r in gr if is_ses(r.get("LFBNR") or r.get("LEBNR"))})
        if len(ses) == 1:
            h["service_entry_sheet"], src["service_entry_sheet"] = ses[0], "SAP_EKBE"
            snap["ses"] = ses[0]
            notes.append(f"Service Entry Sheet {ses[0]} <- SAP_EKBE (LFBNR of GRN {grn})")
        elif len(ses) > 1:
            snap["ses_candidates"] = ses
            notes.append(f"GRN {grn} refers to several Service Entry Sheets {', '.join(ses)} - not guessed")
        else:
            notes.append(f"GRN {grn}: EKBE LFBNR holds no Service Entry Sheet (10 digits starting 2) - not guessed")
        total = round(sum(to_float(r.get("DMBTR")) for r in gr), 2)
        snap["gr_value"] = total
        if total:
            h["grn_amount"], src["grn_amount"] = total, "SAP_EKBE"
        inv_total = lines_total(lines, to_float(h.get("subtotal")))
        snap["invoice_lines_total"] = inv_total
        if total and inv_total:
            if amount_matches(inv_total, total):
                notes.append(f"Service amount OK: invoice lines total {inv_total:,.2f} = SQL (EKBE) amount {total:,.2f}")
            else:
                notes.append(f"MISMATCH service amount: invoice lines total {inv_total:,.2f} vs SQL (EKBE) amount {total:,.2f}")
        werks, budat = clean(gr[0].get("WERKS")), fmt_sap_date(gr[0].get("BUDAT"))
        if werks and h.get("plant_code") != werks:
            h["plant_code"], src["plant_code"], h["plant_source"] = werks, "SAP_EKBE", "SAP_EKBE"
        if budat:
            h["grn_date"] = budat
        snap["gr_rows"] = [{k: clean(v) for k, v in r.items()} for r in gr]
    for l in lines or []:
        if not l.get("plant_code") and h.get("plant_code"):
            l["plant_code"] = h["plant_code"]
    try:                                                              # tax code of the PO items (EKPO.MWSKZ)
        items = _ekpo(gw, [po]) if is_valid_po(po) else []
        snap["po_items"] = [{k: clean(v) for k, v in r.items()} for r in items]
        ids = {clean(r.get("EBELP")) for r in gr}
        pick = [r for r in items if clean(r.get("EBELP")) in ids and clean(r.get("MWSKZ"))] or [r for r in items if clean(r.get("MWSKZ"))]
        if pick:
            h["sap_tax_code"], src["sap_tax_code"] = clean(pick[0]["MWSKZ"]), "SAP_EKPO"
            snap["gr_tax_code"] = h["sap_tax_code"]
    except Exception as exc:
        log.warning("EKPO tax code read failed: %s", exc)
        notes.append(f"PO tax code (EKPO) could not be read: {type(exc).__name__}")
    h["sap_snapshot"] = snap
    return notes
