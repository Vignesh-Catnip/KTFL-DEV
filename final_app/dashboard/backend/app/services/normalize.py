"""Turn the vision model's JSON into the working 'header' dict + line list used by every later step."""
from __future__ import annotations

import re

from ..config import get_settings
from .rawcharges import apply_raw_charges
from .textutil import (clean, clean_po, fix_amounts, is_ktfl_po, fix_gstin, repair_gstin, split_double_gstin,
                       format_date, is_valid_po, to_float)


def new_header(filename: str = "") -> dict:
    """Every key the pipeline reads, with safe defaults (so SAP / validation never hit KeyError)."""
    return {
        "filename": filename, "vendor": "", "invoice_number": "", "invoice_date": "",
        "po_number": "", "po_hand": [], "po_numbers_printed": [], "gstin": "", "hsn_sac": "", "vendor_code": "",
        "plant_code": "", "plant_source": "", "company_code": "", "currency": "INR", "invoice_type": "", "po_doc_type": "", "service_entry_sheet": "",
        "subtotal": 0.0, "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "total_tax": 0.0, "total": 0.0,
        "freight_charge": 0.0, "loading_packing_charge": 0.0, "insurance_charge": 0.0,
        "gst_rate_printed": 0.0, "buyer_gstin": "", "grn_number": "", "handwritten_references": "", "confidence": 0.0,
        "tax_code": "", "po_date": "", "grn_date": "", "grn_amount": None,
        "po_list": "", "multi_po_flag": False, "red_flag_reason": "",
        "gst_percent": None, "gst_percent_component": None, "gst_nature": "",
        "gst_tax_code": "", "gst_tax_code_desc": "", "sap_tax_code": "", "tax_code_match": None,
        "sap_hsn": "", "hsn_match": None,
        "completeness": None, "sap_checked": False, "grn_in_sap": False, "po_in_sap": False,
        "sap_mismatches": [], "line_mismatches": [],
        "field_sources": {}, "sap_snapshot": {}, "variance_amount": None,
        "approved_variance": False,
    }


_COUNT_UOM = {"KG", "NOS", "NO", "PC", "PCS", "EA", "NR", "UNT", "KGS"}


def repair_line_qty(lines: list[dict]) -> list[str]:
    """A quantity with a misread digit (3677 / 846.5 / 5287 for 3677 / 8466 / 5287): when qty x rate is far from the amount but
    amount / rate is a clean WHOLE number (KG / NOS ...), the printed rate and amount are right and the quantity is amount / rate."""
    notes = []
    for i, l in enumerate(lines, 1):
        q, r, a = to_float(l.get("quantity")), to_float(l.get("rate")), to_float(l.get("amount"))
        if not (q > 0 and r > 0 and a > 0) or abs(q * r - a) <= max(1.0, 0.002 * a):
            continue
        cand = a / r
        if str(l.get("uom") or "").upper().strip(". ") in _COUNT_UOM and abs(cand - round(cand)) <= max(0.01, 0.00002 * cand) and abs(cand - q) / cand > 0.05:
            notes.append(f"Line {i}: quantity {q:g} x rate {r:g} does not give the amount {a:,.2f}; amount / rate = {round(cand):g} - "
                         f"quantity corrected (please verify)")
            l["quantity"] = float(round(cand))
    return notes


_NOT_AN_ITEM = re.compile(r"^\s*(whether\s+the\s+tax|reverse\s+charge|(sub\s*)?total\b|grand\s+total)", re.I)


_REVIEW_FIELDS = {"invoice_number": "invoice_number", "invoice_date": "invoice_date", "po_number": "po_number",
                  "po_number_raw": "po_number", "handwritten_po_raw": "po_number", "gstin": "gstin",
                  "subtotal": "subtotal", "cgst": "cgst", "sgst": "sgst", "igst": "igst", "total": "total",
                  "lines": "lines"}


def _review_flags(flags, qty_notes: list[str]) -> dict[str, str]:
    """{field: reason} for the values a person has to check (only fields that matter for posting)."""
    out: dict[str, str] = {}
    for f in list(flags or []) + [{"field": "lines", "reason": n} for n in qty_notes]:
        key = _REVIEW_FIELDS.get(str(f.get("field") or "").split("[")[0].split(".")[0])
        if key:
            out[key] = (out[key] + "; " if key in out else "") + str(f.get("reason") or "unclear")
    return {k: v[:300] for k, v in out.items()}


def _drop_repeats(lines: list[dict], subtotal: float) -> list[dict]:
    """Two identical rows are real when the invoice adds up with both (two trips at the same price). A repeat is removed
    only when keeping it makes the rows exceed the printed taxable value (the model listed a row twice)."""
    if subtotal <= 0 or sum(l["amount"] for l in lines) <= subtotal + max(1.5, subtotal * 0.0005):
        return lines
    seen, out = set(), []
    for l in lines:
        key = (l["item"].lower(), l["quantity"], l["rate"], l["amount"])
        if key not in seen:
            seen.add(key)
            out.append(l)
    return out


def normalize(data: dict, filename: str):
    """Vision JSON -> (header, lines). HSN is kept ONLY if the invoice itself prints it."""
    cfg = get_settings()
    data = data if isinstance(data, dict) else {}
    sub, cgst, sgst, igst, tax, total = (to_float(data.get(k)) for k in
                                         ("subtotal", "cgst", "sgst", "igst", "total_tax", "total"))
    if cfg.extraction_derive_amounts:                     # old behaviour: fill a missing subtotal / total
        sub, cgst, sgst, igst, tax, total = fix_amounts(sub, cgst, sgst, igst, tax, total)
    elif not tax:
        tax = round(cgst + sgst + igst, 2)                # sum of the printed tax amounts (needed for the GST %)

    hsn_inv = re.sub(r"[^\d]", "", clean(data.get("hsn_sac")))
    lines = []
    for l in data.get("lines") or []:
        if not isinstance(l, dict):
            continue
        item = re.sub(r"\s+", " ", clean(l.get("item") or l.get("description"))).strip()    # one line (no line breaks)
        amt = to_float(l.get("amount"))
        if not item or _NOT_AN_ITEM.match(item):             # a footer / total row the model took as an item
            continue
        lines.append({"item": item, "quantity": to_float(l.get("quantity")), "uom": clean(l.get("uom")),
                      "rate": to_float(l.get("rate")),
                      "hsn_sac": re.sub(r"[^\d]", "", clean(l.get("hsn_sac"))) or hsn_inv,
                      "amount": amt, "po_number": "", "po_item": "", "plant_code": "",
                      "source": "VISION",
                      **{k: to_float(l.get(k)) for k in ("freight_amount", "packing_amount", "insurance_amount")
                         if to_float(l.get(k)) > 0}})

    lines = _drop_repeats(lines, sub)

    hw = data.get("handwritten_references") or ""
    if isinstance(hw, list):
        hw = ", ".join(map(str, hw))

    gstin_raw = clean(data.get("gstin")).upper().replace(" ", "")
    gstin = repair_gstin(fix_gstin(split_double_gstin(gstin_raw)))
    if any(gstin.startswith(p) for p in cfg.gstin_prefixes):
        gstin = ""                                         # the buyer's own GSTIN is never the vendor's

    po_all = [clean_po(p) for p in re.split(r"[,;/\s]+", clean(data.get("po_numbers_all"))) if p]

    h = new_header(filename)
    h.update({
        "vendor": clean(data.get("vendor")),
        "invoice_number": clean(data.get("invoice_number")),
        "invoice_date": format_date(clean(data.get("invoice_date"))),
        "po_number": clean_po(data.get("po_number")),
        "po_numbers_printed": sorted({p for p in po_all if is_ktfl_po(p)}),
        "po_hand": [p for p in dict.fromkeys(clean_po(x) for x in (data.get("po_hand") or [])) if is_ktfl_po(p)],
        "gstin": gstin, "hsn_sac": hsn_inv,
        "vendor_code": clean(data.get("vendor_code")),
        "plant_code": re.sub(r"[^\w]", "", clean(data.get("plant_hint")))[:20],
        "currency": clean(data.get("currency")) or "INR",
        "subtotal": round(sub, 2), "cgst": round(cgst, 2), "sgst": round(sgst, 2),
        "igst": round(igst, 2), "total_tax": round(tax, 2), "total": round(total, 2),
        "round_off": round(to_float(data.get("round_off")), 2),
        "other_charges": round(to_float(data.get("other_charges")), 2),
        "freight_charge": to_float(data.get("freight_charge")),
        "loading_packing_charge": to_float(data.get("loading_packing_charge")),
        "insurance_charge": to_float(data.get("insurance_charge")),
        "gst_rate_printed": to_float(data.get("gst_rate_percent")),
        "buyer_gstin": clean(data.get("buyer_gstin")).upper().replace(" ", "")[:15],
        "handwritten_references": clean(hw),
        "confidence": round(max(0, min(1, to_float(data.get("confidence")))) * 100, 1),
    })
    for p in h["po_hand"]:                                  # remember the hand-written PO (survives in the DB note)
        if p not in h["handwritten_references"]:
            h["handwritten_references"] = (h["handwritten_references"] + " PO " + p).strip()
    if h["plant_code"]:
        h["plant_source"] = "VISION"
    h["field_sources"] = {
        k: "VISION" for k, v in h.items()
        if k in ("vendor", "invoice_number", "invoice_date", "po_number", "gstin", "hsn_sac",
                 "vendor_code", "plant_code", "currency", "subtotal", "cgst", "sgst", "igst",
                 "total_tax", "total") and v not in ("", None, 0, 0.0, [], False, {})}
    qty_notes = repair_line_qty(lines)
    h.setdefault("evidence_notes", []).extend(qty_notes)
    review = _review_flags(data.get("review_flags"), qty_notes)
    if review:
        h["field_sources"]["_review"] = review            # stored with the invoice, so a re-check keeps it
    charge_notes = apply_raw_charges(h, lines)           # raw material: freight / loading & packing (no-op without charges)
    if charge_notes:
        h.setdefault("evidence_notes", []).extend(charge_notes)
    return h, lines
