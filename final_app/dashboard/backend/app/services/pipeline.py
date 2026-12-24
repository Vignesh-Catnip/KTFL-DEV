"""
The whole journey of one invoice:

    PDF -> vision extraction (header + lines) -> GRN stamp -> SAP cross-check -> GST tax code
        -> classify (MATCHED / RECONCILE / BLOCKED) -> PostgreSQL

`process_pdf` is used by the upload worker; `recheck_invoice` re-runs only the SAP + GST + classification
part after a person corrected data on the dashboard.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from ..models import Invoice
from . import evidence as evmod, pdfio
from .gst import apply_tax_code
from .normalize import normalize
from .persist import (apply_state, audit, find_duplicate, header_from_invoice, save_new_invoice,
                      sync_lines)
from .sap import SapGateway, get_sap, sap_enrich
from .textutil import (clean_grn, grn_is_valid, is_material_po, is_processable_po, is_service_po, is_subcontract_po,
                       is_valid_po, snap_gst_rate)
from .textutil import GST_STANDARD_RATES
from .policy import currency_exception, sap_policy_exception
from .validate import validate
from .vlm import VlmClient, get_vlm

log = logging.getLogger("clearmatch.pipeline")


@dataclass
class PipelineResult:
    outcome: str                 # CREATED / DUPLICATE / EXCEPTION
    invoice_id: int | None
    queue: str | None
    notes: list[str]
    duplicate_of: int | None = None
    reason: str = ""            # EXCEPTION: reason key (po_series_mismatch / grn_date_cutoff / ...)
    message: str = ""


def check_against_sap(db: Session, h: dict, lines: list[dict], gw: SapGateway | None,
                      allow_grn_switch: bool = True) -> list[str]:
    """SAP cross-check -> GST tax code -> queue. Mutates h / lines. Returns notes."""
    # values re-derived from SAP on every run (never carried over from an earlier run)
    h["sap_tax_code"], h["grn_date"], h["po_date"], h["sap_hsn"] = "", "", "", ""
    h["grn_amount"], h["tax_code_match"], h["po_in_sap"] = None, None, False
    from .policy import resolve_type
    resolve_type(gw, h)                                       # PO document type (EKKO.BSART) decides: material / subcontract / service
    po_before_known = h.get("po_number") or ""
    from .policy import invoice_type
    used = invoice_type(h)                                    # the flow the first enrichment runs (before a PO may be found in SQL)
    try:
        notes = sap_enrich(gw, h, lines, allow_grn_switch=allow_grn_switch)
    except Exception as exc:                                  # a SAP outage must not lose the invoice
        log.exception("SAP lookup failed")
        h["sap_checked"] = False
        notes = [f"SAP lookup error: {type(exc).__name__}: {exc}"]
    if gw is not None and h.get("po_number") and h.get("po_number") != po_before_known:
        resolve_type(gw, h)                                   # the PO was found IN SQL during the enrichment: its document type may be another flow
        if invoice_type(h) != used:
            log.info("PO %s document type %s -> %s flow, enriching again", h.get("po_number"), h.get("po_doc_type"), invoice_type(h))
            try:
                notes += sap_enrich(gw, h, lines, allow_grn_switch=False)
            except Exception as exc:
                log.exception("SAP lookup failed")
                h["sap_checked"] = False
                notes.append(f"SAP lookup error: {type(exc).__name__}: {exc}")
    apply_tax_code(db, h, notes)
    from ..config import get_settings
    from .doctype import apply_doc_type
    apply_doc_type(db, h, get_settings().sap_client or None)         # Details-tab document type of the plant
    validate(h, lines)
    return notes


def _extras(h: dict) -> float:
    return float(h.get("round_off") or 0) + float(h.get("other_charges") or 0)


def _totals_ok(h: dict) -> bool:
    """subtotal + taxes (+ round-off / other charges) = total (INR 2 slack or 0.1 %)."""
    tot = float(h.get("total") or 0)
    if tot <= 0 or float(h.get("subtotal") or 0) <= 0:
        return False
    calc = float(h["subtotal"]) + float(h.get("cgst") or 0) + float(h.get("sgst") or 0) + float(h.get("igst") or 0) + _extras(h)
    return abs(calc - tot) <= max(2.0, tot * 0.001)


def _totals_suspicious(h: dict, lines: list[dict]) -> bool:
    """Consistent on their own (subtotal + tax = total) but implausible: the tax is not a legal GST rate of the taxable value, or
    the line amounts do not add up to the taxable value (a column total was read as the taxable value)."""
    sub = float(h.get("subtotal") or 0)
    if sub <= 0:
        return False
    tax = float(h.get("cgst") or 0) + float(h.get("sgst") or 0) + float(h.get("igst") or 0)
    if tax > 0:
        rate = tax / sub * 100
        if abs(snap_gst_rate(rate) - rate) > 0.4 or snap_gst_rate(rate) not in GST_STANDARD_RATES:
            return True
    amts = sum(float(l.get("amount") or 0) for l in lines or [])
    return amts > 0 and abs(amts - sub) > max(2.0, sub * 0.01) and abs(amts - sub) > float(h.get("freight_charge") or 0) + \
        float(h.get("loading_packing_charge") or 0) + float(h.get("insurance_charge") or 0) + 2.0


def _second_read_totals(vlm, path, h: dict, filename: str, lines: list[dict] | None = None) -> None:
    """The first read of the amounts does not add up -> read the totals box again, cropped and in high
    resolution. The new numbers are used ONLY when they add up (a consistent read never replaces ... a consistent one)."""
    from ..config import get_settings
    suspicious = _totals_suspicious(h, lines or [])
    if not get_settings().totals_pass or (_totals_ok(h) and not suspicious) or not hasattr(vlm, "read_totals"):
        return
    try:
        t = vlm.read_totals(pdfio.totals_images(path)) or {}
    except Exception:
        log.exception("%s: totals second read failed", filename)
        return
    cand = dict(h)
    cand.update({k: t.get(k, 0.0) for k in ("subtotal", "cgst", "sgst", "igst", "round_off", "other_charges", "total")})
    if _totals_ok(cand) and not (suspicious and _totals_suspicious(cand, lines or [])):
        log.info("%s: amounts re-read from the totals box (%s -> %s)", filename,
                 (h.get("subtotal"), h.get("total")), (cand["subtotal"], cand["total"]))
        for k in ("subtotal", "cgst", "sgst", "igst", "round_off", "other_charges", "total"):
            h[k] = cand[k]
        h["total_tax"] = round(h["cgst"] + h["sgst"] + h["igst"], 2)
        h["gst_rate_percent"] = snap_gst_rate(h["total_tax"] / h["subtotal"] * 100) if h["subtotal"] > 0 else None
        h["field_sources"].update({k: "VISION_TOTALS" for k in ("subtotal", "cgst", "sgst", "igst", "total")})
        from .rawcharges import rebuild_absurd_totals
        h.setdefault("evidence_notes", []).extend(rebuild_absurd_totals(h, lines or []))



def _looks_like_grn_digits(po: str, h: dict) -> bool:
    """True when a 'handwritten PO' is really the handwritten GRN (50...) read with a different prefix: the digits after
    the 2-digit prefix share a run of 5+ digits with a 50-number written on the invoice (GRN / handwritten notes)."""
    cands = [re.sub(r"\D", "", str(x)) for x in (h.get("grn_number"), h.get("handwritten_references"), h.get("scroll_number"))]
    cands += re.findall(r"50\d{4,8}", re.sub(r"[^\d/ ]", "", str(h.get("handwritten_references") or "")).replace("/", ""))
    body = po[2:]
    for c in cands:
        if not c or not c.startswith("50"):
            continue
        for i in range(0, max(0, len(body) - 4)):
            w = body[i:i + 5]
            if sum(ch != "0" for ch in w) >= 4 and w in c:        # a run of real digits (not just the zero padding)
                return True
    return False

def _veto_service_po_by_model(vlm, images, h: dict, ev: "evmod.Evidence", filename: str) -> None:
    """No Tesseract: before a service PO (81/82/83) sends an invoice away, ask the model what label sits next to that
    number. 'Mo. No.' / 'Ph. No.' / 'DC No' / 'LR No' ... -> it is not a PO: dropped (and the handwritten-PO look-up follows)."""
    if ev.available or not hasattr(vlm, "read_handwritten_po") or not hasattr(vlm, "number_label"):
        return
    pos = [p for p in ([h.get("po_number") or ""] + list(h.get("po_numbers_printed") or [])) if is_service_po(p)]
    for po in dict.fromkeys(pos):
        try:
            label = vlm.number_label(images, po)
        except Exception:
            log.exception("%s: number label look-up failed", filename)
            continue
        if label and (evmod._PHONE_CTX.search(label) or evmod._OTHER_CTX.search(label)) \
                and not re.search(r"\bP\.?\s?O\b|purchase", label, re.I):
            log.info("%s: %s is labelled '%s' on the page - not a PO", filename, po, label)
            h.setdefault("evidence_notes", []).append(f"{po} is labelled '{label}' - not a PO")
            ev.phones.add(po)
            if h.get("po_number") == po:
                h["po_number"] = ""
            h["po_numbers_printed"] = [p for p in h.get("po_numbers_printed", []) if p != po]
            h["po_numbers_all"] = ",".join(p for p in str(h.get("po_numbers_all") or "").split(",") if p and p != po)


def _regstin_by_model(vlm, path, h: dict, buyer_prefixes: tuple[str, ...], filename: str) -> None:
    """The seller GSTIN failed its checksum (a misread character) and there is no OCR: read the header again, cropped and
    large. Only a checksum-valid GSTIN is accepted, and never the buyer's."""
    from .textutil import gstin_ok
    if gstin_ok(h.get("gstin") or "") or not hasattr(vlm, "read_seller_gstins"):
        return
    try:
        found = vlm.read_seller_gstins(pdfio.band_images(path, 0.0, 0.45))
    except Exception:
        log.exception("%s: GSTIN re-read failed", filename)
        return
    sellers = [f["gstin"] for f in found if not any(f["gstin"].startswith(p) for p in buyer_prefixes)]
    pick = next((f["gstin"] for f in found if f["role"] == "seller" and f["gstin"] in sellers), sellers[0] if len(sellers) == 1 else "")
    if pick:
        log.info("%s: GSTIN %s -> %s (header re-read)", filename, h.get("gstin"), pick)
        h.setdefault("evidence_notes", []).append(f"GSTIN {h.get('gstin') or '(empty)'} -> {pick} (header re-read)")
        h["gstin"] = pick
        h["field_sources"]["gstin"] = "VISION_HEADER"


def _exception_reason(h: dict, lines: list[dict], ev: "evmod.Evidence") -> tuple[str, str] | None:
    """Only MATERIAL invoices are processed. Returns (folder, message) for an invoice that must go to the
    exception folder instead: service PO (81 / 82). An HSN / SAC starting with 99 is allowed.
    The reading must be corroborated by the OCR text (when OCR is available) - a phone number or a mis-read digit
    must never send a material invoice away. An uncorroborated reading is left to the SERVICE_PO_NOT_ALLOWED block."""
    pos = [p for p in ([h.get("po_number") or ""] + list(h.get("po_numbers_printed") or [])
                       + str(h.get("po_numbers_all") or "").split(",")) if p]
    svc = [p for p in pos if is_service_po(p.strip()) and p not in ev.phones and evmod.corroborates_po(ev, p)]
    if svc and not is_processable_po(h.get("po_number") or ""):
        return "po_series_mismatch", f"PO {svc[0]} belongs to a blocked PO series (BLOCKED_PO_SERIES) - it is not processed"
    po_main = (h.get("po_number") or "").strip()
    # same safeguard as for service POs: the OCR text must show that number (a phone / mis-read digit never exiles an invoice)
    if (po_main and is_valid_po(po_main) and not is_processable_po(po_main)
            and po_main not in ev.phones and evmod.corroborates_po(ev, po_main)):
        return "po_series_mismatch", f"PO {po_main} is not an allowed PO series (PO_SERIES) - it is not processed"
    return None


def _grn_date_exception(h: dict) -> tuple[str, str] | None:
    """TEMPORARY rule: a GRN dated after GRN_CUTOFF_DATE (SAP MSEG.BUDAT_MKPF, via DATALAKE) goes to the exception folder.
    Empty GRN_CUTOFF_DATE switches the rule off. A missing / unreadable GRN date never triggers it."""
    from datetime import datetime as _dt
    from ..config import get_settings as _gs
    cutoff_s = (_gs().grn_cutoff_date or "").strip()
    grn_s = str(h.get("grn_date") or "").strip()
    if not cutoff_s or not grn_s:
        return None
    try:
        cutoff = _dt.strptime(cutoff_s[:10], "%Y-%m-%d").date()
        grn = _dt.strptime(grn_s[:10], "%d.%m.%Y").date()
    except ValueError:
        return None
    if grn > cutoff:
        return "grn_date_cutoff", (f"GRN {h.get('grn_number') or ''} is dated {grn.strftime('%d.%m.%Y')}, after the "
                                   f"allowed cutoff {cutoff.strftime('%d.%m.%Y')} (temporary rule)")
    return None


def process_pdf(db: Session, path: str | Path, filename: str | None = None, *,
                vlm: VlmClient | None = None, gw: SapGateway | None | bool = True,
                actor: str | None = None, source: str = "UPLOAD",
                progress: Callable[[str], None] | None = None) -> PipelineResult:
    path = Path(path)
    filename = filename or path.name
    vlm = vlm or get_vlm()
    gateway = get_sap() if gw is True else (gw or None)
    step = progress or (lambda s: None)

    step("Checking page orientation")
    try:
        pdfio.fix_orientation(path, getattr(vlm, "page_is_upright", None))
    except Exception:
        log.exception("page orientation check failed - reading the pages as they are")
    step("Checking printed text")
    ev = evmod.collect(path)                                   # independent OCR reading (empty when tesseract is missing)
    step("Reading invoice")
    images = pdfio.main_page_images(path)
    layer = pdfio.text_layer(path)
    if not layer and ev.available:                             # sideways / image-only scan: the OCR text (upright) replaces it
        layer = ev.text
    data = vlm.extract_invoice(images, layer)
    cfg_x = get_settings_x()
    if hasattr(vlm, "extract_continuation") and cfg_x.max_invoice_pages > cfg_x.main_pages:
        extra = pdfio.page_images(path, cfg_x.main_pages, cfg_x.max_invoice_pages)
        if extra:
            step("Reading further pages")
            data = vlm.extract_continuation(extra, data, cfg_x.main_pages + 1)
    h, lines = normalize(data, filename)

    step("Reading GRN stamp")
    grn = clean_grn(vlm.read_grn(pdfio.grn_stamp_images(path)))
    if not grn_is_valid(grn):                                  # not on the stamp: handwritten in the UPPER part of page 1 (service invoices)
        try:
            top = clean_grn(vlm.read_grn(pdfio.grn_top_images(path)))
        except Exception:
            log.exception("%s: top-of-page GRN read failed", filename)
            top = ""
        if grn_is_valid(top):
            grn = top
    if not grn_is_valid(grn):                                  # the main pass often wrote the GRN into 'handwritten_references' (e.g. "5000343156 PO 7100017346")
        refs = {m for m in re.findall(r"(?<!\d)5000\d{6}(?!\d)", h.get("handwritten_references") or "")}
        if len(refs) == 1:
            grn = refs.pop()
            h.setdefault("evidence_notes", []).append(f"GRN {grn} taken from the handwritten references of the invoice - please verify")
    if grn:
        h["grn_number"] = grn
        h["field_sources"]["grn_number"] = "VISION"

    # The file name is the GRN (e.g. "5000402140.pdf") - that is what the person who scanned it typed, so it is
    # more reliable than reading handwriting. A different VLM reading is kept only as a note, never used.
    stem = re.sub(r"[^\d]", "", Path(filename).stem)
    if grn_is_valid(stem):
        if h.get("grn_number") != stem:
            if grn_is_valid(h.get("grn_number", "")):
                log.info("%s: filename GRN %s overrides VLM GRN %s", filename, stem, h["grn_number"])
            else:
                log.info("%s: GRN from filename (%s) used (VLM read '%s')", filename, stem, h.get("grn_number"))
            h["grn_number"] = stem
            h["field_sources"]["grn_number"] = "FILENAME"
    # a number starting 50 is a goods-receipt number, never a PO (KTFL POs are 51 / 61 / 81 / 83 ...): the model
    # sometimes reads the handwritten GRN as the PO -> drop it, the PO is then looked up in SQL from GRN / invoice no.
    if h.get("po_number") and (h["po_number"].startswith("50") or h["po_number"] == h.get("grn_number")):
        log.info("%s: '%s' looks like a GRN, not a PO - ignored", filename, h["po_number"])
        h["po_number"] = ""
    h["po_numbers_printed"] = [p for p in h.get("po_numbers_printed", []) if not p.startswith("50")]

    # CIN (Company Identification Number) is NOT a PO. SLR Metaliks prints CIN on the invoice
    # in the same area as Order No. and the model picks it up as the PO.
    # CIN format: U or L, then 5 digits, 2 letters, 4 digits, 3 letters, 6 digits (21 chars total).
    _CIN_RE = re.compile(r"^[UL]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}$", re.IGNORECASE)
    if h.get("po_number") and _CIN_RE.match(h["po_number"]):
        log.info("%s: '%s' looks like a CIN number, not a PO - dropping", filename, h["po_number"])
        h["po_number"] = ""

    from ..config import get_settings as _gs
    from .prompts import VENDOR_HINTS
    for note in evmod.apply(h, ev, _gs().gstin_prefixes, tuple(VENDOR_HINTS)):
        log.info("%s: OCR evidence - %s", filename, note)
        h.setdefault("evidence_notes", []).append(note)

    _regstin_by_model(vlm, path, h, _gs().gstin_prefixes, filename)
    _veto_service_po_by_model(vlm, images, h, ev, filename)

    # No material PO yet -> many vendors (SLR ...) print none and the PO is handwritten: look for it once, focused.
    if not is_processable_po(h.get("po_number") or "") and hasattr(vlm, "read_handwritten_po"):
        step("Looking for a handwritten PO")
        hw_po = ""
        try:
            hw_po = vlm.read_handwritten_po(images)
        except Exception:
            log.exception("%s: handwritten PO look-up failed", filename)
        if hw_po and _looks_like_grn_digits(hw_po, h):
            log.info("%s: handwritten PO %s shares its digits with the handwritten GRN - not a PO, ignored", filename, hw_po)
            h.setdefault("evidence_notes", []).append(f"handwritten number {hw_po} is the GRN written by hand, not a PO - ignored")
            hw_po = ""
        if hw_po and hw_po not in ev.phones:
            log.info("%s: handwritten PO %s", filename, hw_po)
            h["po_number"] = hw_po
            h["po_hand"] = list(dict.fromkeys(list(h.get("po_hand") or []) + [hw_po]))
            if hw_po not in str(h.get("handwritten_references") or ""):
                h["handwritten_references"] = (str(h.get("handwritten_references") or "") + " PO " + hw_po).strip()
            h["field_sources"]["po_number"] = "VISION_HANDWRITTEN"
            h["po_numbers_printed"] = [p for p in h.get("po_numbers_printed", []) if is_processable_po(p)]

    exc = _exception_reason(h, lines, ev)
    if exc:
        log.info("%s: exception (%s) - %s", filename, exc[0], exc[1])
        audit(db, "EXCEPTION_" + exc[0].upper(), None, {"file": filename, "reason": exc[1]}, actor or "EXTRACTOR")
        return PipelineResult("EXCEPTION", None, None, [exc[1]], reason=exc[0], message=exc[1])

    exc = currency_exception(h)                                # INR only - before any SAP work
    if exc:
        log.info("%s: exception (%s) - %s", filename, exc[0], exc[1])
        audit(db, "EXCEPTION_" + exc[0].upper(), None, {"file": filename, "reason": exc[1]}, actor or "EXTRACTOR")
        return PipelineResult("EXCEPTION", None, None, [exc[1]], reason=exc[0], message=exc[1])

    _second_read_totals(vlm, path, h, filename, lines)

    step("Checking SAP")
    notes = check_against_sap(db, h, lines, gateway)

    step("Checking purchase document type and EKBE")
    exc, pnotes = sap_policy_exception(gateway, h)             # EKKO.BSART mapping, EKBE LFBNR / BWART 102 rule (all invoice types)
    notes += pnotes
    if exc:
        log.info("%s: exception (%s) - %s", filename, exc[0], exc[1])
        audit(db, "EXCEPTION_" + exc[0].upper(), None, {"file": filename, "reason": exc[1]}, actor or "EXTRACTOR")
        return PipelineResult("EXCEPTION", None, None, notes, reason=exc[0], message=exc[1])

    exc = _grn_date_exception(h)
    if exc:
        log.info("%s: exception (%s) - %s", filename, exc[0], exc[1])
        audit(db, "EXCEPTION_" + exc[0].upper(), None, {"file": filename, "reason": exc[1]}, actor or "EXTRACTOR")
        return PipelineResult("EXCEPTION", None, None, notes + [exc[1]], reason=exc[0], message=exc[1])

    step("Saving")
    dup = find_duplicate(db, h)
    if dup is not None:
        audit(db, "DUPLICATE_SKIPPED", dup.id, {"file": filename, "invoice": h["invoice_number"],
                                                "reason": f"same invoice + PO as id {dup.id}"}, actor)
        return PipelineResult("DUPLICATE", dup.id, dup.queue, notes, duplicate_of=dup.id)

    inv = save_new_invoice(db, h, lines, source_path=str(path), page_count=pdfio.page_count(path))

    audit(db, f"EXTRACTED_{h['queue']}", inv.id,
          {"file": filename, "source": source, "model": get_vlm_name(), "queue": h["queue"],
           "issues": [i["message"] for i in h["issues"] if i["severity"] in ("BLOCK", "RECON")],
           "sap_notes": notes, "field_sources": h["field_sources"]}, actor or "EXTRACTOR", commit=False)
    db.commit()
    return PipelineResult("CREATED", inv.id, h["queue"], notes)


def get_settings_x():
    from ..config import get_settings
    return get_settings()


def get_vlm_name() -> str:
    from ..config import get_settings
    return get_settings().model_vlm


def _sync_job_queue(db: Session, inv: Invoice) -> None:
    """Auto Extraction page: the job row shows the invoice's CURRENT queue (Reconciliation -> Matched after a fix)."""
    from sqlalchemy import update
    from ..models import Job
    db.execute(update(Job).where(Job.invoice_id == inv.id).values(queue=inv.queue))


def recheck_invoice(db: Session, inv: Invoice, *, actor: str | None = None,
                    manual_fields: set[str] | None = None, gw: SapGateway | None | bool = True,
                    action: str = "RECHECKED") -> dict:
    """Re-run SAP + GST + classification on the stored invoice (after an edit, or when SAP was down)."""
    gateway = get_sap() if gw is True else (gw or None)
    h, lines = header_from_invoice(inv)
    for f in manual_fields or ():
        h["field_sources"][f] = "MANUAL"
    allow_switch = not ({"grn_number", "po_number"} & (manual_fields or set()))
    before = inv.queue
    notes = check_against_sap(db, h, lines, gateway, allow_grn_switch=allow_switch)
    apply_state(inv, h)
    sync_lines(inv, lines)
    audit(db, action, inv.id, {"queue_before": before, "queue_after": h["queue"],
                               "edited": sorted(manual_fields or []),
                               "issues": [i["message"] for i in h["issues"] if i["severity"] in ("BLOCK", "RECON")],
                               "sap_notes": notes}, actor, commit=False)
    _sync_job_queue(db, inv)
    db.commit()
    return h
