"""Raw material invoices: Freight, Loading & Packing (and Insurance) charges.

What the sample invoices (Global Aluminium) show - checked row by row:
    Freight             = quantity (KG) x 3      e.g. 20,110 KG -> 60,330.00   3,677 KG -> 11,031.00   8,466 KG -> 25,398.00
    Loading & Packing   = quantity (KG) x 1      e.g. 20,110 KG -> 20,110.00   3,677 KG ->  3,677.00
    Insurance           = quantity (KG) x 0.2    e.g. 20,110 KG ->  4,022.00   (printed in the same "Packing/Insurance" column)
All of them are INSIDE the printed taxable value (GST is charged on them) and INSIDE the SAP goods receipt value:
    SAP PO price 412.22 + 3 + 1 + 0.2 = 416.42 per KG -> EKBE / MSEG value of 20,110 KG = 8,374,206.20
    invoice: material 82,89,643.65 + 20,110 + 60,330 + 4,022 = taxable 83,74,105.65 (row "Amount" column).
So a line is compared with SAP by its FULL row amount (material + charges). Sunflag prints "Freight Charges" /
"Loading and Packing Charges" in the totals block (0.00 on the samples).

What this module does (nothing happens for an invoice without such charges - material and subcontract stay as they are):
  * keeps the three charges as header fields (freight_charge / loading_packing_charge / insurance_charge),
  * a line that carries only the MATERIAL amount while the taxable value also contains the charges gets its share of the
    charges (by quantity) so that it can be compared with the goods receipt,
  * charges that the model did not read are derived from the taxable value when exactly one rate combination explains them,
  * checks the printed charges against quantity x rate (RECON review, never a block).
"""

from __future__ import annotations

from ..config import get_settings
from .textutil import to_float

CHARGE_KEYS = ("freight_charge", "loading_packing_charge", "insurance_charge")


def _num(v) -> float:
    n = to_float(v)
    return round(n, 2) if n and n > 0 else 0.0           # a charge is never negative


def charges_total(h: dict) -> float:
    return round(sum(_num(h.get(k)) for k in CHARGE_KEYS), 2)


def total_quantity(lines: list[dict]) -> float:
    return round(sum(to_float(l.get("quantity")) for l in lines if to_float(l.get("quantity")) > 0), 3)


def expected(qty: float) -> dict:
    cfg = get_settings()
    return {"freight_charge": round(qty * cfg.freight_rate_per_unit, 2),
            "loading_packing_charge": round(qty * cfg.loading_packing_rate_per_unit, 2),
            "insurance_charge": round(qty * cfg.insurance_rate_per_unit, 2)}


def _tol(amount: float, rows: int = 1) -> float:
    return max(1.0, 0.5 * max(rows, 1), amount * 0.0002)


def _derive(h: dict, lines: list[dict]) -> str:
    """No charge was read but the line amounts are lower than the taxable value: if exactly ONE combination of the known
    per-unit rates explains the difference, those are the charges."""
    cfg = get_settings()
    sub = to_float(h.get("subtotal"))
    amts = [to_float(l.get("amount")) for l in lines if to_float(l.get("amount")) > 0]
    qty = total_quantity(lines)
    if sub <= 0 or not amts or qty <= 0:
        return ""
    resid = round(sub - sum(amts), 2)
    if resid <= _tol(sub, len(lines)):
        return ""
    rates = {"freight_charge": cfg.freight_rate_per_unit, "loading_packing_charge": cfg.loading_packing_rate_per_unit,
             "insurance_charge": cfg.insurance_rate_per_unit}
    names = [k for k, r in rates.items() if r > 0]
    hits = []
    for mask in range(1, 1 << len(names)):
        pick = [names[i] for i in range(len(names)) if mask >> i & 1]
        if abs(sum(qty * rates[k] for k in pick) - resid) <= _tol(resid, len(lines)):
            hits.append(pick)
    if len(hits) != 1:
        return ""
    for k in hits[0]:
        h[k] = round(qty * rates[k], 2)
    return (f"Charges not read from the invoice: taxable value {sub:,.2f} is {resid:,.2f} more than the line amounts - "
            f"that equals quantity {qty:g} x the usual rates ({', '.join(k.replace('_charge', '').replace('_', ' ') for k in hits[0])}). "
            f"Please verify.")


def _add_to_lines(h: dict, lines: list[dict]) -> bool:
    """The lines carry the MATERIAL amount (the 'Material Amount' column) while the taxable value also holds the charges:
    each line gets its share of the charges (they are per KG, so by quantity) -> the line amount SAP knows."""
    tot, sub = charges_total(h), to_float(h.get("subtotal"))
    live = [l for l in lines if to_float(l.get("amount")) > 0]
    if tot <= 0 or not live or sub <= 0:
        return False
    s0 = sum(to_float(l["amount"]) for l in live)
    if abs(s0 + tot - sub) > _tol(sub, len(live)) or abs(s0 - sub) <= _tol(sub, len(live)):
        return False
    qty = sum(to_float(l.get("quantity")) for l in live)
    left = tot
    for i, l in enumerate(live):
        share = (round(tot * to_float(l.get("quantity")) / qty, 2) if qty > 0 else round(tot * to_float(l["amount"]) / s0, 2))
        if i == len(live) - 1:
            share = round(left, 2)
        left = round(left - share, 2)
        l["material_amount"] = to_float(l["amount"])
        l["amount"] = round(to_float(l["amount"]) + share, 2)
        if to_float(l.get("quantity")) > 0:
            l["rate"] = round(l["amount"] / to_float(l["quantity"]), 4)
    return True


def apply_raw_charges(h: dict, lines: list[dict]) -> list[str]:
    """Called once after the vision read (normalize). Returns notes (shown in the invoice's evidence notes)."""
    notes: list[str] = []
    for k in CHARGE_KEYS:
        h[k] = _num(h.get(k))
    notes += repair_totals(h, lines)
    if charges_total(h) <= 0:
        msg = _derive(h, lines)
        if msg:
            notes.append(msg)
    if charges_total(h) > 0 and _add_to_lines(h, lines):
        notes.append("Line amounts were the material amount only - their share of freight / loading & packing / insurance "
                     "was added (the SAP goods receipt value contains these charges).")
    return notes


def check_raw_charges(h: dict, lines: list[dict]) -> list[dict]:
    """Rule checks. Returns [{code, message, field, invoice_value, expected}] (RECON level in validate.py)."""
    out: list[dict] = []
    if charges_total(h) <= 0:
        return out
    cfg = get_settings()
    qty = total_quantity(lines)
    exp = expected(qty) if qty > 0 else {}
    rules = (("freight_charge", "FREIGHT_RATE_MISMATCH", "Freight", cfg.freight_rate_per_unit),
             ("loading_packing_charge", "LOADING_PACKING_MISMATCH", "Loading and packing", cfg.loading_packing_rate_per_unit),
             ("insurance_charge", "INSURANCE_RATE_MISMATCH", "Insurance", cfg.insurance_rate_per_unit))
    for key, code, label, rate in rules:
        val = _num(h.get(key))
        if val <= 0 or rate <= 0 or not exp:
            continue
        if abs(val - exp[key]) > _tol(exp[key], len(lines)):
            out.append({"code": code, "field": key, "invoice_value": f"{val:,.2f}", "expected": f"{exp[key]:,.2f}",
                        "message": f"{label} charge {val:,.2f} is not quantity {qty:g} x {rate:g} = {exp[key]:,.2f}"})
    return out


def repair_totals(h: dict, lines: list[dict]) -> list[str]:
    """Two reading slips seen on raw material invoices (Hindalco):
    1. a TOTAL row of the item table read as one more item (its quantity and amount = the sum of the real items) - dropped;
    2. the printed invoice total (taxable + GST) read as 'taxable value': taxable value + tax then counts the tax twice.
       Signature: sum of the line amounts + tax = the 'taxable value' -> taxable = line amounts (+ charges), total = that value."""
    notes: list[str] = []
    live = [l for l in lines if to_float(l.get("amount")) > 0]
    if len(live) >= 3:
        for l in list(live):
            others = [o for o in live if o is not l]
            sa, sq = sum(to_float(o["amount"]) for o in others), sum(to_float(o.get("quantity")) for o in others)
            if abs(to_float(l["amount"]) - sa) <= max(1.0, sa * 0.0002) and \
                    (sq <= 0 or abs(to_float(l.get("quantity")) - sq) <= max(0.01, sq * 0.0002)):
                lines.remove(l)
                live = others
                notes.append(f"Line '{str(l.get('item'))[:40]}' is the TOTAL row of the item table (it equals all other lines "
                             f"added up) - not an item, removed.")
                break
    sub = to_float(h.get("subtotal"))
    tax = sum(to_float(h.get(k)) for k in ("cgst", "sgst", "igst"))
    amts = sum(to_float(l.get("amount")) for l in lines if to_float(l.get("amount")) > 0)
    if sub > 0 and tax > 0 and amts > 0 and abs(sub - amts) > _tol(sub, len(lines)) \
            and abs(amts + tax - sub) <= max(2.0, sub * 0.0002):
        taxable = round(amts + charges_total(h) * 0, 2)
        notes.append(f"Taxable value {sub:,.2f} = line amounts {amts:,.2f} + GST {tax:,.2f}: the printed invoice total was read "
                     f"as taxable value - taxable value set to {taxable:,.2f}, total {sub:,.2f}.")
        h["total"], h["subtotal"] = round(sub, 2), taxable
    return notes
