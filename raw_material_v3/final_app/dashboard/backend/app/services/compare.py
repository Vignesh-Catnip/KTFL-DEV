"""Builds the 3-way comparison (invoice / GRN / PO) shown on the reconciliation screen."""
from __future__ import annotations

from ..models import Invoice
from ..config import get_settings
from .textutil import is_subcontract_po, norm_hsn, to_float
from .validate import exception_type, hsn_agree


def _row(field: str, label: str, inv, grn, po, status: str, note: str = "") -> dict:
    return {"field": field, "label": label, "invoice": "" if inv is None else str(inv),
            "grn": "" if grn is None else str(grn), "po": "" if po is None else str(po),
            "status": status, "note": note}


def build_compare(inv: Invoice) -> dict:
    snap = inv.sap_snapshot or {}
    po_hdr = snap.get("po") or {}
    po_items = snap.get("po_items") or []
    gr_rows = snap.get("gr_rows") or []
    grn_plant = next((str(r.get("WERKS")).strip() for r in gr_rows if r.get("WERKS")), "")
    po_plant = next((str(r.get("WERKS")).strip() for r in po_items if r.get("WERKS")), "")
    po_net = round(sum(to_float(r.get("NETWR")) for r in po_items), 2) or None
    grn_val = inv.grn_amount or (snap.get("gr_value") if is_subcontract_po(inv.po_number) else None)
    sap_tax = inv.sap_tax_code or (snap.get("gr_tax_code") if is_subcontract_po(inv.po_number) else "")
    open_codes = {i["code"]: i for i in (inv.issues or []) if i["severity"] in ("BLOCK", "RECON")}
    bad_fields = {i["field"] for i in open_codes.values() if i.get("field")}

    def st(field, has_sap=True):
        if field in bad_fields:
            return "MISSING" if any(i["severity"] == "BLOCK" and i["field"] == field for i in open_codes.values()) else "MISMATCH"
        return "OK" if has_sap else "NA"

    inv_hsn = norm_hsn(inv.hsn_sac)
    sap_hsn = inv.sap_hsn or ""
    hs = snap.get("hsn") or {}
    grn_hsn = ", ".join(sorted({v for k, vs in hs.items() if k.startswith("MSEG.") for v in vs}))
    po_hsn = ", ".join(sorted({v for k, vs in hs.items() if not k.startswith("MSEG.") for v in vs}))
    sub = is_subcontract_po(inv.po_number)                       # 83: default HSN, never compared with SAP
    hsn_state = ("OK" if sub else "MISSING" if not inv_hsn else "MISSING" if not sap_hsn and inv.sap_checked
                 else "MISMATCH" if inv.hsn_match is False else "OK")
    # GRN extraction (from the invoice) vs reconciliation with DATALAKE (SAP MSEG): BOTH / INVOICE_ONLY / DATALAKE_ONLY / NONE
    grn_dl = (snap.get("grn") if inv.grn_in_sap else "") or ""
    grn_src = str((inv.field_sources or {}).get("grn_number", ""))
    grn_inv_shown = inv.grn_number or ""                         # the GRN field is filled even when SQL supplied it ...
    ambiguous = any(i.get("code") == "GRN_AMBIGUOUS" for i in (inv.issues or []))
    # ... but its SOURCE is always stated: SQL_FALLBACK (retrieved from DATALAKE) is never shown as extracted from the invoice
    if ambiguous and not grn_inv_shown:
        grn_state = "AMBIGUOUS"
    elif grn_inv_shown and grn_src.startswith("SAP"):
        grn_state = "SQL_FALLBACK"
    elif grn_src == "MANUAL" and grn_inv_shown:
        grn_state = "MANUAL"
    elif grn_inv_shown and grn_dl:
        grn_state = "BOTH"
    elif grn_inv_shown:
        grn_state = "INVOICE_ONLY"
    else:
        grn_state = "NONE"
    # raw material invoice: Freight / Loading & packing / Insurance (inside the taxable value) - shown with the quantity x rate rule
    cfg = get_settings()
    charges = round(sum(max(to_float(getattr(inv, k, 0)), 0) for k in ("freight_charge", "loading_packing_charge", "insurance_charge")), 2)
    charges = charges if charges > 0 and (inv.subtotal or 0) > charges else 0.0
    qty = round(sum(to_float(l.quantity) for l in inv.lines if to_float(l.quantity) > 0), 3)
    charge_rows = []
    for key, label, rate in (("freight_charge", "Freight charges", cfg.freight_rate_per_unit),
                             ("loading_packing_charge", "Loading & packing charges", cfg.loading_packing_rate_per_unit),
                             ("insurance_charge", "Insurance charges", cfg.insurance_rate_per_unit)):
        val = to_float(getattr(inv, key, 0))
        if charges and val > 0:
            rule = f"{qty:g} x {rate:g} = {qty * rate:,.2f}" if rate > 0 and qty > 0 else ""
            charge_rows.append(_row(key, label, f"{val:,.2f}", rule, "", st(key),
                                    "Posted in MIRO as unplanned delivery costs; checked against quantity x rate"))
    rows = [
        _row("vendor_code", "Vendor code", inv.vendor_code, str(po_hdr.get("LIFNR", "")).lstrip("0") or None,
             str(po_hdr.get("LIFNR", "")).lstrip("0") or None, "NA",
             "SQL reference only - vendor code is not taken from the invoice"),
        _row("po_number", "PO number", inv.po_number, snap.get("po") and po_hdr.get("EBELN"), po_hdr.get("EBELN"),
             st("po_number")),
        _row("grn_number", "GRN number", grn_inv_shown, grn_dl, "", st("grn_number"), "GRN_STATE:" + grn_state),
        _row("plant_code", "Plant", inv.plant_code, grn_plant, po_plant, st("plant_code"), "plant code is taken from SQL (GRN plant, else PO plant)"),
        _row("subtotal", "Taxable value" if not charges else "Material value", f"{(inv.subtotal - charges) if charges else inv.subtotal:,.2f}",
             f"{grn_val:,.2f}" if grn_val else "", f"{po_net:,.2f}" if po_net else "", st("subtotal"),
             (f"Raw material: printed taxable value {inv.subtotal:,.2f} - freight / loading & packing / insurance {charges:,.2f} "
              "= material value (compared with the goods receipt)") if charges else ""),
    ] + charge_rows + [
        _row("gst_tax_code", "GST tax code", f"{inv.gst_tax_code or ''} ({inv.gst_percent or 0:g}%)",
             sap_tax, sap_tax, st("gst_tax_code")),
        _row("hsn_sac", "HSN / SAC / NCM", inv_hsn, grn_hsn, po_hsn or sap_hsn, hsn_state,
             (f"Subcontract invoice (PO 83): default HSN {get_settings().subcontract_default_hsn} is always used - "
              "not compared with SAP") if sub else "HSN is read from the invoice only; SAP values are shown for comparison"),
    ]
    lines = [{
        "id": l.id, "item": l.item, "quantity": l.quantity, "uom": l.uom, "rate": l.rate, "amount": l.amount,
        "hsn_sac": l.hsn_sac, "sap_item_hsn": l.sap_item_hsn,
        "gr_quantity": l.gr_quantity, "gr_amount": l.gr_amount, "gr_row": l.gr_row,
        "line_status": l.line_status or "NA",
    } for l in inv.lines]
    return {"rows": rows, "lines": lines,
            "grn_rows": gr_rows, "po_items": po_items, "hsn_sources": hs,
            "exception_type": exception_type(inv.issues or [])}
