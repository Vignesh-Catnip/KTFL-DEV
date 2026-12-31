"""
Pure business logic - no SAP, no DB. Fully unit-tested.

  * SAP number / date formatting and parsing
  * deciding which MIRO item rows belong to the invoice's GRN
  * cross-checking the selected rows against the invoice from the database
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime


class MiroDataError(Exception):
    """The invoice data and SAP do not agree -> invoice goes to REVIEW, never retried blindly."""
    ROBOT_SUPPRESS_NAME = True


# ---------------------------------------------------------------- numbers / dates

def parse_sap_number(text: str, decimal_sep: str = ".") -> float:
    """'1,23,456.78' / '1.234,56' / '12.000-' / '' -> float. SAP puts the minus sign at the end."""
    s = str(text or "").strip().replace(" ", "")
    if not s:
        return 0.0
    neg = s.endswith("-") or s.startswith("-")
    s = s.strip("-")
    thousands = "," if decimal_sep == "." else "."
    s = s.replace(thousands, "").replace(decimal_sep, ".")
    s = re.sub(r"[^0-9.]", "", s)
    if not s or s == ".":
        return 0.0
    val = float(s)
    return -val if neg else val


def format_sap_amount(value: float, decimal_sep: str = ".") -> str:
    """Amount as the user would type it - no thousands separator: 619763.14 -> '619763.14' / '619763,14'."""
    s = f"{float(value):.2f}"
    return s.replace(".", ",") if decimal_sep == "," else s


DATE_INPUT_FORMATS = ("%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d.%m.%y", "%d/%m/%y",
                      "%d-%m-%y", "%d-%b-%Y", "%d-%b-%y", "%d %b %Y", "%d %B %Y")


def format_sap_date(raw: str, out_format: str = "%d.%m.%Y") -> str:
    raw = str(raw or "").strip()
    if not raw:
        raise MiroDataError("Invoice date is empty")
    for f in DATE_INPUT_FORMATS:
        try:
            dt = datetime.strptime(raw, f)
            if dt.year < 100:
                dt = dt.replace(year=dt.year + 2000)
            return dt.strftime(out_format)
        except ValueError:
            continue
    raise MiroDataError(f"Invoice date '{raw}' is not a valid date")


def norm_doc(v) -> str:
    """Document numbers: strip spaces and leading zeros so '005000343863' == '5000343863'."""
    return re.sub(r"\s+", "", str(v or "")).lstrip("0")


# ---------------------------------------------------------------- MIRO rows

@dataclass
class MiroRow:
    index: int              # absolute row index in the MIRO table (0-based)
    po: str = ""
    po_item: str = ""
    ref_doc: str = ""       # Reference Document (GRN / material document)
    amount: float = 0.0
    quantity: float = 0.0
    text: str = ""
    hsn: str = ""           # HSN/SAC shown in the MIRO item row (DRSEG-HSN_SAC)


@dataclass
class SelectionPlan:
    rows: list = field(default_factory=list)       # MiroRow objects to select
    selected_amount: float = 0.0
    selected_quantity: float = 0.0
    other_grns: list = field(default_factory=list)  # GRNs present in the table we did NOT select
    warnings: list = field(default_factory=list)
    charge_rows: list = field(default_factory=list)  # raw material: Freight / Packing / Insurance rows (no GRN) selected by amount + text
    ref_used: str = ""                               # the reference document that selected the rows (GRN, or the Service Entry Sheet)

    @property
    def all_rows(self) -> list:
        return sorted(list(self.rows) + list(self.charge_rows), key=lambda r: r.index)

    @property
    def indexes(self) -> list:
        return [r.index for r in self.all_rows]


def _amt(v) -> float:
    try:
        return max(float(v or 0), 0.0)
    except (TypeError, ValueError):
        return 0.0


def charge_parts(invoice: dict) -> dict:
    """Raw material invoice: {'Freight': x, 'Loading and packing': y, 'Insurance': z} (only the ones > 0)."""
    parts = {"Freight": _amt(invoice.get("freight_charge")),
             "Loading and packing": _amt(invoice.get("loading_packing_charge")),
             "Insurance": _amt(invoice.get("insurance_charge"))}
    return {k: round(v, 2) for k, v in parts.items() if v > 0}


def extra_charges(invoice: dict) -> float:
    """Freight + loading & packing + insurance of a raw material invoice (inside its taxable value, not on the goods receipt)."""
    return round(sum(charge_parts(invoice).values()), 2)


# ---------------------------------------------------------------- service invoices / charge rows

def is_service(invoice: dict) -> bool:
    """SERVICE PO document type (invoices.invoice_type). Service invoices: the Service Entry Sheet (EKBE.LFBNR) identifies the MIRO
    line. The PO number is not looked at."""
    return str(invoice.get("invoice_type") or "").strip().upper() == "SERVICE"


CHARGE_WORDS = {"Freight": ("FREIGHT", "FRT", "TRANSPORT", "CARTAGE"),
                "Loading and packing": ("PACK", "LOADING", "LOAD"),
                "Insurance": ("INSUR",)}


def find_charge_rows(rows: list, invoice: dict, po: str, taken: set, tolerance: float = 1.0) -> tuple:
    """Raw material: the Freight / Loading and packing / Insurance rows of the MIRO table. They carry NO Reference Document (no GRN) and
    stand as separate rows below the GRN rows, so they are found by TEXT + AMOUNT - never by GRN - and the GRN rows stay untouched.
    One row per charge: its text names the charge AND its amount equals the invoice charge. Several candidates / none -> not selected
    (warning) - nothing is guessed. Returns (rows, warnings)."""
    parts = charge_parts(invoice)
    found, warns, used = [], [], set(taken)
    for name, amount in parts.items():
        words = CHARGE_WORDS[name]
        cands = [r for r in rows
                 if r.index not in used and not norm_doc(r.ref_doc)
                 and (not po or not norm_doc(r.po) or norm_doc(r.po) == po)
                 and any(w in str(r.text or "").upper() for w in words)
                 and abs(r.amount - amount) <= tolerance]
        if len(cands) == 1:
            found.append(cands[0])
            used.add(cands[0].index)
        elif len(cands) > 1:
            warns.append(f"{name} {amount:,.2f}: {len(cands)} MIRO rows fit by text and amount - not selected (ambiguous)")
        else:
            warns.append(f"{name} {amount:,.2f}: no MIRO row without GRN with such text and amount")
    return found, warns


def plan_selection(rows: list, invoice: dict, amount_tolerance: float = 1.0) -> SelectionPlan:
    """
    Decide which MIRO rows to tick.

    Rule: a row is taken when its Reference Document == the invoice's GRN number
          (and, when the row shows a PO, that PO == the invoice PO).
    Checks (raise MiroDataError -> REVIEW):
          * GRN number missing
          * no row in MIRO carries that GRN
          * selected GR value differs from the invoice taxable value by > tolerance
          * invoice line count / quantity cannot be covered by the GRN rows
    """
    grn = norm_doc(invoice.get("grn_number"))
    po = norm_doc(invoice.get("po_number"))
    if not grn:
        raise MiroDataError("GRN number is empty in the database - cannot pick MIRO lines")
    ses = norm_doc(invoice.get("service_entry_sheet")) if is_service(invoice) else ""
    if is_service(invoice) and not ses:
        raise MiroDataError("Service invoice: Service Entry Sheet (EKBE.LFBNR of the GRN) is empty in the database - "
                            "the service line cannot be identified in MIRO (the GRN number is not used for service lines)")

    data_rows = [r for r in rows if norm_doc(r.ref_doc) or norm_doc(r.po)]
    if not data_rows:
        raise MiroDataError(f"MIRO shows no items for PO {invoice.get('po_number')} "
                            f"(PO fully invoiced, wrong PO, or GR not posted)")

    plan = SelectionPlan()
    key = ses or grn                       # service invoice: the Service Entry Sheet is the reference of the MIRO line
    plan.ref_used = key
    what = f"Service Entry Sheet {invoice.get('service_entry_sheet')}" if ses else f"GRN {invoice.get('grn_number')}"
    for r in data_rows:
        if norm_doc(r.ref_doc) != key:
            continue
        if po and norm_doc(r.po) and norm_doc(r.po) != po:
            plan.warnings.append(f"Row {r.index + 1}: {what} but PO {r.po} (expected {po}) - skipped")
            continue
        plan.rows.append(r)

    plan.other_grns = sorted({r.ref_doc.strip() for r in data_rows
                              if norm_doc(r.ref_doc) and norm_doc(r.ref_doc) != key})

    if not plan.rows:
        seen = ", ".join(plan.other_grns) or "none"
        raise MiroDataError(f"{what} not found in MIRO item list "
                            f"(Reference Documents shown: {seen})")

    plan.selected_amount = round(sum(r.amount for r in plan.rows), 2)
    plan.selected_quantity = round(sum(r.quantity for r in plan.rows), 3)

    subtotal = float(invoice.get("subtotal") or 0)
    if is_service(invoice):                  # ONE consolidated amount: the sum of ALL invoice line amounts (not line by line)
        vis = [float(l.get("amount") or 0) for l in invoice.get("lines") or []]
        subtotal = round(sum(vis), 2) or subtotal
    charges = extra_charges(invoice)
    if charges > 0 and not is_service(invoice):
        crows, cwarn = find_charge_rows(data_rows, invoice, po, {r.index for r in plan.rows}, max(amount_tolerance, 1.0))
        plan.charge_rows = crows
        plan.warnings += cwarn
        if crows:
            found = round(sum(r.amount for r in crows), 2)
            if abs(plan.selected_amount + found - float(invoice.get("subtotal") or 0)) <= amount_tolerance or abs(
                    plan.selected_amount - (float(invoice.get("subtotal") or 0) - found)) <= amount_tolerance:
                charges = round(charges - found, 2)            # these charges are on their own MIRO rows: nothing left for unplanned costs
                subtotal = round(float(invoice.get("subtotal") or 0) - found, 2)
                plan.warnings.append(f"Freight / packing / insurance rows selected by amount + text: "
                                     f"{[r.index + 1 for r in crows]} = {found:,.2f} (no GRN on these rows)")
            else:
                plan.charge_rows = []
                plan.warnings.append("Charge rows found by text + amount but GRN rows + charge rows do not equal the taxable value - not selected")
    if charges > 0 and subtotal > charges and abs(plan.selected_amount - subtotal) > amount_tolerance:
        # raw material: normally the goods receipt already contains freight / loading & packing (PO price incl. charges) and the
        # rows equal the taxable value; when it does not, the rows equal the material value (taxable - charges)
        subtotal = round(subtotal - charges, 2)
    if subtotal > 0 and abs(plan.selected_amount - subtotal) > amount_tolerance:
        raise MiroDataError(
            f"GRN {invoice.get('grn_number')} rows total {plan.selected_amount:,.2f} but invoice "
            f"{'material value (taxable ' + format(float(invoice.get('subtotal') or 0), ',.2f') + ' - charges ' + format(charges, ',.2f') + ')' if charges > 0 else 'taxable value'}"
            f" is {subtotal:,.2f} (diff {plan.selected_amount - subtotal:,.2f}, "
            f"tolerance {amount_tolerance})")

    lines = [l for l in invoice.get("lines") or [] if float(l.get("amount") or 0) or float(l.get("quantity") or 0)]
    if lines:
        inv_qty = round(sum(float(l.get("quantity") or 0) for l in lines), 3)
        if inv_qty and plan.selected_quantity and abs(inv_qty - plan.selected_quantity) > 0.001:
            plan.warnings.append(f"Quantity: invoice lines {inv_qty:g} vs GRN rows "
                                 f"{plan.selected_quantity:g} (UoM may differ) - amount matched, continuing")
    return plan


# ---------------------------------------------------------------- HSN / SAC

def norm_hsn(v) -> str:
    return re.sub(r"\D", "", str(v or ""))


def wht_type(invoice: dict, path: str) -> str:
    """Withholding tax type (194Q / 194C) of the invoice's PO document type, from the document type list made from the
    business Excel. Nothing is assumed: unknown document type or no list -> the invoice is not posted."""
    doc = str(invoice.get("po_doc_type") or "").strip().upper()
    if not doc:
        raise MiroDataError("PO document type is empty on this invoice - open it, press Save, then Push again")
    try:
        with open(path, encoding="utf-8") as fh:
            entry = (json.load(fh).get("doc_types") or {}).get(doc) or {}
    except (OSError, ValueError) as exc:
        raise MiroDataError(f"Document type list could not be read ({path}): {exc}")
    wht = str(entry.get("wht") or "").strip().upper()
    if not wht or str(entry.get("status") or "confirmed").lower() != "confirmed":
        raise MiroDataError(f"No confirmed withholding tax type for PO document type {doc} in the list - not posted")
    return wht


def is_subcontract(invoice: dict) -> bool:
    """Subcontract invoice (HSN 998898): decided by the PO document type (invoices.invoice_type set at extraction).
    The PO number is not looked at."""
    return str(invoice.get("invoice_type") or "").strip().upper() == "SUBCONTRACT"



def with_default_hsn(invoice: dict, hsn: str) -> dict:
    """Copy of an 83-series invoice whose header and lines all carry the default HSN (the invoice's own HSN is ignored)."""
    inv = dict(invoice)
    inv["hsn_sac"] = hsn
    inv["lines"] = [{**l, "hsn_sac": hsn} for l in (invoice.get("lines") or [])]
    return inv


def plan_hsn(rows: list, invoice: dict, amount_tolerance: float = 1.0) -> tuple[dict, list]:
    """
    Expected HSN for every selected MIRO row, from the database.
    Returns ({row_index: new_hsn} for rows whose HSN must be CHANGED, notes).

    Which DB HSN belongs to a row:
      1. invoice line with the same PO item (00010 == 10)
      2. only ONE HSN on the whole invoice (lines + header) -> that one for every row
      3. exactly one invoice line with the same amount (+- tolerance)
      otherwise -> MiroDataError (REVIEW): cannot decide safely
    No HSN at all in the DB -> nothing to check (note only).
    """
    lines = [l for l in invoice.get("lines") or []]
    header = norm_hsn(invoice.get("hsn_sac"))
    all_hsn = {norm_hsn(l.get("hsn_sac")) for l in lines} | {header}
    all_hsn.discard("")
    notes = []
    if not all_hsn:
        notes.append("HSN: no HSN/SAC in the database for this invoice - not checked")
        return {}, notes

    changes = {}
    for r in rows:
        want, how = "", ""
        by_item = [norm_hsn(l.get("hsn_sac")) for l in lines
                   if norm_doc(l.get("po_item")) and norm_doc(l.get("po_item")) == norm_doc(r.po_item)
                   and norm_hsn(l.get("hsn_sac"))]
        if len(set(by_item)) == 1:
            want, how = by_item[0], f"PO item {r.po_item}"
        elif len(all_hsn) == 1:
            want, how = next(iter(all_hsn)), "only HSN on invoice"
        else:
            by_amt = [norm_hsn(l.get("hsn_sac")) for l in lines
                      if norm_hsn(l.get("hsn_sac"))
                      and abs(float(l.get("amount") or 0) - r.amount) <= amount_tolerance]
            if len(set(by_amt)) == 1:
                want, how = by_amt[0], f"amount {r.amount:,.2f}"
        if not want:
            raise MiroDataError(f"HSN: invoice has several HSN codes {sorted(all_hsn)} and MIRO row "
                                f"{r.index + 1} (PO item {r.po_item}, {r.amount:,.2f}) cannot be matched "
                                f"to one of them")
        have = norm_hsn(r.hsn)
        if have == want:
            notes.append(f"HSN row {r.index + 1}: {have} OK ({how})")
        else:
            changes[r.index] = want
            notes.append(f"HSN row {r.index + 1}: SAP '{r.hsn or '-'}' -> DB {want} ({how}) - will change")
    return changes, notes


# ---------------------------------------------------------------- SAP messages

DOC_NO_RE = re.compile(r"\b(\d{10})\b")


# A popup can mention other 10-digit numbers (PO, reference), so for popups only a number that sits next to
# "document"/"invoice"/"posted"/"created"/"parked" counts.
_DOC_CONTEXT_RE = re.compile(
    r"(?:document|invoice|beleg)\w*\s*(?:no\.?|number|nr\.?)?\s*[:#]?\s*(\d{10})"
    r"|(\d{10})\s*(?:was|has been|wurde)?\s*(?:posted|created|parked|saved|gebucht|erzeugt)",
    re.IGNORECASE)


def extract_document_number(status_text: str, strict: bool = False) -> str:
    """'Document no. 5105600123 created' -> '5105600123'.  strict=True (popup text): only a number next to a
    word like document / posted / created counts."""
    t = status_text or ""
    m = _DOC_CONTEXT_RE.search(t)
    if m:
        return m.group(1) or m.group(2)
    if strict:
        return ""
    m = DOC_NO_RE.search(t)
    return m.group(1) if m else ""


_JOURNAL_NO_RE = re.compile(r"journal\s*(?:entry)?\s*(?:no\.?|number|nr\.?)?\s*[:#]?\s*(\d{6,12})", re.I)


def extract_journal_number(text: str) -> str:
    """'Invoice document 5100205724 was posted (Journal Entry: 2728005645)' -> '2728005645' ('' when none)."""
    m = _JOURNAL_NO_RE.search(text or "")
    return m.group(1) if m else ""


DUPLICATE_HINTS = ("already entered", "already been entered", "duplicate", "bereits erfasst")


def is_duplicate_message(text: str) -> bool:
    t = (text or "").lower()
    return any(h in t for h in DUPLICATE_HINTS)


TIMEOUT_HINTS = ("timeout", "time-out", "time out", "timed out", "time limit exceeded", "zeitlimit", "zeitüberschreitung")


def is_timeout_message(text: str) -> bool:
    """A SAP status / popup text that says the transaction timed out."""
    t = (text or "").lower()
    return any(h in t for h in TIMEOUT_HINTS)


_DOC_TYPE_RE = re.compile(r"doc(?:ument)?\.?\s*typ[e]?\s+(?:is\s+)?incorrect.*?maintain\s+as\s+([A-Za-z0-9]{1,4})", re.I | re.S)


def wrong_doc_type(text: str) -> str:
    """'Cancel | Doc Type Is Incorrect Please Maintain as X0' -> 'X0' ('' when it is another message)."""
    m = _DOC_TYPE_RE.search(text or "")
    return m.group(1).upper() if m else ""
