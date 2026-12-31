"""Raw material invoices (plant 2002 - Ranjangaon R1): the SAP side uses ONLY the tables EKBE and EKPO.

  EKBE (PO history)  : goods receipt = BEWTP 'E' + BWART '101' (BELNR = GRN); quantity MENGE, value DMBTR, plant WERKS,
                       vendor reference XBLNR, posting date BUDAT; a BWART '102' row that references the GRN (LFBNR) = cancelled.
  EKPO (PO items)    : tax code MWSKZ (EKBE.MWSKZ is empty), HSN J_1BNBM (compare only), item text TXZ01, MATNR.
  NOT used           : MSEG, EKKO.

How an invoice becomes a raw material invoice (RAW_MATERIAL_PLANTS, default 2002): the plant of the PO items (EKPO.WERKS) or,
when the PO is unknown / misread, the plant of the goods receipt found by GRN / vendor invoice no (EKBE.WERKS).
Material (other plants), subcontract (PO 83) and every other rule stay as they are.

The goods receipt value of such a PO already contains freight / loading & packing / insurance (they are part of the PO price,
e.g. Global Aluminium 412.22 + 3 + 1 + 0.2 = 416.42 per KG), so the invoice is compared with its FULL row amount.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from ..config import get_settings
from .linematch import compare_lines
from .rawcharges import amount_variants
from .subcontract import find_grn
from .textutil import clean, fmt_sap_date, is_processable_po, is_valid_po, json_safe, norm_hsn, norm_key, to_float

log = logging.getLogger("clearmatch.rawmaterial")

_EKBE_COLS = ("e.EBELN, e.EBELP, e.BELNR, e.GJAHR, e.BUZEI, e.BEWTP, e.BWART, e.LFBNR, e.LFGJA, e.BUDAT, e.WERKS, "
              "e.XBLNR, e.MENGE, e.DMBTR, e.WRBTR, e.MWSKZ")


def raw_plants() -> set[str]:
    return {p.strip() for p in (getattr(get_settings(), "raw_material_plants", "") or "").split(",") if p.strip()}


# raw material is decided by the PO document type (EKKO.BSART), never by plant or PO number
RAW_MATERIAL_DOC_TYPES = {"ZRDO", "ZRMO"}


def is_raw_material_doc(gw, h: dict) -> bool:
    """ZRDO / ZRMO, a ZSUB PO that carries freight / packing, or any material invoice that itself charges freight /
    packing (it is compared with SAP rather than left unchecked)."""
    if h.get("_zsub_raw_material"):
        return True
    bs = clean(h.get("po_doc_type")).upper()
    try:
        from .policy import fetch_bsart
        bs = fetch_bsart(gw, clean(h.get("po_number"))) or bs
    except Exception as exc:
        log.warning("EKKO.BSART read failed: %s", exc)
    if bs in RAW_MATERIAL_DOC_TYPES:
        return True
    return any(to_float(h.get(k)) for k in ("freight_charge", "loading_packing_charge", "insurance_charge"))


def _is_gr(r: dict) -> bool:
    return clean(r.get("BEWTP")).upper() == "E" and clean(r.get("BWART")) == "101"


def _ref(r: dict) -> str:
    return clean(r.get("LFBNR") or r.get("LEBNR"))


def _ekbe_by_grn(gw, grn: str) -> list[dict]:
    return gw.rows(f"SELECT {_EKBE_COLS} FROM dbo.EKBE e WHERE e.BELNR = :grn AND e.BEWTP = 'E' AND e.BWART = '101'"
                   + gw.mandt("e"), grn=grn)


def _ekbe_by_inv(gw, inv: str) -> list[dict]:
    return gw.rows(f"SELECT {_EKBE_COLS} FROM dbo.EKBE e WHERE UPPER(REPLACE(LTRIM(RTRIM(e.XBLNR)),' ','')) = :inv "
                   f"AND e.BEWTP = 'E' AND e.BWART = '101'" + gw.mandt("e"), inv=norm_key(inv))


def _ekbe_by_po(gw, po: str) -> list[dict]:
    return gw.rows(f"SELECT {_EKBE_COLS} FROM dbo.EKBE e WHERE e.EBELN = :po" + gw.mandt("e"), po=po)


# ---- freight / packing amounts: table EKBZ (delivery cost history), KSCHL ZFEQ / ZPKQ --------------------------------
# EKBE stays the source for the material line amounts; freight and packing / insurance exist ONLY in EKBZ.

_FREIGHT_PACKING_KSCHL = ("ZFEQ", "ZPKQ")       # ZFEQ = freight, ZPKQ = packing & insurance

_EKBZ_COLS = ("e.EBELN, e.EBELP, e.BELNR, e.BUZEI, e.BEWTP, e.BUDAT, e.MENGE, e.DMBTR, e.WRBTR, e.SHKZG, e.XBLNR, e.KSCHL")


def _ekbz_freight_packing(gw, po: str) -> list[dict]:
    """EKBZ rows (BEWTP='F') with the freight / packing condition types of a PO."""
    return gw.rows(
        f"SELECT {_EKBZ_COLS} FROM dbo.EKBZ e "
        f"WHERE e.EBELN = :po AND e.BEWTP = 'F' AND e.KSCHL IN ('ZFEQ','ZPKQ')" + gw.mandt("e"),
        po=po,
    )


def has_freight_packing(gw, po: str) -> bool:
    """True when this PO has freight (ZFEQ) or packing (ZPKQ) condition rows in EKBE — a strong signal
    that the invoice is raw material even when the PO doc type is ZSUB."""
    if gw is None or not po:
        return False
    try:
        return bool(_ekbz_freight_packing(gw, po))
    except Exception as exc:
        log.warning("EKBZ freight/packing check for PO %s failed: %s", po, exc)
        return False


def freight_packing_amounts(gw, po: str, grn: str, inv: str) -> dict:
    """SAP freight (ZFEQ) and packing / insurance (ZPKQ) of THIS delivery: EKBZ rows of the PO, narrowed by GRN (BELNR) and
    vendor invoice no (XBLNR). Amount = DMBTR (netted over SHKZG H / S), quantity = MENGE. One entry per PO item."""
    out = {"freight": 0.0, "packing": 0.0, "items": {}, "rows": {}}
    ten = bool(re.fullmatch(r"\d{10}", grn or ""))
    if gw is None or not po or not (ten or inv):
        return out
    rows = _ekbz_freight_packing(gw, po)
    if ten:
        rows = [r for r in rows if clean(r.get("BELNR")) == grn]
    mine = [r for r in rows if inv and norm_key(clean(r.get("XBLNR"))) == norm_key(inv)]
    rows = mine if (mine or not ten) else rows          # without a GRN the invoice number must match
    for r in rows:
        key = "freight" if clean(r.get("KSCHL")).upper() == "ZFEQ" else "packing"
        sign = -1 if clean(r.get("SHKZG")).upper() == "S" else 1     # normal delivery-cost rows are H; S offsets them
        it = out["items"].setdefault(clean(r.get("EBELP")), {"freight": 0.0, "freight_qty": 0.0, "packing": 0.0, "packing_qty": 0.0})
        it[key] = round(it[key] + sign * to_float(r.get("DMBTR")), 2)
        it[key + "_qty"] = round(it[key + "_qty"] + sign * to_float(r.get("MENGE")), 3)
        out[key] = round(out[key] + sign * to_float(r.get("DMBTR")), 2)
        row = out["rows"].setdefault(f"{clean(r.get('EBELP'))}/{clean(r.get('BUZEI'))}",   # one delivery line = one BUZEI
                                     {"qty": to_float(r.get("MENGE")), "freight": 0.0, "packing": 0.0})
        row[key] = round(row[key] + sign * to_float(r.get("DMBTR")), 2)
    for d in (out, *out["items"].values(), *out["rows"].values()):                # net value, whichever side the reversal is booked on
        for k in ("freight", "packing", "freight_qty", "packing_qty"):
            if k in d:
                d[k] = abs(d[k])
    return out


def check_sap_charges(gw, h: dict, snap: dict) -> list[str]:
    """Raw material only: freight and packing + insurance of the invoice against EKBZ - totals and row by row.
    Nothing is multiplied: invoice values are compared with the SAP amounts. A difference -> h['sap_mismatches'] (RECONCILE)."""
    h["_raw_material"] = is_raw_material_doc(gw, h)
    if not h["_raw_material"]:
        return []                                        # not a raw material invoice: EKBZ is not read
    inv_f = round(to_float(h.get("freight_charge")), 2)
    inv_p = round(to_float(h.get("loading_packing_charge")) + to_float(h.get("insurance_charge")), 2)
    tol = max(get_settings().round_tolerance, 1.0)

    def mismatch(key: str, msg: str, inv_amt: float, sap_amt: float):
        h["sap_mismatches"].append({"code": f"SAP_{key.upper()}_MISMATCH", "message": msg,
                                    "field": "freight_charge" if key == "freight" else "loading_packing_charge",
                                    "invoice_value": f"{inv_amt:,.2f}", "sap_value": f"{sap_amt:,.2f}"})
        notes.append("MISMATCH " + msg)

    notes: list[str] = []
    try:
        sap = freight_packing_amounts(gw, clean(h.get("po_number")), clean(h.get("grn_number")), clean(h.get("invoice_number")))
    except Exception as exc:
        log.warning("EKBZ freight/packing read failed: %s", exc)
        if inv_f or inv_p:
            mismatch("freight", f"Freight / packing could not be checked: EKBZ read failed ({type(exc).__name__})", inv_f, 0.0)
        return notes
    if not sap["items"] and not (inv_f or inv_p):
        return []
    snap["charges"] = sap
    for label, key, inv_amt in (("Freight", "freight", inv_f), ("Packing + insurance", "packing", inv_p)):
        if abs(inv_amt - sap[key]) <= tol:
            notes.append(f"{label} {inv_amt:,.2f} matches SAP (EKBZ) {sap[key]:,.2f}")
        else:
            mismatch(key, f"{label}: invoice {inv_amt:,.2f} vs SAP (EKBZ) {sap[key]:,.2f}", inv_amt, sap[key])
    h["_sap_charges_matched"] = bool(sap["items"]) and abs(inv_f - sap["freight"]) <= tol and abs(inv_p - sap["packing"]) <= tol
    # line by line against EKBZ DMBTR (ZFEQ = freight, ZPKQ = packing + insurance) - only while the invoice lines
    # still add up to the header (not after a manual edit). A line is paired with the SAP item having the same amounts.
    rows = (h.get("field_sources") or {}).get("_line_charges") or []
    consistent = rows and abs(sum(r["freight"] for r in rows) - inv_f) <= tol and \
        abs(sum(r["packing"] + r["insurance"] for r in rows) - inv_p) <= tol
    free = list(sap["rows"].values())
    for n, r in enumerate(rows if consistent else [], 1):
        f, p = r["freight"], round(r["packing"] + r["insurance"], 2)
        same_f = lambda x: abs(x["freight"] - f) <= tol
        same_p = lambda x: abs(x["packing"] - p) <= tol
        same_q = lambda x: abs(x["qty"] - r["qty"]) <= get_settings().qty_tolerance
        hit = None
        for test in (lambda x: same_f(x) and same_p(x), same_q, same_f, same_p):
            hit = next((x for x in free if test(x)), None)
            if hit is not None:
                break
        if hit is None:
            mismatch("freight", f"Line {n}: no EKBZ charge item for freight {f:,.2f}", f, 0.0)
            continue
        free.remove(hit)
        for label, key, inv_amt in (("freight", "freight", f), ("packing + insurance", "packing", p)):
            if abs(inv_amt - hit[key]) <= tol:
                notes.append(f"Line {n}: {label} {inv_amt:,.2f} = SAP")
            else:
                mismatch(key, f"Line {n}: {label} invoice {inv_amt:,.2f} vs SAP (EKBZ) {hit[key]:,.2f}", inv_amt, hit[key])
    return notes


def _ekpo(gw, pos: list[str]) -> list[dict]:
    hc = gw.hsn_columns().get("EKPO", [])
    cols = "".join(f", p.{c} AS HSNP_{c}" for c in hc)
    return gw.rows(f"SELECT p.EBELN, p.EBELP, p.TXZ01, p.MATNR, p.WERKS, p.MENGE, p.MEINS, p.NETPR, p.PEINH, p.NETWR, "
                   f"p.BRTWR, p.MWSKZ{cols} FROM dbo.EKPO p WHERE p.EBELN IN :pos AND COALESCE(p.LOEKZ,'') = ''"
                   + gw.mandt("p") + " ORDER BY p.EBELN, p.EBELP", pos=pos)


def is_raw_material(gw, h: dict) -> bool:
    """Plant 2002 (RAW_MATERIAL_PLANTS) by the PO items, else by the goods receipt (GRN / vendor invoice no). EKPO / EKBE only."""
    plants = raw_plants()
    if gw is None:
        return False
    if getattr(get_settings(), "sap_ekbe_only", False):          # every material / raw material invoice: EKBE + EKPO
        return True
    if not plants:
        return False
    try:
        po, grn, inv = clean(h.get("po_number")), clean(h.get("grn_number")), clean(h.get("invoice_number"))
        if is_valid_po(po):
            items = _ekpo(gw, [po])
            ws = {clean(r.get("WERKS")) for r in items if clean(r.get("WERKS"))}
            if ws and ws <= plants:
                return True
        if re.fullmatch(r"\d{10}", grn):                       # PO misread / unknown / other plant: the GRN knows its plant
            ws = {clean(r.get("WERKS")) for r in _ekbe_by_grn(gw, grn) if clean(r.get("WERKS"))}
            if ws and ws <= plants:
                return True
        if not is_valid_po(po) and inv:                        # no PO at all: the vendor's invoice no on the goods receipt
            ws = {clean(r.get("WERKS")) for r in _ekbe_by_inv(gw, inv) if clean(r.get("WERKS"))}
            if ws and ws <= plants:
                return True
    except Exception as exc:                                   # EKBE / EKPO not readable -> the normal path decides
        log.warning("raw material check failed: %s", exc)
    return False


def _grn_fits_invoice(grn_rows: list[dict], po: str, gr_po: str, h: dict, inv: str) -> bool:
    """Does this goods receipt belong to THIS invoice although the PO read from the invoice is another PO?
    Any of: the vendor invoice no on the GR is the invoice's; the GR value adds up to the invoice value (within 0.5 %, with or without
    the freight / packing charges); or the PO read differs from the GR's PO by at most 2 digits (a misread handwritten digit)."""
    refs = {norm_key(clean(r.get("XBLNR"))) for r in grn_rows if clean(r.get("XBLNR"))}
    if inv and norm_key(inv) in refs:
        return True
    gr_val = sum(to_float(r.get("DMBTR")) for r in grn_rows)
    sub = to_float(h.get("subtotal"))
    chg = sum(to_float(h.get(k)) for k in ("freight_charge", "loading_packing_charge", "insurance_charge"))
    if gr_val > 0 and sub > 0 and any(abs(gr_val - v) <= 0.005 * v for v in (sub, sub - chg) if v > 0):
        return True
    return len(po) == len(gr_po) and sum(a != b for a, b in zip(po, gr_po)) <= 2


def enrich_raw_material(gw, h: dict, lines: list[dict], allow_grn_switch: bool = True) -> list[str]:
    cfg = get_settings()
    notes: list[str] = []
    src = h.setdefault("field_sources", {})
    h["sap_checked"] = True
    h["sap_mismatches"], h["line_mismatches"], h["grn_ambiguous"] = [], [], []
    h["_raw_material"] = is_raw_material_doc(gw, h)          # raw material line tolerance: by document type, not plant
    h["po_in_sap"], h["grn_in_sap"] = False, False
    h["multi_po_flag"], h["red_flag_reason"] = False, ""
    snap = {"checked_at": datetime.now(timezone.utc).isoformat(), "grn": clean(h.get("grn_number")), "po": {}, "po_items": [],
            "gr_rows": [], "pos": [], "hsn": {}, "source": "EKBE + EKPO only"}
    po, grn, inv = clean(h.get("po_number")), clean(h.get("grn_number")), clean(h.get("invoice_number"))
    ten = bool(re.fullmatch(r"\d{10}", grn))
    try:
        po_rows: list[dict] = []
        # ---- 1) the GRN on the invoice: which PO / plant does EKBE give it ------------------------------------------
        grn_rows = _ekbe_by_grn(gw, grn) if ten else []
        if grn_rows:
            gpos = sorted({clean(r["EBELN"]) for r in grn_rows if clean(r.get("EBELN"))})
            if is_valid_po(po) and po not in gpos:
                known = _ekpo(gw, [po])
                if not known and len(gpos) == 1 and is_processable_po(gpos[0]) and allow_grn_switch:
                    notes.append(f"PO {po} (read from the invoice) does not exist in SAP - PO {gpos[0]} taken from SAP SQL "
                                 f"(EKBE: GRN {grn}). Please verify it.")
                    po = gpos[0]
                    h["po_number"], src["po_number"] = po, "SAP_EKBE"
                elif allow_grn_switch and len(gpos) == 1 and is_processable_po(gpos[0]) and _grn_fits_invoice(grn_rows, po, gpos[0], h, inv):
                    # the PO read from the invoice (often a misread last digit of the hand-written PO) is another PO than the one of the
                    # GRN, but the GRN clearly belongs to THIS invoice -> the GRN's PO is the PO
                    notes.append(f"PO {po} (read from the invoice) is not the PO of GRN {grn} - PO {gpos[0]} taken from SAP SQL "
                                 f"(EKBE: GRN {grn} fits this invoice). Please verify it.")
                    po = gpos[0]
                    h["po_number"], src["po_number"] = po, "SAP_EKBE"
                else:
                    notes.append(f"GRN {grn} exists in SAP (EKBE) but for PO {', '.join(gpos)} - not this invoice's PO {po}")
                    grn_rows = []
            elif not is_valid_po(po):
                if len(gpos) == 1:
                    po = gpos[0]
                    h["po_number"], src["po_number"] = po, "SAP_EKBE"
                    notes.append(f"PO {po} was NOT read from the invoice - taken from SAP SQL (EKBE: GRN {grn}). Please verify it.")
                else:
                    h["po_suggestions"] = gpos[:5]
                    notes.append(f"PO not read from the invoice and GRN {grn} belongs to several POs ({', '.join(gpos[:5])}) - enter it manually")
        # ---- 2) no usable GRN: vendor invoice no (EKBE.XBLNR) / PO + line items ---------------------------------------
        if not grn_rows and allow_grn_switch:
            by_inv = _ekbe_by_inv(gw, inv) if inv else []
            by_inv_all = list(by_inv)
            if is_valid_po(po):
                by_inv = [r for r in by_inv if clean(r["EBELN"]) == po]
            ipos = sorted({clean(r["EBELN"]) for r in by_inv if clean(r.get("EBELN"))})
            if not is_valid_po(po) and by_inv:
                if len(ipos) == 1 and is_processable_po(ipos[0]):
                    po = ipos[0]
                    h["po_number"], src["po_number"] = po, "SAP_EKBE"
                    notes.append(f"PO {po} was NOT read from the invoice - taken from SAP SQL (EKBE: invoice no {inv}). Please verify it.")
                else:
                    h["po_suggestions"] = ipos[:5]
                    notes.append(f"PO not read from the invoice and SAP (EKBE) shows several POs for invoice no {inv} "
                                 f"({', '.join(ipos[:5])}) - enter it manually")
            if is_valid_po(po):
                po_rows = _ekbe_by_po(gw, po)
                found, cands = find_grn(po_rows, h, lines)
                if found and re.fullmatch(r"\d{10}", found):
                    why = "not read from the invoice" if not grn else f"'{grn}' is not a goods receipt of PO {po} in EKBE"
                    notes.append(f"GRN {found}: the GRN was {why} - taken from SAP SQL (EKBE: PO {po} / invoice no {inv or '?'} / "
                                 f"line items). Please verify it.")
                    h["grn_number"], src["grn_number"], grn = found, "SAP_EKBE", found
                    grn_rows = [r for r in po_rows if clean(r["BELNR"]) == found and _is_gr(r)]
                elif cands:
                    h["grn_ambiguous"] = cands
                    notes.append(f"GRN not read from the invoice; several EKBE goods receipts fit: {', '.join(cands)}")
                else:
                    pairs = sorted({(clean(r["EBELN"]), clean(r["BELNR"])) for r in by_inv_all
                                    if clean(r.get("EBELN")) and re.fullmatch(r"\d{10}", clean(r.get("BELNR")))})
                    if len(pairs) == 1 and is_processable_po(pairs[0][0]):
                        # PO / GRN read from the invoice do not fit, but SAP holds exactly ONE goods receipt with THIS vendor invoice no
                        new_po, new_grn = pairs[0]
                        notes.append(f"PO {po} / GRN {grn or 'blank'} (read from the invoice) do not fit SAP - PO {new_po} / GRN {new_grn} "
                                     f"taken from SAP SQL (EKBE: invoice no {inv}). Please verify it.")
                        po, grn = new_po, new_grn
                        h["po_number"], h["grn_number"] = po, grn
                        src["po_number"] = src["grn_number"] = "SAP_EKBE"
                        po_rows = _ekbe_by_po(gw, po)
                        grn_rows = [r for r in po_rows if clean(r["BELNR"]) == grn and _is_gr(r)]
                    else:
                        notes.append(f"No EKBE goods receipt of PO {po} fits the invoice (GRN {grn or 'blank'})")
        # ---- 3) the goods receipt must carry THIS invoice's number (EKBE.XBLNR): a different one = wrong PO / GRN read ----
        if grn_rows and inv and allow_grn_switch:
            refs = {norm_key(clean(r.get("XBLNR"))) for r in grn_rows if clean(r.get("XBLNR"))}
            if refs and norm_key(inv) not in refs:
                by_inv = _ekbe_by_inv(gw, inv)
                pairs = sorted({(clean(r["EBELN"]), clean(r["BELNR"])) for r in by_inv if clean(r.get("EBELN")) and clean(r.get("BELNR"))})
                if len(pairs) == 1 and is_processable_po(pairs[0][0]) and re.fullmatch(r"\d{10}", pairs[0][1]):
                    new_po, new_grn = pairs[0]
                    notes.append(f"GRN {grn} / PO {po or '?'} (read from the invoice) belongs to another vendor document "
                                 f"({', '.join(sorted(refs))}), not invoice {inv} - GRN {new_grn} / PO {new_po} taken from SAP SQL "
                                 f"(EKBE: invoice no {inv}). Please verify it.")
                    po, grn = new_po, new_grn
                    h["po_number"], h["grn_number"] = po, grn
                    src["po_number"] = src["grn_number"] = "SAP_EKBE"
                    grn_rows = [r for r in by_inv if clean(r["BELNR"]) == grn]
                    po_rows = _ekbe_by_po(gw, po)
                elif len(pairs) > 1:
                    notes.append(f"GRN {grn} carries another vendor invoice no ({', '.join(sorted(refs))}) and invoice {inv} is on "
                                 f"several goods receipts ({', '.join(g for _, g in pairs[:5])}) - check PO / GRN manually")
        if is_valid_po(po) and not po_rows:
            po_rows = _ekbe_by_po(gw, po)
    except Exception as exc:                                     # EKBE / EKPO not readable
        log.warning("raw material SAP read failed: %s", exc)
        h["sap_checked"] = False
        return notes + [f"SAP (EKBE / EKPO) could not be read for this raw material invoice: {type(exc).__name__}"]

    gr_all = [r for r in (po_rows or grn_rows) if _is_gr(r) and clean(r["BELNR"]) == clean(h.get("grn_number")) and
              (not is_valid_po(po) or clean(r["EBELN"]) == po)]
    cancelled = {_ref(r) for r in po_rows if clean(r.get("BWART")) == "102"}
    if clean(h.get("grn_number")) in cancelled:
        notes.append(f"GRN {h['grn_number']} was cancelled in SAP (EKBE movement type 102) - invoice cannot be posted")
        gr_all = []
    from .sapconfirm import own_rows
    gr = own_rows(gr_all, h.get("invoice_number"))
    h["grn_in_sap"] = bool(gr)
    pos_all = sorted({clean(r["EBELN"]) for r in gr} | ({po} if is_valid_po(po) else set()))
    snap["pos"], h["po_list"] = pos_all, ", ".join(pos_all)
    snap["grn"] = clean(h.get("grn_number"))
    items: list[dict] = []
    if pos_all:
        try:
            items = _ekpo(gw, pos_all)
        except Exception as exc:
            log.warning("EKPO read failed: %s", exc)
            notes.append(f"EKPO (PO items) could not be read: {type(exc).__name__}")
    h["po_in_sap"] = bool(items) or bool(po_rows)
    if is_valid_po(po) and not h["po_in_sap"]:
        notes.append(f"PO {po} not found in SAP (EKBE / EKPO)")
    ekpo_map = {(clean(r["EBELN"]), clean(r["EBELP"])): r for r in items}
    own = [r for r in items if clean(r["EBELN"]) == po] or items
    snap["po"] = {"EBELN": po} if po else {}
    hc = gw.hsn_columns().get("EKPO", [])

    if gr:
        grn_no = clean(h["grn_number"])
        vals = [to_float(r.get("DMBTR")) for r in gr]
        if vals and all(v > 0 for v in vals):
            h["grn_amount"], src["grn_amount"] = round(sum(vals), 2), "SAP_EKBE"
        else:
            h["grn_amount"] = None
            notes.append("GR value not compared with invoice (EKBE rows carry zero value)")
        werks = next((clean(r.get("WERKS")) for r in gr if clean(r.get("WERKS"))), "") or \
            next((clean(r.get("WERKS")) for r in own if clean(r.get("WERKS"))), "")
        if werks:
            h["plant_code"], src["plant_code"], h["plant_source"], h["sap_plant"] = werks, "SAP_EKBE", "SAP_EKBE", werks
        budat = fmt_sap_date(gr[0].get("BUDAT"))
        if budat:
            h["grn_date"], src["grn_date"] = budat, "SAP_EKBE"
        if not h.get("invoice_number"):
            refs = sorted({clean(r.get("XBLNR")) for r in gr if clean(r.get("XBLNR"))})
            if len(refs) == 1:
                h["invoice_number"], src["invoice_number"] = refs[0], "SAP_EKBE"
                notes.append(f"invoice_number <- SAP_EKBE (XBLNR of GRN {grn_no}): {refs[0]}")
        # tax code: EKPO.MWSKZ of the PO items on this goods receipt (EKBE.MWSKZ is empty)
        on_grn = {(clean(r["EBELN"]), clean(r["EBELP"])) for r in gr}
        pick = [r for r in items if (clean(r["EBELN"]), clean(r["EBELP"])) in on_grn and clean(r.get("MWSKZ"))] or \
               [r for r in own if clean(r.get("MWSKZ"))]
        if pick:
            h["sap_tax_code"], src["sap_tax_code"] = clean(pick[0]["MWSKZ"]), "SAP_EKPO"
            snap["gr_tax_code"] = h["sap_tax_code"]
        # HSN as SAP knows it - comparison only
        scope = [r for r in items if (clean(r["EBELN"]), clean(r["EBELP"])) in on_grn] or own
        for c in hc:
            vs = sorted({norm_hsn(r.get(f"HSNP_{c}")) for r in scope if norm_hsn(r.get(f"HSNP_{c}"))})
            if vs:
                snap["hsn"][f"EKPO.{c}"] = vs
        h["sap_hsn"] = ", ".join(sorted({v for vs in snap["hsn"].values() for v in vs}))
        # the rows in the shape the screens / the matcher know (MSEG-like), item text from EKPO.TXZ01
        grr = [{"MBLNR": clean(r["BELNR"]), "MJAHR": clean(r.get("GJAHR")), "BWART": clean(r.get("BWART")),
                "EBELN": clean(r["EBELN"]), "EBELP": clean(r["EBELP"]), "WERKS": clean(r.get("WERKS")),
                "MENGE": to_float(r.get("MENGE")), "MEINS": clean(ekpo_map.get((clean(r["EBELN"]), clean(r["EBELP"])), {}).get("MEINS")),
                "DMBTR": to_float(r.get("DMBTR")), "XBLNR_MKPF": clean(r.get("XBLNR")), "BUDAT_MKPF": r.get("BUDAT"),
                "SGTXT": clean(ekpo_map.get((clean(r["EBELN"]), clean(r["EBELP"])), {}).get("TXZ01")), "SMBLN": ""}
               for r in gr]
        snap["gr_rows"] = json_safe(grr)
        snap["po_items"] = json_safe([r for r in own if (clean(r["EBELN"]), clean(r["EBELP"])) in on_grn] or own)
        vision = [l for l in lines if l.get("source", "VISION") == "VISION"]
        if vision:
            tol_pct = cfg.raw_line_amount_tolerance_pct if h.get("_raw_material") else 0.0
            h["line_mismatches"], extra = compare_lines(vision, grr, ekpo_map, merge=True, amount_tol_pct=tol_pct)
            if h["line_mismatches"]:                       # the goods receipt may hold the charges too (or not): try the other reading
                for amounts in amount_variants(h, lines):
                    if len(amounts) != len(lines):
                        continue
                    alt = [dict(l, amount=a) for l, a in zip(lines, amounts) if l.get("source", "VISION") == "VISION"]
                    alt_mm, alt_extra = compare_lines(alt, grr, ekpo_map, merge=True, amount_tol_pct=tol_pct)
                    if len(alt_mm) < len(h["line_mismatches"]):
                        h["line_mismatches"], extra = alt_mm, alt_extra
                        for l, a in zip(vision, [a for l, a in zip(lines, amounts) if l.get("source", "VISION") == "VISION"]):
                            l["amount"] = a
                        for src_l, alt_l in zip(vision, alt):
                            for k in ("gr_quantity", "gr_amount", "gr_row", "line_status", "gr_po", "gr_item", "sap_item_hsn", "merged_with"):
                                if k in alt_l:
                                    src_l[k] = alt_l[k]
                        notes.append("Line amounts include / exclude the freight and loading & packing share to match the goods receipt value")
            fixed = False
            for n, l in enumerate(vision, 1):                # one digit of the quantity misread (8466 read as 8465): the AMOUNT fits the GR quantity
                q, r, a = to_float(l.get("quantity")), to_float(l.get("rate")), to_float(l.get("amount"))
                gq = to_float(l.get("gr_quantity"))
                if q > 0 and gq > 0 and r > 0 and a > 0 and q != gq and abs(q - gq) <= max(1.0, 0.002 * gq) \
                        and abs(a - gq * r) <= max(1.0, 0.0005 * a) and abs(a - gq * r) < abs(a - q * r):
                    notes.append(f"Line {n}: quantity {q:g} -> {gq:g} (the amount {a:,.2f} = {gq:g} x {r:g}, same as the SAP goods receipt) - "
                                 f"quantity digit misread, corrected. Please verify")
                    l["quantity"] = gq
                    fixed = True
            if fixed:
                h["line_mismatches"], extra = compare_lines(vision, grr, ekpo_map, merge=True, amount_tol_pct=tol_pct)
            for n, l in enumerate(vision, 1):                # quantity and amount are on the goods receipt but the rate was misread
                q, r, a = to_float(l.get("quantity")), to_float(l.get("rate")), to_float(l.get("amount"))
                gq, ga = to_float(l.get("gr_quantity")), to_float(l.get("gr_amount"))
                if q > 0 and a > 0 and gq > 0 and ga > 0 and abs(q - gq) <= 0.0005 * gq and abs(a - ga) <= max(1.0, 0.002 * ga) \
                        and (r <= 0 or abs(q * r - a) > max(1.0, 0.002 * a)):
                    notes.append(f"Line {n}: rate {r:g} did not fit quantity x amount - rate corrected to {a / q:,.2f} "
                                 f"(quantity {q:g} and amount {a:,.2f} agree with the SAP goods receipt)")
                    l["rate"] = round(a / q, 2)
            for l in vision:
                item = ekpo_map.get((l.get("gr_po", ""), l.get("gr_item", "")))
                if item:
                    vs = sorted({norm_hsn(item.get(f"HSNP_{c}")) for c in hc if norm_hsn(item.get(f"HSNP_{c}"))})
                    l["sap_item_hsn"] = ", ".join(vs)
            for m in h["line_mismatches"]:
                notes.append("MISMATCH " + m["message"])
            if not h["line_mismatches"]:
                notes.append(f"All {len(vision)} invoice lines match the EKBE goods receipt (qty and amount)")
        for l in lines:
            if not l.get("plant_code") and h.get("plant_code"):
                l["plant_code"] = h["plant_code"]
    else:
        notes.append(f"No goods receipt found in SAP (EKBE) for invoice {inv or '?'} / PO {po or '?'} / GRN {grn or '?'}")
        h["grn_amount"] = None
        if own:                                                # still show the PO's tax code / HSN
            tc = next((clean(r.get("MWSKZ")) for r in own if clean(r.get("MWSKZ"))), "")
            if tc:
                h["sap_tax_code"], src["sap_tax_code"] = tc, "SAP_EKPO"
            vs = sorted({norm_hsn(r.get(f"HSNP_{c}")) for r in own for c in hc if norm_hsn(r.get(f"HSNP_{c}"))})
            h["sap_hsn"] = ", ".join(vs)
            snap["po_items"] = json_safe(own)
    if is_valid_po(po):
        notes += check_sap_charges(gw, h, snap)
    h["sap_snapshot"] = json_safe(snap)
    notes.insert(0, "SAP checked with EKBE + EKPO only (plant %s)" % (h.get("plant_code") or "?"))
    return notes
