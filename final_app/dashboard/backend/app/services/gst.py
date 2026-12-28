"""GST master (GST_RATE.xlsx -> gst_tax_codes) and invoice GST % -> SAP tax code mapping."""
from __future__ import annotations

import re
from pathlib import Path

from openpyxl import load_workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import GstTaxCode
from .textutil import snap_gst_rate


def parse_gst_description(desc: str):
    """
    'Input CGST+SGST @ 9%+9%'  -> (18.0,  9.0, CGST_SGST, INPUT)   tax code I3
    'Input IGST  18%'          -> (18.0, 18.0, IGST,      INPUT)   tax code I8
    'ND - Input IGST with 12%' -> (12.0, 12.0, IGST,      ND)      never picked
    """
    d = (desc or "").strip()
    u = d.upper()

    if u.startswith("TCS") or "TCS " in u:
        category = "TCS"
    elif u.startswith("ND"):
        category = "ND"
    elif u.startswith("RCM"):
        category = "RCM"
    elif u.startswith("ISD") or "ISD " in u:
        category = "ISD"
    elif "EXPORT" in u:
        category = "EXPORT"
    elif "IMPORT" in u:
        category = "IMPORT"
    elif u.startswith("OUTPUT"):
        category = "OUTPUT"
    elif "INPUT" in u:
        category = "INPUT"
    else:
        category = "OTHER"

    if "CGST" in u or "SGST" in u:
        nature = "CGST_SGST"
    elif "IGST" in u:
        nature = "IGST"
    else:
        nature = "OTHER"

    nums = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*%", d)]
    if category == "TCS":
        rate = comp = (nums[-1] if nums else 0.0)          # TCS % is not added into the GST %
    elif nature == "CGST_SGST" and len(nums) >= 2:
        comp = round(nums[0], 2)
        rate = round(nums[0] + nums[1], 2)
    elif nature == "CGST_SGST" and len(nums) == 1:
        comp = round(nums[0], 2)
        rate = round(nums[0] * 2, 2) if nums[0] else 0.0
    else:
        rate = comp = round(nums[0], 2) if nums else 0.0
    return rate, comp, nature, category


def load_gst_master(db: Session, xlsx_path: str | Path, default_client: str | None = None) -> int:
    """Upsert every row of GST_RATE.xlsx. Returns the number of tax codes loaded."""
    p = Path(xlsx_path)
    if not p.exists():
        return 0
    client_default = default_client or get_settings().sap_client or "150"
    wb = load_workbook(p, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return 0
    hdr = [str(c or "").strip().lower() for c in rows[0]]
    idx = {name: hdr.index(name) for name in
           ("client", "procedure", "tax code", "tax type", "description") if name in hdr}
    if "tax code" not in idx:
        raise ValueError("GST master needs a 'Tax Code' column")

    n = 0
    for r in rows[1:]:
        if not r or not r[idx["tax code"]]:
            continue
        code = str(r[idx["tax code"]]).strip()
        desc = str(r[idx["description"]] or "").strip() if "description" in idx else ""
        client = str(r[idx["client"]] or client_default).strip() if "client" in idx else client_default
        proc = str(r[idx["procedure"]] or "").strip() if "procedure" in idx else ""
        ttype = str(r[idx["tax type"]] or "").strip() if "tax type" in idx else ""
        rate, comp, nature, category = parse_gst_description(desc)
        row = db.scalar(select(GstTaxCode).where(GstTaxCode.client == client, GstTaxCode.tax_code == code))
        if row is None:
            row = GstTaxCode(client=client, tax_code=code)
            db.add(row)
        row.procedure, row.tax_type, row.description = proc, ttype, desc
        row.rate, row.rate_component, row.nature, row.category = rate, comp, nature, category
        n += 1
    db.commit()
    return n


def pick_tax_code(db: Session, gst_total, gst_component, nature, is_import=False, is_rcm=False):
    """Invoice GST % -> purchase (input) tax code row. 9%+9% and 18% both find I3; IGST 18% finds I8.
    Only tax type 'V' / category INPUT (or IMPORT / RCM) is considered, so ND-, ISD, output and TCS
    codes can never be picked by accident."""
    if nature == "NIL" or gst_total is None:
        return None
    category = "IMPORT" if is_import else ("RCM" if is_rcm else "INPUT")
    rows = list(db.scalars(select(GstTaxCode).where(
        GstTaxCode.tax_type == "V", GstTaxCode.category == category, GstTaxCode.nature == nature,
    ).order_by(GstTaxCode.tax_code)))
    tol = 0.01
    cands = [r for r in rows if abs((r.rate or 0) - gst_total) <= tol]
    if not cands and gst_component is not None:
        cands = [r for r in rows if abs((r.rate_component or 0) - gst_component) <= tol]
    return cands[0] if cands else None


def _state(g) -> str:
    g = (g or "").strip().upper()
    return g[:2] if re.match(r"^\d{2}[A-Z0-9]{13}$", g) else ""


def compute_gst(h: dict) -> None:
    """Work out the GST % really charged on the invoice.
    From the printed tax amounts when they were read; otherwise from the GST % printed in the item table, with CGST+SGST
    when seller and buyer GSTIN are in the same state (IGST when not); otherwise what was stored before (a re-check).
      gst_percent_component = per half (CGST 9 %)     gst_percent = total (9 + 9 = 18 %)"""
    sub, cgst, sgst, igst = h["subtotal"], h["cgst"], h["sgst"], h["igst"]
    tax_total = round(cgst + sgst + igst, 2) or h["total_tax"]
    prev = (h.get("gst_percent"), h.get("gst_percent_component"), h.get("gst_nature"))

    if igst > 0 and (cgst + sgst) == 0:
        nature = "IGST"
    elif (cgst + sgst) > 0:
        nature = "CGST_SGST"
    elif tax_total == 0:
        nature = "NIL"
    else:
        nature = "IGST" if igst else "CGST_SGST"

    pct = comp = None
    if sub > 0 and tax_total > 0:
        pct = snap_gst_rate(round(tax_total / sub * 100, 2))
        if nature == "CGST_SGST":
            comp = (snap_gst_rate(round(max(cgst, sgst) / sub * 100, 2), component=True)
                    if (cgst or sgst) else round(pct / 2, 2))
        else:
            comp = pct
    elif h.get("gst_rate_printed", 0) > 0 and tax_total == 0:
        r = snap_gst_rate(h["gst_rate_printed"])
        s_state, b_state = _state(h.get("gstin")), _state(h.get("buyer_gstin"))
        if nature == "NIL" and s_state and b_state:           # no tax amounts read: same state -> CGST+SGST, else IGST
            nature = "CGST_SGST" if s_state == b_state else "IGST"
        if nature == "CGST_SGST":
            if r and r <= 14:                                 # a printed "9%" on CGST+SGST = 9 per half
                comp, pct = r, snap_gst_rate(r * 2)
            else:
                pct, comp = r, snap_gst_rate(round((r or 0) / 2, 2), component=True)
        else:
            pct = comp = r
        if nature == "NIL":                                   # the states are unknown: do not guess the kind of tax
            pct = comp = None
    elif nature == "NIL" and prev[2] in ("CGST_SGST", "IGST") and prev[0]:
        pct, comp, nature = prev[0], prev[1], prev[2]         # a re-check with no amounts: keep what was stored
    elif nature == "NIL":
        pct = comp = 0.0

    h["gst_percent"], h["gst_percent_component"], h["gst_nature"] = pct, comp, nature


def _sap_tax_fallback(db: Session, h: dict, notes: list) -> None:
    """No tax code from the invoice: use SAP's (PO / GR tax code) - only when the invoice's taxable value agrees with the GR value."""
    code, gr_value = str(h.get("sap_tax_code") or "").strip().upper(), float(h.get("grn_amount") or 0)
    if h.get("gst_tax_code") or not code or gr_value <= 0:
        return
    sub = float(h.get("subtotal") or 0)
    charges = sum(float(h.get(k) or 0) for k in ("freight_charge", "loading_packing_charge", "insurance_charge"))
    tol = max(2.0, gr_value * 0.005)
    if not any(v > 0 and abs(v - gr_value) <= tol for v in (sub, sub - charges, sub + charges)):
        notes.append(f"SAP tax code {code} not used: taxable value {sub:,.2f} does not agree with the GR value {gr_value:,.2f}")
        return
    row = db.scalar(select(GstTaxCode).where(func.upper(GstTaxCode.tax_code) == code, GstTaxCode.tax_type == "V"))
    h["gst_tax_code"], h["gst_tax_code_desc"] = code, row.description if row else ""
    h.setdefault("field_sources", {})["gst_tax_code"] = "SAP_TAXCODE"
    if row and not h.get("gst_percent"):
        h["gst_percent"], h["gst_percent_component"] = row.rate, row.rate_component
    if not h.get("tax_code"):
        h["tax_code"] = code
    h["tax_code_match"] = True
    notes.append(f"Tax code {code} taken from SAP SQL (taxable value {sub:,.2f} agrees with GR value {gr_value:,.2f})")


def apply_tax_code(db: Session, h: dict, notes: list) -> None:
    """GST % on the invoice -> tax code from the master -> h['gst_tax_code'], then compare with SAP's."""
    manual = (h.get("field_sources") or {}).get("gst_tax_code") == "MANUAL" and h.get("gst_tax_code")
    manual_code, manual_desc, manual_pct = h.get("gst_tax_code"), h.get("gst_tax_code_desc"), h.get("gst_percent")
    compute_gst(h)
    pct, comp, nature = h["gst_percent"], h["gst_percent_component"], h["gst_nature"]
    if manual:                                           # the person chose the code: keep it, only compare with SAP
        h["gst_tax_code"], h["gst_tax_code_desc"] = manual_code, manual_desc or ""
        if manual_pct is not None:
            h["gst_percent"] = manual_pct
        if not h.get("tax_code"):
            h["tax_code"] = manual_code
        if h.get("sap_tax_code"):
            h["tax_code_match"] = h["sap_tax_code"].upper() == str(manual_code).upper()
            if not h["tax_code_match"]:
                notes.append(f"Tax-code mismatch: invoice -> {manual_code} vs PO/GR -> {h['sap_tax_code']}")
        else:
            h["tax_code_match"] = None
        return
    h["gst_tax_code"] = ""
    h["gst_tax_code_desc"] = ""
    h["tax_code_match"] = None
    if pct is None:
        notes.append("GST % could not be computed - tax code not mapped")
        _sap_tax_fallback(db, h, notes)
        return
    shown = f"{comp}%+{comp}% (total {pct}%)" if nature == "CGST_SGST" else f"{pct}%"
    row = pick_tax_code(db, pct, comp, nature)
    if row:
        h["gst_tax_code"], h["gst_tax_code_desc"] = row.tax_code, row.description
        h["field_sources"]["gst_tax_code"] = "GST_MASTER"
        h["field_sources"]["gst_percent"] = "CALCULATED"
        if not h.get("tax_code"):
            h["tax_code"] = row.tax_code
        notes.append(f"GST {shown} {nature} -> tax code {row.tax_code} ({row.description})")
    else:
        notes.append(f"No input tax code in GST master for {shown} {nature}")
        _sap_tax_fallback(db, h, notes)

    if h.get("sap_tax_code") and h["gst_tax_code"]:
        h["tax_code_match"] = h["sap_tax_code"].upper() == h["gst_tax_code"].upper()
        if not h["tax_code_match"]:
            notes.append(f"Tax-code mismatch: invoice -> {h['gst_tax_code']} vs PO/GR -> {h['sap_tax_code']}")


_PCT = re.compile(r"^\s*(\d{1,2}(?:\.\d+)?)\s*%?\s*$")


def resolve_tax_code_input(db: Session, text: str, nature: str | None) -> tuple[str, str, float | None] | None:
    """What the person typed in the GST tax code box -> (tax code, description, total GST %).
    Forgiving: 'I3', 'i3', '9', '9%', '18 %', 'I3 (18%)', '(18%)', 'I3 - Input CGST+SGST @ 9%+9%' all work.
    A code that exists in the GST master wins; otherwise a rate is looked up like the extraction does
    (9 % per half or 18 % total both give I3 for CGST+SGST; IGST 18 % gives I8). None = nothing usable."""
    t = (text or "").strip()
    if not t:
        return None

    def code_row(c: str):
        return db.scalar(select(GstTaxCode).where(func.upper(GstTaxCode.tax_code) == c.upper(), GstTaxCode.tax_type == "V"))

    row = code_row(t)
    if not row:
        m = re.match(r"^\s*([A-Za-z][A-Za-z0-9])(?![A-Za-z0-9])", t)           # a code in front: 'I3 (18%)', 'I3 - Input ...'
        row = code_row(m.group(1)) if m else None
    if row:
        return row.tax_code, row.description, row.rate
    m = _PCT.match(t) or re.search(r"(\d{1,2}(?:\.\d+)?)\s*%", t) or re.match(r"^\D*(\d{1,2}(?:\.\d+)?)\D*$", t)
    if not m:
        return None
    v = float(m.group(1))
    for nat in ([nature] if nature in ("IGST", "CGST_SGST") else []) + ["CGST_SGST", "IGST"]:
        row = pick_tax_code(db, v, v, nat)
        if row:
            return row.tax_code, row.description, row.rate
    return None
