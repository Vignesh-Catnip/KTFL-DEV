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
            # Loading & Packing = packing (qty x 1) + insurance (qty x 0.2) of the "Packing/Insurance" cell, ADDED together
            "loading_packing_charge": round(qty * (cfg.loading_packing_rate_per_unit + cfg.insurance_rate_per_unit), 2),
            "insurance_charge": 0.0}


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
    rates = {"freight_charge": cfg.freight_rate_per_unit,
             "loading_packing_charge": cfg.loading_packing_rate_per_unit + cfg.insurance_rate_per_unit}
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


def amount_variants(h: dict, lines: list[dict]) -> list[list[float]]:
    """Other readings of the line amounts the goods receipt may carry. SAP goods receipts of raw material differ: some hold the
    material only (PO price x qty), some also the freight / loading & packing (planned delivery costs in the price).
    The invoice lines are read as the 'Material Amount'; this gives the same lines WITH their share of the charges (by quantity),
    or - when the model took the last 'Amount' column - WITHOUT them. Used by the goods receipt comparison: the reading with the
    fewest differences wins."""
    tot, sub = charges_total(h), to_float(h.get("subtotal"))
    live = [i for i, l in enumerate(lines) if to_float(l.get("amount")) > 0]
    if tot <= 0 or not live or sub <= 0:
        return []
    s0 = sum(to_float(lines[i]["amount"]) for i in live)
    qty = sum(to_float(lines[i].get("quantity")) for i in live)
    sign = 0
    if abs(s0 + tot - sub) <= _tol(sub, len(live)):
        sign = 1                                           # lines = material -> add the charges
    elif abs(s0 - sub) <= _tol(sub, len(live)):
        sign = -1                                          # lines = whole row amount -> take the charges off
    if not sign:
        return []
    out = [to_float(l.get("amount")) for l in lines]
    left = tot
    for n, i in enumerate(live):
        share = round(tot * (to_float(lines[i].get("quantity")) / qty if qty > 0 else to_float(lines[i]["amount"]) / s0), 2)
        if n == len(live) - 1:
            share = round(left, 2)
        left = round(left - share, 2)
        out[i] = round(to_float(lines[i]["amount"]) + sign * share, 2)
    return [out]


_LINE_CHARGE_KEYS = ("freight_amount", "packing_amount", "insurance_amount")


def take_line_charges(h: dict, lines: list[dict]) -> list[str]:
    """Per-row Freight / Packing / Insurance read from the item table. Kept with the invoice (field_sources['_line_charges'],
    the line table has no columns for them) and, when rows carry them, the header charges are the SUM of the rows."""
    rows = []
    for l in lines:
        f, p, i = (_num(l.pop(k, 0)) for k in _LINE_CHARGE_KEYS)
        if f or p or i:
            rows.append({"qty": to_float(l.get("quantity")), "freight": f, "packing": p, "insurance": i})
    if not rows:
        return []
    h.setdefault("field_sources", {})["_line_charges"] = rows
    sums = {k: round(sum(r[k] for r in rows), 2) for k in ("freight", "packing", "insurance")}
    if sums["freight"]:
        h["freight_charge"] = sums["freight"]
    if sums["packing"] or sums["insurance"]:
        h["loading_packing_charge"], h["insurance_charge"] = round(sums["packing"] + sums["insurance"], 2), 0.0
    return [f"Charges from the item rows: freight {sums['freight']:,.2f}, packing {sums['packing']:,.2f} + insurance "
            f"{sums['insurance']:,.2f}"]


def apply_charge_read(h: dict, data: dict) -> list[str]:
    """The focused read of the charge columns replaces the first read ONLY when the invoice's own numbers agree: the rows add up
    to the printed "Total :" row, for freight, packing AND insurance. Nothing is derived from SAP or from rates."""
    rows = [r for r in (data or {}).get("rows") or [] if isinstance(r, dict) and _num(r.get("packing"))]
    tot = {k: _num((data or {}).get("total_" + k)) for k in ("freight", "packing", "insurance")}
    sums = {k: round(sum(_num(r.get(k)) for r in rows), 2) for k in tot}
    if not rows or not tot["packing"] or any(abs(sums[k] - tot[k]) > 1.0 for k in tot):
        return [f"Charge columns re-read is not consistent (rows {sums}, total row {tot}) - first read kept, please verify"]
    h["freight_charge"] = tot["freight"]
    h["loading_packing_charge"], h["insurance_charge"] = round(tot["packing"] + tot["insurance"], 2), 0.0
    src = h.setdefault("field_sources", {})
    src["_line_charges"] = [{"qty": to_float(r.get("quantity_kg")), "freight": _num(r.get("freight")),
                             "packing": _num(r.get("packing")), "insurance": _num(r.get("insurance"))} for r in rows]
    notes = [f"Charges: freight {tot['freight']:,.2f}, packing {tot['packing']:,.2f} + insurance {tot['insurance']:,.2f} "
             f"(row by row, agrees with the printed total row)"]
    # taxable value = total of the Amount column, only when material + charges of the rows prove it
    amount = _num(data.get("total_amount"))
    built = sum(_num(r.get("material")) for r in rows) + sum(sums.values())
    if amount and abs(built - amount) <= 1.0:
        h["subtotal"], src["subtotal"] = amount, "VISION_CHARGES"
        igst, total, ro = _num(data.get("igst")), to_float(h.get("total")), to_float(h.get("round_off"))
        if igst and total and abs(amount + igst + ro - total) <= 2.0:
            h["igst"], h["cgst"], h["sgst"], h["total_tax"] = igst, 0.0, 0.0, igst
            h["gst_rate_percent"] = round(igst / amount * 100)
        notes.append(f"Taxable value {amount:,.2f} = material + freight + packing + insurance")
    return notes


def apply_raw_charges(h: dict, lines: list[dict]) -> list[str]:
    """Called once after the vision read (normalize). Returns notes (shown in the invoice's evidence notes)."""
    notes: list[str] = []
    for k in CHARGE_KEYS:
        h[k] = _num(h.get(k))
    notes += repair_totals(h, lines)
    notes += take_line_charges(h, lines)
    notes += rebuild_absurd_totals(h, lines)
    if _num(h.get("insurance_charge")) > 0:                # packing + insurance are ONE total: Loading & Packing Charges
        pk, ins = _num(h.get("loading_packing_charge")), _num(h.get("insurance_charge"))
        h["loading_packing_charge"], h["insurance_charge"] = round(pk + ins, 2), 0.0
        notes.append(f"Loading & packing charges {pk + ins:,.2f} = packing {pk:,.2f} + insurance {ins:,.2f} (added together).")
    if charges_total(h) <= 0:
        msg = _derive(h, lines)
        if msg:
            notes.append(msg)
    return notes


def rebuild_absurd_totals(h: dict, lines: list[dict]) -> list[str]:
    """The totals block was misread (Global Aluminium, no 'taxable value' label): the quantity total 17,430.000 became the taxable value
    17,430,000, GST 10 %. Signature: taxable value is far ABOVE the line amounts (> 1.5x) while the line amounts themselves are
    consistent (qty x rate). The taxable value is then rebuilt from the lines: lines + charges (read; or qty x rates for the vendors in
    RAW_CHARGE_VENDORS), GST at the printed standard rate (18 % when not readable), total rounded to the rupee. Always flagged to verify."""
    cfg = get_settings()
    sub0 = to_float(h.get("subtotal"))
    amts = [to_float(l.get("amount")) for l in lines if to_float(l.get("amount")) > 0]
    s = round(sum(amts), 2)
    qty = total_quantity(lines)
    if not amts or sub0 <= 0 or sub0 <= 1.5 * s:
        return []
    chg = charges_total(h)
    vend = str(h.get("vendor") or "").upper()
    if chg <= 0 and qty > 0 and any(v.strip() and v.strip().upper() in vend for v in str(cfg.raw_charge_vendors).split(",")):
        e = expected(qty)
        h["freight_charge"], h["loading_packing_charge"] = e["freight_charge"], e["loading_packing_charge"]
        chg = charges_total(h)
    taxable = round(s + chg, 2)
    rate = to_float(h.get("gst_rate_printed"))
    rate = rate if rate in (5.0, 12.0, 18.0, 28.0) else 18.0
    tax = round(taxable * rate / 100, 2)
    if to_float(h.get("igst")) > 0 or not (to_float(h.get("cgst")) > 0 or to_float(h.get("sgst")) > 0):
        h["igst"], h["cgst"], h["sgst"] = tax, 0.0, 0.0
    else:
        h["cgst"] = h["sgst"] = round(tax / 2, 2)
    h["total_tax"] = round(tax, 2)
    h["subtotal"], h["total"] = taxable, float(round(taxable + tax))
    h.setdefault("field_sources", {}).update({"subtotal": "CALCULATED", "total": "CALCULATED"})
    return [f"Taxable value {sub0:,.2f} was far above the line items {s:,.2f} (the quantity total was probably read as an amount) - "
            f"rebuilt from the lines: items {s:,.2f} + charges {chg:,.2f} = {taxable:,.2f}, GST {rate:g}% {tax:,.2f}, total "
            f"{h['total']:,.2f}. Please verify against the invoice."]


def check_raw_charges(h: dict, lines: list[dict]) -> list[dict]:
    """Rule checks. Returns [{code, message, field, invoice_value, expected}] (RECON level in validate.py)."""
    out: list[dict] = []
    if charges_total(h) <= 0:
        return out
    cfg = get_settings()
    qty = total_quantity(lines)
    exp = expected(qty) if qty > 0 else {}
    rules = (("freight_charge", "FREIGHT_RATE_MISMATCH", "Freight", cfg.freight_rate_per_unit),
             ("loading_packing_charge", "LOADING_PACKING_MISMATCH", "Loading and packing (packing + insurance)",
              cfg.loading_packing_rate_per_unit + cfg.insurance_rate_per_unit))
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
    live = [l for l in lines if to_float(l.get("amount")) > 0]
    if sub > 0 and len(live) >= 3:
        for l in live:                                   # total row with a misread amount: the OTHER rows already give the
            others = [o for o in live if o is not l]     # taxable value and its quantity is at least all of theirs
            sq = sum(to_float(o.get("quantity")) for o in others)
            if abs(sum(to_float(o["amount"]) for o in others) - sub) <= 1.0 and sq > 0 and to_float(l.get("quantity")) >= sq:
                lines.remove(l)
                notes.append(f"Line '{str(l.get('item'))[:40]}' is a total row of the item table (the other rows already add "
                             f"up to the taxable value) - removed.")
                break
    tax = sum(to_float(h.get(k)) for k in ("cgst", "sgst", "igst"))
    amts = sum(to_float(l.get("amount")) for l in lines if to_float(l.get("amount")) > 0)
    if sub > 0 and tax > 0 and amts > 0 and abs(sub - amts) > _tol(sub, len(lines)) \
            and abs(amts + tax - sub) <= max(2.0, sub * 0.0002):
        taxable = round(amts + charges_total(h) * 0, 2)
        notes.append(f"Taxable value {sub:,.2f} = line amounts {amts:,.2f} + GST {tax:,.2f}: the printed invoice total was read "
                     f"as taxable value - taxable value set to {taxable:,.2f}, total {sub:,.2f}.")
        h["total"], h["subtotal"] = round(sub, 2), taxable
    return notes
