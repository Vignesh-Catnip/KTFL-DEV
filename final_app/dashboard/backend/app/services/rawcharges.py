"""Raw material invoices: Freight, Loading & Packing (and Insurance) charges.

What the sample invoices (Global Aluminium) show - checked row by row:
    Freight             = quantity (KG) x 3      e.g. 20,110 KG -> 60,330.00   3,677 KG -> 11,031.00   8,466 KG -> 25,398.00
    Loading & Packing   = quantity (KG) x 1      e.g. 20,110 KG -> 20,110.00   3,677 KG ->  3,677.00
    Insurance           = quantity (KG) x 0.2    e.g. 20,110 KG ->  4,022.00   (printed in the same "Packing/Insurance" column)
All of them are INSIDE the printed taxable value (GST is charged on them):
    material 82,89,643.65 + 20,110.00 + 60,330.00 + 4,022.00 = taxable 83,74,105.65.
Sunflag prints "Freight Charges" / "Loading and Packing Charges" in the totals block (0.00 on the samples).

What this module does (nothing happens for an invoice without such charges - material 51/61 and subcontract 83 stay as they are):
  * keeps the three charges as header fields (freight_charge / loading_packing_charge / insurance_charge),
  * material_value = taxable value - charges  = what the goods receipt in SAP must be compared with,
  * a line amount that still contains its share of the charges (the invoice's "Amount" column) is brought back to the material value,
  * charges that the model did not read are derived from the taxable value when exactly one rate combination explains them.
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


def set_material_value(h: dict) -> float:
    """h['material_value'] = taxable value without the charges (0.0 = no charges on this invoice)."""
    tot, sub = charges_total(h), to_float(h.get("subtotal"))
    h["material_value"] = round(sub - tot, 2) if tot > 0 and sub > tot else 0.0
    return h["material_value"]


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


def _strip_from_lines(h: dict, lines: list[dict]) -> bool:
    """The model took the invoice's row 'Amount' (material + charges). Take each line's share of the charges off again
    (the charges are per KG, so the share is by quantity)."""
    tot = charges_total(h)
    sub = to_float(h.get("subtotal"))
    live = [l for l in lines if to_float(l.get("amount")) > 0]
    if tot <= 0 or not live or sub <= 0:
        return False
    if abs(sum(to_float(l["amount"]) for l in live) - sub) > _tol(sub, len(live)):
        return False                                       # lines are already the material value
    qty = sum(to_float(l.get("quantity")) for l in live)
    left = tot
    for i, l in enumerate(live):
        share = (round(tot * to_float(l.get("quantity")) / qty, 2) if qty > 0
                 else round(tot * to_float(l["amount"]) / sub, 2))
        if i == len(live) - 1:
            share = round(left, 2)
        left = round(left - share, 2)
        l["amount_incl_charges"] = to_float(l["amount"])
        l["amount"] = round(to_float(l["amount"]) - share, 2)
        if to_float(l.get("quantity")) > 0:
            l["rate"] = round(l["amount"] / to_float(l["quantity"]), 4)
    return True


def apply_raw_charges(h: dict, lines: list[dict]) -> list[str]:
    """Called once after the vision read (normalize). Returns notes (shown in the invoice's evidence notes)."""
    notes: list[str] = []
    for k in CHARGE_KEYS:
        h[k] = _num(h.get(k))
    if charges_total(h) <= 0:
        msg = _derive(h, lines)
        if msg:
            notes.append(msg)
    if charges_total(h) <= 0:
        h["material_value"] = 0.0
        return notes
    if _strip_from_lines(h, lines):
        notes.append("Line amounts included the freight / loading & packing charges - their share was taken off "
                     "so the lines show the material value (compared with the goods receipt).")
    set_material_value(h)
    return notes


def check_raw_charges(h: dict, lines: list[dict]) -> list[dict]:
    """Rule checks. Returns [{code, message, field, invoice_value, expected}] (RECON level in validate.py)."""
    out: list[dict] = []
    tot = charges_total(h)
    if tot <= 0:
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
    sub = to_float(h.get("subtotal"))
    live = [to_float(l.get("amount")) for l in lines if to_float(l.get("amount")) > 0]
    if sub > 0 and live:
        diff = round(sub - tot - sum(live), 2)
        if abs(diff) > _tol(sub, len(live)):
            out.append({"code": "CHARGES_MISMATCH", "field": "subtotal", "invoice_value": f"{sub:,.2f}",
                        "expected": f"{round(sum(live) + tot, 2):,.2f}",
                        "message": (f"Taxable value {sub:,.2f} differs from line amounts {sum(live):,.2f} + charges "
                                    f"{tot:,.2f} (freight {_num(h.get('freight_charge')):,.2f}, loading & packing "
                                    f"{_num(h.get('loading_packing_charge')):,.2f}, insurance "
                                    f"{_num(h.get('insurance_charge')):,.2f}) by {diff:,.2f}")})
    return out
