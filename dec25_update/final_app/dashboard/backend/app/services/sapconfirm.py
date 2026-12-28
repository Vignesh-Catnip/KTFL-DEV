"""GRN / PO of an extracted invoice, confirmed in the SQL data lake BEFORE the normal SAP cross-check. EKBE + EKPO only.

Nothing is generated: a GRN is taken only from numbers read on the invoice (or its file name) and a PO only from the EKBE rows of
that goods receipt. A value read from the invoice is replaced only with evidence (vendor invoice no., amounts, item text).
"""
from __future__ import annotations

import logging
import re

from ..config import get_settings
from .rawmaterial import _ekbe_by_grn, _ekpo
from .textutil import clean, grn_is_valid, is_valid_po, norm_key, to_float

log = logging.getLogger("clearmatch.sapconfirm")


def ref_grns(h: dict) -> list[str]:
    """10-digit GRN numbers (5000xxxxxx) in the handwritten notes of the invoice."""
    return list(dict.fromkeys(re.findall(r"(?<!\d)5000\d{6}(?!\d)", str(h.get("handwritten_references") or ""))))


def _near(a: float, b: float) -> bool:
    cfg = get_settings()
    return a > 0 and b > 0 and abs(a - b) <= max(cfg.round_tolerance, b * cfg.amount_tolerance)


def _lines_total(lines: list[dict]) -> float:
    return round(sum(to_float(l.get("amount")) for l in lines or []), 2)


def score(rows: list[dict], h: dict, lines: list[dict], texts: dict | None = None) -> float:
    """How well these goods-receipt rows fit the invoice: vendor invoice no., total value, line amounts, quantities, item text."""
    cfg = get_settings()
    sc = 0.0
    inv = norm_key(h.get("invoice_number"))
    if inv and any(norm_key(clean(r.get("XBLNR"))) == inv for r in rows):
        sc += 5
    value = sum(to_float(r.get("DMBTR")) for r in rows)
    if _near(to_float(h.get("subtotal")), value) or _near(_lines_total(lines), value):
        sc += 4
    for l in lines or []:
        amt, qty = to_float(l.get("amount")), to_float(l.get("quantity"))
        if amt and any(_near(amt, to_float(r.get("DMBTR"))) for r in rows):
            sc += 1
        if qty > 1 and any(abs(qty - to_float(r.get("MENGE"))) < cfg.qty_tolerance for r in rows):
            sc += 1
        item = re.sub(r"[^A-Z0-9]", "", str(l.get("item") or "").upper())
        for r in rows:
            t = (texts or {}).get((clean(r.get("EBELN")), clean(r.get("EBELP"))), "")
            if item and len(t) >= 6 and (t in item or item in t):
                sc += 1
                break
    return sc


def grn_rows(gw, grn: str) -> list[dict]:
    if gw is None or not grn_is_valid(grn):
        return []
    try:
        return _ekbe_by_grn(gw, grn)
    except Exception as exc:
        log.warning("EKBE read of GRN %s failed: %s", grn, exc)
        return []


def confirmed_ref_grn(gw, h: dict, lines: list[dict]) -> str:
    """A GRN from the handwritten notes that SAP confirms for THIS invoice (same vendor invoice no. / PO / amount)."""
    for g in ref_grns(h):
        rows = grn_rows(gw, g)
        if rows and (score(rows, h, lines) >= 4 or any(clean(r.get("EBELN")) == clean(h.get("po_number")) for r in rows)):
            return g
    return ""


def confirm_grn_po(gw, h: dict, lines: list[dict]) -> list[str]:
    """Mutates h['grn_number'] / h['po_number'] when SAP proves them. Returns audit notes."""
    notes: list[str] = []
    if gw is None:
        return notes
    src = h.setdefault("field_sources", {})
    grn = clean(h.get("grn_number"))
    rows = grn_rows(gw, grn)
    if not rows and src.get("grn_number") != "FILENAME":
        other = confirmed_ref_grn(gw, h, lines)
        if other and other != grn:
            notes.append(f"GRN {grn or '(blank)'} is not in SAP - GRN {other} (also written on the invoice, confirmed by EKBE) is used")
            h["grn_number"], src["grn_number"], grn = other, "SAP_EKBE", other
            rows = grn_rows(gw, grn)
    if not rows:
        return notes
    by_po: dict[str, list[dict]] = {}
    for r in rows:
        if clean(r.get("EBELN")):
            by_po.setdefault(clean(r["EBELN"]), []).append(r)
    po = clean(h.get("po_number"))
    if not by_po or po in by_po:
        return notes
    try:
        texts = {(clean(r.get("EBELN")), clean(r.get("EBELP"))): re.sub(r"[^A-Z0-9]", "", clean(r.get("TXZ01")).upper())
                 for r in _ekpo(gw, sorted(by_po))}
    except Exception as exc:
        log.warning("EKPO item text read failed: %s", exc)
        texts = {}
    ranked = sorted(((score(rs, h, lines, texts), p) for p, rs in by_po.items()), reverse=True)
    best, new_po = ranked[0]
    clear = len(ranked) == 1 or best - ranked[1][0] >= 2
    misread = is_valid_po(po) and len(po) == len(new_po) and sum(a != b for a, b in zip(po, new_po)) <= 2
    if not is_valid_po(po):
        ok = clear and (len(by_po) == 1 or best > 0)
    else:
        ok = clear and (best >= 4 or (len(by_po) == 1 and misread))
    if ok:
        notes.append(f"PO {po or '(not read)'} -> {new_po} taken from SAP SQL (EKBE: GRN {grn}, matched on invoice no / amount / "
                     f"line items). Please verify it.")
        h["po_number"], src["po_number"] = new_po, "SAP_EKBE"
    return notes


def own_rows(rows: list[dict], invoice_number: str, ref_key: str = "XBLNR") -> list[dict]:
    """One GRN can hold rows of several vendor invoices: keep only the rows carrying THIS invoice number (when any does)."""
    inv = norm_key(invoice_number)
    mine = [r for r in rows if inv and norm_key(clean(r.get(ref_key))) == inv]
    return mine or rows
