"""SAP MIRO process rules (Dec-2026 spec) that apply to ALL invoice types - Material, Subcontract, Raw Material, Service.

Order in the pipeline:   extract -> invoice type -> PO / GRN / references -> currency -> SAP lookups (EKKO / EKPO / EKBE only)
                         -> purchase document type (EKKO.BSART) -> EKBE reference-document + movement-type rule -> MIRO.
Every rule here is a HARD STOP: the PDF goes to the exception folder (see workflow.EXCEPTION_SUBFOLDERS) and nothing is
posted. Nothing is guessed: a missing PO / GRN / Service Entry Sheet is never generated.

  currency_exception      INR only.
  bsart_exception         EKKO.BSART must be a CONFIRMED purchase document type of the mapping (PO_DOC_TYPE_FILE).
                          Types highlighted yellow in the business Excel = pending / unconfirmed -> exception as well.
                          No mapping file -> the check is OFF (and says so in the audit notes).
  ekbe_exception         EKBE (BELNR, LFBNR, BWART): the same reference (GRN, and for a service invoice the Service Entry Sheet)
                          twice in LFBNR with a movement type 102 row whose BELNR is a different document -> reversed.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from ..config import get_settings
from .textutil import clean, is_service_invoice_po, is_subcontract_po, is_valid_po, to_float

log = logging.getLogger("clearmatch.policy")

# ------------------------------------------------------------------------------------------------ invoice type

def invoice_type(h: dict) -> str:
    """'SUBCONTRACT' | 'SERVICE' | 'MATERIAL' (raw material = material of a RAW_MATERIAL_PLANTS plant).
    DECIDED BY THE PO DOCUMENT TYPE (EKKO.BSART via the confirmed mapping, h['invoice_type'] set by resolve_type) - whatever PO comes,
    its document type tells which invoice it is. The PO number is NOT looked at: with a document type list loaded, a type that cannot
    be read is handled as the plain material flow and the invoice goes to the document type exception (never posted).
    Only an installation without any document type list still uses the PO series."""
    t = clean(h.get("invoice_type")).upper()
    if t in ("SUBCONTRACT", "SERVICE", "MATERIAL"):
        return t
    if load_doc_type_map() is not None:
        return "MATERIAL"
    po = clean(h.get("po_number"))
    if is_subcontract_po(po):
        return "SUBCONTRACT"
    if is_service_invoice_po(po):
        return "SERVICE"
    return "MATERIAL"


def is_subcontract_h(h: dict) -> bool:
    return invoice_type(h) == "SUBCONTRACT"


def is_raw_material_h(h: dict) -> bool:
    plants = {p.strip() for p in (getattr(get_settings(), "raw_material_plants", "") or "").split(",") if p.strip()}
    return invoice_type(h) == "MATERIAL" and clean(h.get("plant_code")) in plants


def resolve_type(gw, h: dict) -> None:
    """Reads EKKO.BSART of the PO and sets h['po_doc_type'] and h['invoice_type'] (from the mapping's 'type'). Runs BEFORE the SAP
    enrichment so that the right flow (material / subcontract / service) is used. Unreadable -> '' (document type exception).
    OVERRIDE: when BSART maps to SUBCONTRACT but EKBZ has freight/packing condition rows (ZFEQ/ZPKQ), the invoice
    is raw material → type is set to MATERIAL and h['_zsub_raw_material'] = True."""
    h["invoice_type"], h["po_doc_type"] = "", ""
    po = clean(h.get("po_number"))
    if gw is None or not is_valid_po(po):
        return
    try:
        bs = fetch_bsart(gw, po)
    except Exception as exc:
        log.warning("EKKO.BSART read failed: %s", exc)
        return
    h["po_doc_type"] = bs
    mp = load_doc_type_map()
    t = clean((mp or {}).get(bs, {}).get("type")).upper() if bs else ""
    if t in ("SUBCONTRACT", "SERVICE", "MATERIAL"):
        h["invoice_type"] = t
    # --- Override: ZSUB with freight/packing in EKBZ = raw material, not subcontract ---
    if h["invoice_type"] == "SUBCONTRACT":
        try:
            from .rawmaterial import has_freight_packing
            if has_freight_packing(gw, po):
                log.info("PO %s BSART=%s is SUBCONTRACT but has freight/packing in EKBZ — overriding to MATERIAL (raw material)", po, bs)
                h["invoice_type"] = "MATERIAL"
                h["_zsub_raw_material"] = True      # signal for downstream: skip default HSN 998898
        except Exception as exc:
            log.warning("freight/packing override check failed for PO %s: %s", po, exc)


def is_service_h(h: dict) -> bool:
    return invoice_type(h) == "SERVICE"


is_service_invoice = is_service_h


# ------------------------------------------------------------------------------------------------ currency

_INR = {"INR", "RS", "RS.", "₹", "RUPEES", "RUPEE", "INDIAN RUPEE", "INDIAN RUPEES"}


def currency_exception(h: dict) -> tuple[str, str] | None:
    """INR only. An invoice that prints no currency is INR; 'USD' / 'EUR' / ... is an exception (never posted)."""
    if not getattr(get_settings(), "currency_inr_only", True):
        return None
    cur = clean(h.get("currency")).upper()
    if not cur or cur in _INR:
        return None
    return "currency_not_inr", f"Invoice currency is {cur} - only INR invoices are processed (no MIRO posting)"


# ------------------------------------------------------------------------------------------------ BSART mapping

_MAP_CACHE: dict = {"path": None, "mtime": None, "data": None}


def load_doc_type_map() -> dict | None:
    """The confirmed purchase document type mapping, or None when PO_DOC_TYPE_FILE is not set / missing / unreadable.
    Format (written by scripts/import_po_doc_types.py):
      {"doc_types": {"NB": {"description": "...", "wht": "194Q", "status": "confirmed"}, "ZX": {"status": "pending"}}}"""
    path = (getattr(get_settings(), "po_doc_type_file", "") or "").strip()
    if not path:
        return None
    p = Path(path)
    if not p.is_absolute() and not p.is_file():               # relative to the backend folder, wherever it was started from
        p = Path(__file__).resolve().parents[2] / p
    if not p.is_file():
        log.warning("PO_DOC_TYPE_FILE %s not found - BSART check is OFF", path)
        return None
    mt = p.stat().st_mtime
    if _MAP_CACHE["path"] == path and _MAP_CACHE["mtime"] == mt:
        return _MAP_CACHE["data"]
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        data = {clean(k).upper(): v if isinstance(v, dict) else {"status": "confirmed"}
                for k, v in (raw.get("doc_types") or {}).items()}
    except Exception as exc:
        log.warning("PO_DOC_TYPE_FILE %s unreadable (%s) - BSART check is OFF", path, exc)
        return None
    _MAP_CACHE.update(path=path, mtime=mt, data=data)
    return data


def fetch_bsart(gw, po: str) -> str:
    """EKKO.BSART of the PO ('' when the PO is not in EKKO). EKKO is read ONLY for this field."""
    if gw is None or not is_valid_po(po):
        return ""
    rows = gw.rows("SELECT k.EBELN, k.BSART FROM dbo.EKKO k WHERE k.EBELN = :po" + gw.mandt("k"), po=po)
    return clean(rows[0].get("BSART")).upper() if rows else ""


def bsart_exception(h: dict, bsart: str | None = None) -> tuple[str, str] | None:
    """Purchase document type of the PO against the confirmed mapping."""
    mp = load_doc_type_map()
    if mp is None:
        return None
    bs = clean(bsart if bsart is not None else h.get("po_doc_type")).upper()
    po = clean(h.get("po_number"))
    if not bs:
        return "po_doc_type_unreadable", f"PO {po}: purchase document type (EKKO.BSART) could not be read from SAP - not processed"
    entry = mp.get(bs)
    if entry is None:
        return "po_doc_type_not_allowed", f"PO {po}: purchase document type {bs} is not in the confirmed document type list - not processed"
    if clean(entry.get("status") or "confirmed").lower() != "confirmed":
        return "po_doc_type_pending", (f"PO {po}: purchase document type {bs} is still pending / unconfirmed (yellow in the "
                                        f"document type list) - not processed")
    return None


# ------------------------------------------------------------------------------------------------ EKBE rule

def evaluate_references(rows: list[dict], grn: str, ses: str = "") -> dict:
    """Pure rule on the EKBE rows of a PO (BELNR, LFBNR, BWART, BEWTP).

    For every reference (the GRN, and for a service invoice the Service Entry Sheet) look at the rows whose LFBNR holds it.
    Appears once -> fine. Appears more than once -> look at BWART / BELNR of the other rows: a movement type 102 whose BELNR is
    NOT the GRN itself = the goods receipt was reversed -> exception. Another movement type (e.g. 543 component posting) is no reversal.
    A 102 row whose BELNR *is* the invoice's GRN means the GRN document itself is a reversal -> exception too."""
    grn, ses = clean(grn), clean(ses)
    for r in rows:
        if clean(r.get("BELNR")) == grn and clean(r.get("BWART")) == "102":
            return {"ok": False, "code": "EKBE_GRN_IS_REVERSAL",
                    "message": f"GRN {grn} is itself a reversal document (EKBE BWART 102) - not posted"}
    for ref, label in ((grn, "GRN"), (ses, "Service Entry Sheet")):
        if not ref:
            continue
        refs = [r for r in rows if clean(r.get("LFBNR") or r.get("LEBNR")) == ref]
        if len(refs) <= 1:
            continue
        rev = [r for r in refs if clean(r.get("BWART")) == "102" and clean(r.get("BELNR")) != grn]
        if rev:
            return {"ok": False, "code": "EKBE_REVERSED",
                    "message": (f"{label} {ref} appears {len(refs)} times in EKBE LFBNR and a row has movement type 102 "
                                f"(BELNR {clean(rev[0].get('BELNR'))} is a different document than GRN {grn}) - "
                                f"the goods receipt was reversed; no MIRO posting")}
    return {"ok": True, "code": "", "message": "EKBE reference check OK (no reversal)"}


def fetch_ekbe(gw, po: str) -> list[dict]:
    return gw.rows("SELECT e.EBELN, e.EBELP, e.BELNR, e.GJAHR, e.BUZEI, e.BEWTP, e.BWART, e.LFBNR, e.LFGJA, e.BUDAT, e.WERKS, "
                   "e.XBLNR, e.MENGE, e.DMBTR, e.WRBTR, e.MWSKZ FROM dbo.EKBE e WHERE e.EBELN = :po" + gw.mandt("e"), po=po)


def sap_policy_exception(gw, h: dict) -> tuple[tuple[str, str] | None, list[str]]:
    """BSART + EKBE rules after the SAP enrichment. Returns ((reason, message) | None, audit notes).
    A SAP outage never turns into an exception here: the rules are then 'not checked' (noted) and the normal
    SAP-not-checked validation keeps the invoice out of MIRO."""
    notes: list[str] = []
    po = clean(h.get("po_number"))
    if gw is None or not is_valid_po(po):
        return None, notes
    cfg = get_settings()
    try:
        bs = clean(h.get("po_doc_type")) or fetch_bsart(gw, po)
        h["po_doc_type"] = bs
        if load_doc_type_map() is None:
            notes.append(f"PO document type {bs or '?'} read from EKKO.BSART - not validated (no PO_DOC_TYPE_FILE mapping loaded)")
        else:
            exc = bsart_exception(h, bs)
            if exc:
                return exc, notes + [exc[1]]
            notes.append(f"PO document type {bs}: confirmed")
    except Exception as exc:
        log.warning("EKKO.BSART read failed: %s", exc)
        notes.append(f"EKKO.BSART could not be read: {type(exc).__name__}")
    if cfg.ekbe_reversal_check and clean(h.get("grn_number")):
        try:
            rows = fetch_ekbe(gw, po)
            ses = clean(h.get("service_entry_sheet"))
            res = evaluate_references(rows, h.get("grn_number"), ses)
            h["ekbe_reversal"] = {"checked": True, **res}
            if not res["ok"]:
                return ("ekbe_reversal", res["message"]), notes + [res["message"]]
            notes.append("EKBE: " + res["message"])
        except Exception as exc:
            log.warning("EKBE reversal check failed: %s", exc)
            notes.append(f"EKBE reference check could not be read: {type(exc).__name__}")
    return None, notes
