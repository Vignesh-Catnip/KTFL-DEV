"""
Decides which dashboard queue an invoice belongs to.

    BLOCKED    mandatory data is missing from the invoice itself
               (no invoice no / date / vendor / PO / GRN / plant / GST tax code)
    RECONCILE  every field is present but something does not agree with SAP, or SAP does not have the
               PO / GRN the invoice names (line quantity / amount, GRN value, tax code, HSN, arithmetic,
               PO/GRN not found in SAP, invoice linked to several POs ...) - a person checks and pushes it
    MATCHED    everything present and everything agrees with SAP  -> robot posts it automatically

HSN rule: the invoice's own HSN is the only HSN ever stored. SAP's HSN is compared with it:
    not printed on the invoice -> RECONCILE   not in SAP -> RECONCILE   different -> RECONCILE
"""
from __future__ import annotations

import re

from ..config import get_settings
from .rawcharges import check_raw_charges
from ..models import (QUEUE_BLOCKED, QUEUE_MATCHED, QUEUE_RECONCILE, STATUS_MANUAL, STATUS_MATCHED,
                      STATUS_REVIEW)
from .policy import is_service_h, is_subcontract_h
from .subcontract import apply_default_hsn
from .textutil import (po_hand_from_refs, GSTIN_RE, GST_STANDARD_RATES, grn_is_valid, gstin_ok, is_service_invoice_po, is_service_po, is_subcontract_po, is_valid_po,
                       norm_hsn)

BLOCK, RECON, INFO, WAIVED = "BLOCK", "RECON", "INFO", "WAIVED"

# ---- NEW: settings for the extra invoice-internal checks -------------------------------------------------------
BUYER_STATE_CODE = "27"       # KTFL is in Maharashtra: seller state 27 -> CGST+SGST, any other state -> IGST
QTY_RATE_SEVERITY = RECON     # set to INFO if discounted lines cause too many false alarms

MANDATORY_FIELDS = ("invoice_number", "invoice_date", "vendor", "po_number", "grn_number", "subtotal", "total",
                    "gst_tax_code", "gstin", "hsn_sac")      # 10 fields that must come from the invoice itself
FIELD_MISSING_CODES = {"MISSING_INVOICE_NUMBER", "MISSING_INVOICE_DATE", "MISSING_VENDOR", "MISSING_PO", "MISSING_GRN",
                       "INVALID_GRN", "MISSING_TAXABLE_VALUE", "MISSING_TOTAL", "MISSING_GST_TAX_CODE", "MISSING_GSTIN"}

# category -> label used by the Error-flow screen
CATEGORY_LABEL = {
    "MISSING": "Data missing", "QUANTITY": "Quantity mismatch", "PRICE": "Price / amount variance",
    "TAX": "Tax code", "HSN": "HSN / SAC", "SAP": "SAP match", "DATA": "Invoice data",
}


def issue(code: str, severity: str, category: str, message: str, field: str = "",
          invoice_value="", sap_value="", variance: float | None = None, **extra) -> dict:
    d = {"code": code, "severity": severity, "category": category, "field": field,
         "message": message, "invoice_value": "" if invoice_value is None else str(invoice_value),
         "sap_value": "" if sap_value is None else str(sap_value), "variance": variance}
    d.update(extra)
    return d


def hsn_agree(a: str, b: str) -> bool:
    """4 / 6 / 8 digit codes of the same family agree (7228 == 72284000). Needs >= 4 common digits."""
    a, b = norm_hsn(a), norm_hsn(b)
    n = min(len(a), len(b))
    return n >= 4 and a[:n] == b[:n]


def check_subcontract(h: dict) -> list[dict]:
    """PO series 83: the EKBE goods-receipt result (see services/subcontract.py). BLOCKED = never posted."""
    if not is_subcontract_h(h):
        return []
    e = h.get("ekbe_check") or {}
    if e.get("checked") and not e.get("ok"):
        return [issue(e.get("code") or "SUBCON_GRN_INVALID", BLOCK, "SAP", e.get("message", "GRN failed the EKBE check"),
                      "grn_number", h.get("grn_number", ""))]
    if h.get("grn_number") and not e.get("checked"):
        return [issue(e.get("code") or "SUBCON_EKBE_NOT_CHECKED", RECON, "SAP",
                      e.get("message") or "The subcontract GRN could not be checked in SAP table EKBE - "
                      "check the SAP connection and push again", "grn_number", h.get("grn_number", ""))]
    return []


def check_hsn(h: dict, lines: list[dict]) -> list[dict]:
    """Every invoice line's HSN is compared with the HSN of the PO item that line was matched to in SQL
    (`sap_item_hsn`). Codes that cannot be tied to one item (header HSN of an invoice without line HSN, lines
    not found on the goods receipt) are compared with all HSN codes of the GRN's PO items."""
    out: list[dict] = []
    if is_subcontract_h(h):        # subcontract: the configured default HSN is used, nothing to compare
        h["hsn_match"] = True
        return []
    head = norm_hsn(h.get("hsn_sac"))
    pooled: set[str] = set()
    per_line: list[tuple[int, dict, str, list[str]]] = []
    for idx, l in enumerate(lines):
        code = norm_hsn(l.get("hsn_sac"))
        item_sap = [x.strip() for x in (l.get("sap_item_hsn") or "").split(",") if x.strip()]
        if code and item_sap:
            per_line.append((idx, l, code, item_sap))
        elif code:
            pooled.add(code)
    if head and not any(norm_hsn(l.get("hsn_sac")) for l in lines):
        pooled.add(head)
    inv_all = pooled | {c for _, _, c, _ in per_line}
    sap = [x.strip() for x in (h.get("sap_hsn") or "").split(",") if x.strip()]
    h["hsn_match"] = None
    if not inv_all:
        out.append(issue("HSN_MISSING_INVOICE", RECON, "HSN",
                         "HSN/SAC is not printed on the invoice (it is never taken from SAP)",
                         "hsn_sac", "", ", ".join(sap)))
        return out
    if not h.get("sap_checked") or not h.get("po_in_sap"):
        return out                                           # nothing to compare with yet
    if not sap and is_service_h(h):
        h.setdefault("evidence_notes", []).append(
            f"SAC {h.get('hsn_sac') or '-'} is not compared with SAP: service POs carry no HSN/SAC in EKPO")
        return out                                           # service POs carry no HSN in EKPO - the SAC on the invoice is used as printed
    if not sap:
        h["hsn_match"] = False
        out.append(issue("HSN_MISSING_SAP", RECON, "HSN",
                         "HSN/SAC is not maintained for this PO in SAP (EKPO NCM column is empty)",
                         "hsn_sac", ", ".join(sorted(inv_all)), ""))
        return out
    ok = True
    for idx, l, code, item_sap in per_line:                  # line <-> its own PO item
        if not any(hsn_agree(code, s) for s in item_sap):
            ok = False
            name = (l.get("item") or "")[:35]
            out.append(issue("HSN_MISMATCH", RECON, "HSN",
                             f"Line '{name}': HSN {code} on invoice does not match SAP HSN {', '.join(item_sap)} "
                             f"of its PO item", "hsn_sac", code, ", ".join(item_sap), line_index=idx))
    bad = sorted(x for x in pooled if not any(hsn_agree(x, s) for s in sap))
    if bad:
        ok = False
        out.append(issue("HSN_MISMATCH", RECON, "HSN",
                         f"HSN {', '.join(bad)} on invoice does not match SAP HSN {', '.join(sap)}",
                         "hsn_sac", ", ".join(bad), ", ".join(sap)))
    h["hsn_match"] = ok
    return out


_ABSENT = re.compile(r"not (explicitly )?(printed|present|visible on|shown|mentioned|found|applicable|available)|^no .*(printed|shown|found)|absent", re.I)


def _flag_proven(field: str, reason: str, h: dict, lines: list[dict]) -> bool:
    """A "please verify" raised by the model is dropped when the value is proven by something else."""
    if _ABSENT.search(reason or ""):                     # a field that is simply not printed (mandatory checks handle it)
        return True
    if field == "po_number":
        return bool(h.get("po_in_sap") and h.get("grn_in_sap"))
    if field == "gstin":
        return gstin_ok(h.get("gstin") or "")
    total = float(h.get("total") or 0)
    sub = float(h.get("subtotal") or 0)
    amounts = sum(float(l.get("amount") or 0) for l in lines or [] if l.get("source", "VISION") == "VISION")
    adds_up = total > 0 and sub > 0 and abs(sub + sum(float(h.get(k) or 0) for k in
                                                       ("cgst", "sgst", "igst", "round_off", "other_charges")) - total) <= 2.0
    if field in ("subtotal", "cgst", "sgst", "igst", "total"):
        return adds_up and abs(amounts - sub) <= max(2.0, sub * 0.001)
    if field == "lines":
        return adds_up and "cut off" not in reason and "could not" not in reason and abs(amounts - sub) <= 2.0
    return False


def validate(h: dict, lines: list[dict]) -> dict:
    """Fills h['queue'], h['status'], h['issues'], h['validation_status'], h['validation_errors'],
    h['variance_amount']. Returns h."""
    cfg = get_settings()
    iss: list[dict] = []
    sap_on = bool(h.get("sap_checked"))
    apply_default_hsn(h, lines)                      # PO series 83: HSN is always SUBCONTRACT_DEFAULT_HSN (no-op otherwise)

    # ---------------------------------------------------------------- mandatory data -> BLOCKED
    def need(key: str, label: str, code: str):
        if not h.get(key):
            iss.append(issue(code, BLOCK, "MISSING", f"{label} is missing", key))

    need("invoice_number", "Invoice number", "MISSING_INVOICE_NUMBER")
    need("invoice_date", "Invoice date", "MISSING_INVOICE_DATE")
    need("vendor", "Vendor name", "MISSING_VENDOR")
    need("gstin", "Vendor GSTIN", "MISSING_GSTIN")

    # ---- Service PO block (81/82): these invoices must NOT be extracted or posted (83 = subcontract: allowed) ----
    _po = h.get("po_number", "")
    if is_service_po(_po):
        iss.append(issue("SERVICE_PO_NOT_ALLOWED", BLOCK, "MISSING",
                         f"PO {_po} belongs to a blocked PO series (prefix {_po[:2]}, BLOCKED_PO_SERIES) and is not "
                         f"processed through ClearMatch - process it manually.",
                         "po_number", _po))
    elif not is_valid_po(_po):
        iss.append(issue("MISSING_PO", BLOCK, "MISSING",
                         ("PO number could not be read from the invoice (unclear scan?) - type the PO manually and press "
                          "Confirm PO. It is never filled automatically."
                          + (f" SAP shows {', '.join(h['po_suggestions'])} for this GRN / invoice no (hint only)."
                             if h.get("po_suggestions") else "")) if not _po
                         else f"PO '{_po}' is not a valid 10-digit number", "po_number", _po))
    if not h.get("grn_number") and h.get("grn_ambiguous"):
        iss.append(issue("GRN_AMBIGUOUS", RECON, "MISSING",
                         "GRN number could not be read from the invoice and several GRNs in SQL Server (DATALAKE) fit "
                         f"this PO / line items: {', '.join(h['grn_ambiguous'])}. The right one cannot be chosen "
                         "automatically - please enter the correct GRN.", "grn_number"))
    elif not h.get("grn_number"):
        iss.append(issue("MISSING_GRN", BLOCK, "MISSING", "GRN number is missing", "grn_number"))
    elif not grn_is_valid(h["grn_number"]):
        iss.append(issue("INVALID_GRN", BLOCK, "MISSING",
                         f"GRN '{h['grn_number']}' is not a valid 10-digit number starting with 50",
                         "grn_number", h["grn_number"]))
    if h.get("subtotal", 0) <= 0:
        iss.append(issue("MISSING_TAXABLE_VALUE", BLOCK, "MISSING", "Taxable value is zero", "subtotal"))
    if h.get("total", 0) <= 0:
        iss.append(issue("MISSING_TOTAL", BLOCK, "MISSING", "Invoice total is zero", "total"))
    if not h.get("gst_tax_code"):
        iss.append(issue("MISSING_GST_TAX_CODE", BLOCK, "MISSING",
                         "GST tax code could not be determined from the invoice GST %", "gst_tax_code"))
    # plant code comes from SQL (GRN / PO plant) - not demanded from the invoice and not part of the % rule
    # MIRO document type (Details tab) is the document type of that plant - a person chooses when it is not unique
    if sap_on and h.get("plant_code") and not h.get("doc_type"):
        opts = h.get("doc_type_options") or []
        if opts:
            iss.append(issue("DOC_TYPE_CHOOSE", RECON, "DATA", f"Plant {h['plant_code']} has several document types "
                             f"({', '.join(o['doc_type'] + ' ' + (o['description'] or '') for o in opts)}) - choose one",
                             "doc_type", "", ", ".join(o["doc_type"] for o in opts)))
        else:
            iss.append(issue("NO_DOC_TYPE", RECON, "DATA", f"No MIRO document type for plant {h['plant_code']} in the "
                             f"master data - add it under Document types", "doc_type"))

    # ---------------------------------------------------------------- SAP availability
    if not sap_on:
        iss.append(issue("SAP_NOT_CHECKED", RECON, "SAP",
                         "SAP could not be reached - the invoice has not been cross-checked yet"))
    else:
        _sub = is_subcontract_h(h)        # 83: only EKBE is read (EKBE unreadable = its own RECON issue, no 'not found')
        if h.get("po_number") and is_valid_po(h["po_number"]) \
                and not h.get("po_in_sap") and not (_sub and (h.get("ekbe_check") or {}).get("checked") is False):
            iss.append(issue("PO_NOT_IN_SAP", RECON, "MISSING",
                             f"PO {h['po_number']} not found in SAP (EKBE)" if _sub or get_settings().sap_ekbe_only else f"PO {h['po_number']} not found in SAP (EKKO)",
                             "po_number", h["po_number"]))
        if h.get("grn_number") and not _sub and not h.get("grn_in_sap"):
            iss.append(issue("GRN_NOT_IN_SAP", RECON, "MISSING",
                             f"GRN {h['grn_number']} not found in SAP ({'EKBE' if get_settings().sap_ekbe_only else 'MSEG'}) by stamp, invoice no, PO or lines",
                             "grn_number", h["grn_number"]))
    if sap_on and is_valid_po(h.get("po_number") or ""):
        _hand = list(h.get("po_hand") or []) or po_hand_from_refs(h.get("handwritten_references"))
        _lm0 = h.get("line_mismatches") or []
        _vl0 = [l for l in lines if l.get("source", "VISION") == "VISION" and (to_num(l.get("amount")) or to_num(l.get("quantity")))]
        # the SAP PO is CONFIRMED when its goods receipt exists and every invoice line sits on it without a difference - then a
        # different hand-written PO is only a misread of the handwriting (2224 read as 2221), not a wrong PO
        _confirmed = bool(h.get("grn_in_sap") and _vl0 and not _lm0)
        if _hand and h["po_number"] not in _hand and not _confirmed and str((h.get("field_sources") or {}).get("po_number", "")).upper() != "MANUAL":
            iss.append(issue("PO_HANDWRITTEN_DIFF", RECON, "MISSING",
                             f"PO {h['po_number']} does not match the PO written on the invoice ({', '.join(_hand)}) - verify PO / GRN",
                             "po_number", h["po_number"], ", ".join(_hand)))
        _lm = h.get("line_mismatches") or []
        _vl = [l for l in lines if l.get("source", "VISION") == "VISION" and (to_num(l.get("amount")) or to_num(l.get("quantity")))]
        if _vl and h.get("grn_in_sap") and len([m for m in _lm if m.get("code") == "LINE_NOT_IN_GR"]) >= len(_vl):
            iss.append(issue("PO_LINES_NOT_IN_GR", RECON, "MISSING",
                             f"None of the invoice line items is on GRN {h.get('grn_number')} / PO {h['po_number']} in SAP - PO or GRN is "
                             f"probably wrong",
                             "po_number", h["po_number"]))
    if h.get("multi_po_flag"):
        iss.append(issue("MULTI_PO", INFO, "SAP", h.get("red_flag_reason") or "Invoice linked to several POs",
                         "po_number", h.get("po_list", "")))

    # ---------------------------------------------------------------- PO / GRN confidence flags
    # If PO or GRN was extracted by vision (not confirmed from SAP) and confidence < 70, warn
    # This tells the reconciler to manually verify even if the value passed format checks
    fs = h.get("field_sources") or {}
    _po_src = (fs.get("po_number") or "").upper()
    _grn_src = (fs.get("grn_number") or "").upper()
    _conf = h.get("confidence") or 100

    if _po and is_valid_po(_po) and _po_src == "VISION" and _conf < 70 and not sap_on:
        iss.append(issue("PO_LOW_CONFIDENCE", RECON, "MISSING",
                         f"PO {_po} was read by AI (confidence {int(_conf)}%) but SAP has not been checked — "
                         f"please verify this PO number before posting",
                         "po_number", _po))
    if h.get("grn_number") and grn_is_valid(h["grn_number"]) and _grn_src == "VISION" and _conf < 70 and not sap_on:
        iss.append(issue("GRN_LOW_CONFIDENCE", RECON, "MISSING",
                         f"GRN {h['grn_number']} was read by AI (confidence {int(_conf)}%) but SAP has not been checked — "
                         f"please verify this GRN number before posting",
                         "grn_number", h["grn_number"]))

    # ---------------------------------------------------------------- values vs SAP -> RECONCILE
    for m in h.get("sap_mismatches", []):
        iss.append(issue(m.get("code", "FIELD_MISMATCH"), RECON, "SAP", m["message"], m.get("field", ""),
                         m.get("invoice_value", ""), m.get("sap_value", "")))

    variance_total = 0.0
    for m in h.get("line_mismatches", []):
        cat = "QUANTITY" if m["code"] in ("QTY_MISMATCH", "LINE_NOT_IN_GR") else "PRICE"
        iss.append(issue(m["code"], RECON, cat, m["message"], "lines", m.get("invoice_value", ""),
                         m.get("sap_value", ""), m.get("variance"), line_index=m.get("line_index")))
        variance_total += abs(to_num(m.get("variance")))

    sub, tax, total = h.get("subtotal", 0.0), h.get("total_tax", 0.0), h.get("total", 0.0)
    grn_amt = h.get("grn_amount")
    _ch = round(sum(to_num(h.get(k)) for k in ("freight_charge", "loading_packing_charge", "insurance_charge")), 2)
    _tolv = max(cfg.round_tolerance, sub * cfg.amount_tolerance) if sub else 0
    # raw material: the goods receipt holds the material only OR material + freight / loading & packing - either one is right
    _svc = is_service_h(h)
    if _svc and grn_amt:                                   # service: SUM of all invoice line amounts vs the ONE consolidated SQL amount
        from .service import lines_total, amount_matches
        _lt = lines_total(lines, sub)
        if _lt and not amount_matches(_lt, grn_amt):
            iss.append(issue("SERVICE_AMOUNT_MISMATCH", RECON, "PRICE",
                             f"Service invoice: total of all line amounts {_lt:,.2f} vs SQL (EKBE) consolidated amount {grn_amt:,.2f}",
                             "subtotal", f"{_lt:,.2f}", f"{grn_amt:,.2f}", round(_lt - grn_amt, 2)))
            variance_total = abs(_lt - grn_amt)
        if not h.get("service_entry_sheet"):
            iss.append(issue("SERVICE_SES_MISSING", RECON, "MISSING",
                             f"No Service Entry Sheet (EKBE.LFBNR, starts with 2) found for GRN {h.get('grn_number') or '-'} - "
                             f"the service line cannot be identified in MIRO", "grn_number", h.get("grn_number") or ""))
    elif grn_amt and sub and abs(grn_amt - sub) > _tolv and not (_ch > 0 and abs(grn_amt - (sub - _ch)) <= max(_tolv, sub * 0.0003)):
        iss.append(issue("GRN_VALUE_MISMATCH", RECON, "PRICE",
                         f"Invoice taxable value {sub:,.2f} vs SAP goods-receipt value {grn_amt:,.2f}",
                         "subtotal", f"{sub:,.2f}", f"{grn_amt:,.2f}", round(sub - grn_amt, 2)))
        if not h.get("line_mismatches"):
            variance_total = abs(sub - grn_amt)
    if h.get("tax_code_match") is False:
        iss.append(issue("TAX_CODE_MISMATCH", RECON, "TAX",
                         f"Invoice GST {h.get('gst_percent')}% maps to tax code {h['gst_tax_code']} but "
                         f"SAP has {h['sap_tax_code']}", "gst_tax_code", h["gst_tax_code"], h["sap_tax_code"]))

    iss += check_hsn(h, lines)
    iss += check_subcontract(h)
    # qty x rate rule only when SAP was not checked; with SAP the EKBZ amounts decide (rawmaterial.check_sap_charges)
    for m in ([] if h.get("sap_checked") else check_raw_charges(h, lines)):
        iss.append(issue(m["code"], RECON, "PRICE", m["message"], m["field"], m["invoice_value"], m["expected"]))

    # ---------------------------------------------------------------- arithmetic on the invoice
    c, s, g = h.get("cgst", 0.0), h.get("sgst", 0.0), h.get("igst", 0.0)
    rt = cfg.round_tolerance
    if not tax and (c + s + g) > 0:                 # NEW: the model no longer returns total_tax - derive it from the 3 taxes
        tax = h["total_tax"] = round(c + s + g, 2)
    ro, oc = to_num(h.get("round_off")), to_num(h.get("other_charges"))      # NEW: printed round-off / extra charges
    if (c + s + g) > 0 and abs((c + s + g) - tax) > rt:
        iss.append(issue("TAX_SPLIT_MISMATCH", RECON, "DATA",
                         f"CGST+SGST+IGST {round(c + s + g, 2)} differs from total tax {tax}", "total_tax"))
    if sub > 0 and total > 0 and abs((sub + tax + ro + oc) - total) > rt:       # NEW: round-off and charges included
        extra_txt = (f" + round-off {ro}" if ro else "") + (f" + other charges {oc}" if oc else "")
        iss.append(issue("TOTAL_MISMATCH", RECON, "DATA",
                         f"Taxable {sub} + tax {tax}{extra_txt} differs from invoice total {total}", "total"))
    if c > 0 and abs(c - s) > 0.5:
        iss.append(issue("CGST_SGST_DIFFER", RECON, "DATA", f"CGST {c} differs from SGST {s}", "cgst"))
    if c > 0 and g > 0:
        iss.append(issue("MIXED_GST", RECON, "DATA", "Both CGST/SGST and IGST charged on one invoice", "igst"))
    if h.get("gst_percent") is not None and h["gst_percent"] not in GST_STANDARD_RATES:
        iss.append(issue("NON_STANDARD_GST", RECON, "TAX", f"Non-standard GST rate {h['gst_percent']}%",
                         "gst_percent", h["gst_percent"]))
    if h.get("invoice_date") and not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", h["invoice_date"]):
        iss.append(issue("DATE_UNPARSED", RECON, "DATA", f"Invoice date '{h['invoice_date']}' not understood",
                         "invoice_date", h["invoice_date"]))
    if h.get("gstin") and not GSTIN_RE.match(h["gstin"]):
        iss.append(issue("GSTIN_FORMAT", RECON, "DATA", f"Vendor GSTIN '{h['gstin']}' looks wrong", "gstin",
                         h["gstin"]))
    # ---- NEW: checks that catch typical misreads of the invoice (all on the invoice's own numbers) ----
    _gst = (h.get("gstin") or "").strip().upper()
    if _gst and GSTIN_RE.match(_gst) and not gstin_ok(_gst):          # textutil.repair_gstin already tried to fix it
        iss.append(issue("GSTIN_CHECKSUM", RECON, "DATA",
                         f"Vendor GSTIN '{_gst}' fails the GST check digit - a character was probably misread",
                         "gstin", _gst))
    _seller_state = _gst[:2]
    if _seller_state.isdigit() and not (c > 0 and g > 0):          # c>0 and g>0 is already MIXED_GST
        if _seller_state == BUYER_STATE_CODE and g > 0:
            iss.append(issue("TAX_TYPE_MISMATCH", RECON, "TAX",
                             f"Seller GSTIN is in the buyer's state ({_seller_state}) so CGST+SGST is expected, "
                             f"but IGST {g:,.2f} was read", "igst", g, ""))
        elif _seller_state != BUYER_STATE_CODE and (c > 0 or s > 0):
            iss.append(issue("TAX_TYPE_MISMATCH", RECON, "TAX",
                             f"Seller GSTIN is in another state ({_seller_state}) so IGST is expected, "
                             f"but CGST {c:,.2f} / SGST {s:,.2f} was read", "cgst", c, ""))
    if g > 0 and sub > 0 and abs(g - sub) <= max(1.0, sub * 0.005):
        iss.append(issue("IGST_EQUALS_SUBTOTAL", RECON, "DATA",
                         "IGST equals the taxable value - the wrong box was probably read", "igst", g, sub))
    if sub > 0 and tax > 0 and not (4 <= tax / sub * 100 <= 29):
        iss.append(issue("TAX_RATIO_OUT_OF_BAND", RECON, "DATA",
                         f"Total tax is {tax / sub * 100:.1f}% of the taxable value (expected about 5-28%) - "
                         f"an amount was probably misread", "total_tax", tax, sub))
    _cand = h.get("grn_candidates") or {}                          # set by the extraction step when both places had a GRN
    _g_top, _g_stamp = _cand.get("grn_top_margin") or "", _cand.get("grn_stamp") or ""
    if _g_top and _g_stamp and _g_top != _g_stamp:
        # category MISSING so an approved amount deviation can never waive it (same as GRN_NOT_IN_SAP)
        iss.append(issue("GRN_CONFLICT", RECON, "MISSING",
                         f"Two different GRNs were read: {_g_top} (top margin) and {_g_stamp} (receiving stamp) - "
                         f"{h.get('grn_number') or _g_top} was used, please confirm",
                         "grn_number", f"{_g_top} / {_g_stamp}"))
    if not lines:
        iss.append(issue("NO_LINES", RECON, "DATA", "No line items could be read from the invoice", "lines"))
    else:
        line_sum = round(sum(l.get("amount", 0) or 0 for l in lines), 2)
        if sub > 0 and abs(line_sum - sub) > max(rt, sub * cfg.amount_tolerance):
            iss.append(issue("LINES_TOTAL_MISMATCH", RECON, "DATA",
                             f"Line items add up to {line_sum:,.2f} but taxable value is {sub:,.2f}", "lines"))
        # NEW: each row must satisfy quantity x rate = amount (a misread digit shows up here before SAP is checked)
        _bad = [i + 1 for i, l in enumerate(lines)
                if to_num(l.get("quantity")) and to_num(l.get("rate"))
                and abs(to_num(l["quantity"]) * to_num(l["rate"]) - to_num(l.get("amount")))
                > max(1.0, 0.002 * abs(to_num(l.get("amount"))))]
        if _bad and not is_service_h(h):          # service rows: trip / day / km columns - only the consolidated total counts
            iss.append(issue("LINE_QTY_RATE_MISMATCH", QTY_RATE_SEVERITY, "DATA",
                             "Quantity x rate does not equal the amount on line(s) " + ", ".join(map(str, _bad[:8])) + " (" + "; ".join(
                                 f"line {n}: {to_num(lines[n - 1].get('quantity')):g} x {to_num(lines[n - 1].get('rate')):g} = "
                                 f"{to_num(lines[n - 1].get('quantity')) * to_num(lines[n - 1].get('rate')):,.2f} vs {to_num(lines[n - 1].get('amount')):,.2f}"
                                 for n in _bad[:4]) + ")",
                             "lines", ", ".join(map(str, _bad))))
    if h.get("confidence") and h["confidence"] < 60:
        iss.append(issue("LOW_CONFIDENCE", RECON, "DATA", f"Low AI confidence ({h['confidence']}%)"))

    # ---------------------------------------------------------------- values the extraction marked as unclear
    sources = h.get("field_sources") or {}
    for field, reason in (sources.get("_review") or {}).items():
        if str(sources.get(field, "")) not in ("MANUAL", "VISION_TOTALS", "SAP_EKBE", "LINES_VERIFIED") \
                and not _flag_proven(field, reason, h, lines):                    # typed / proven since
            iss.append(issue("EXTRACTION_REVIEW", RECON, "DATA", f"Please verify {field.replace('_', ' ')}: {reason}", field))

    # ---------------------------------------------------------------- an approved deviation waives RECON
    if h.get("approved_variance"):
        for i in iss:
            if i["severity"] == RECON and i.get("category") != "MISSING":     # missing data can never be waived
                i["severity"] = WAIVED

    # ---------------------------------------------------------------- how much of the invoice was read?
    # 10 mandatory fields. Everything read but a few gaps -> a person completes it in RECONCILE;
    # too much missing (< min_completeness) -> BLOCKED. "Not in SAP" and multi-PO always stay BLOCKED.
    missing = [i for i in iss if i["severity"] == BLOCK and i["code"] in FIELD_MISSING_CODES]
    gone = {i["field"] for i in missing}
    if not norm_hsn(h.get("hsn_sac")) and not any(norm_hsn(l.get("hsn_sac")) for l in (h.get("lines") or [])):
        gone.add("hsn_sac")                      # HSN not read (its own RECON issue is raised in the HSN check)
    done = max(0, len(MANDATORY_FIELDS) - len(gone))
    h["completeness"] = round(done / len(MANDATORY_FIELDS), 2)
    # a PO that could not be read (and could not be found in SQL from the GRN / invoice no.) no longer blocks by itself:
    # 70 % or more read -> RECONCILE, a person types the PO and pushes it. Only < 70 % read stays BLOCKED.
    if missing and h["completeness"] >= cfg.min_completeness - 1e-9:
        for i in missing:
            i["severity"] = RECON
            i["message"] += f" ({int(h['completeness'] * 100)}% of the invoice was read - please complete it)"

    # Raw material: PO, GRN, lines and freight / packing all agree with SAP -> reading doubts do not hold the invoice
    open_ = [i for i in iss if i["severity"] in (BLOCK, RECON)]
    bad_gstin = any(i["code"] == "GSTIN_CHECKSUM" for i in open_)
    soft = lambda i: (i["code"] in ("GSTIN_CHECKSUM", "LOW_CONFIDENCE") or (i["code"] == "TAX_TYPE_MISMATCH" and bad_gstin)
                      or (i["code"] == "EXTRACTION_REVIEW" and i.get("field") == "lines"))
    if h.get("_sap_charges_matched") and h.get("sap_checked") and h.get("grn_in_sap") and all(soft(i) for i in open_):
        for i in open_:
            i["severity"] = WAIVED

    blocked = any(i["severity"] == BLOCK for i in iss)
    recon = any(i["severity"] == RECON for i in iss)
    queue = QUEUE_BLOCKED if blocked else (QUEUE_RECONCILE if recon else QUEUE_MATCHED)
    status = STATUS_MATCHED if queue == QUEUE_MATCHED else STATUS_REVIEW

    h["issues"] = iss
    h["queue"], h["status"], h["validation_status"] = queue, status, status
    h["variance_amount"] = round(variance_total, 2) if variance_total else 0.0
    h["validation_errors"] = {                                # legacy shape (Excel export, older tools)
        "status": status,
        "red_flag": [i["message"] for i in iss if i["code"] == "MULTI_PO"],       # information only
        "missing": [i["message"] for i in iss if i["severity"] == BLOCK and i["code"] != "MULTI_PO"],
        "mismatch": [i["message"] for i in iss if i["severity"] == RECON and i.get("category") != "DATA"],
        "doubt": [i["message"] for i in iss if i["severity"] == RECON and i.get("category") == "DATA"],
    }
    return h


def to_num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def exception_type(issues: list[dict]) -> str:
    """Single label for the Error-flow list: the most serious open issue decides.
    Uses .get() for 'category' to safely handle legacy issue dicts that may be missing the key."""
    open_ = [i for i in issues if i.get("severity") in (BLOCK, RECON)]
    if not open_:
        return ""
    if any(i.get("severity") == BLOCK for i in open_):
        return "Blocked"
    if any(i.get("category") == "MISSING" for i in open_):
        return "Data missing"
    for cat, label in (("QUANTITY", "Quantity mismatch"), ("PRICE", "Price variance"),
                       ("TAX", "Tax / HSN"), ("HSN", "Tax / HSN")):
        if any(i.get("category") == cat for i in open_):
            return label
    return "Other mismatch"
