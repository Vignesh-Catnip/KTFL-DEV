"""ONE final status per invoice / PDF, and the order in which problems win.

Error-handling priority (highest first - the first rule that applies is THE status):

  1. SAP result      POSTED / PARKED (only with a confirmed SAP document number)
                     SAP_ERROR   robot FAILED or REVIEW   -> exception/sap_error
                     SAP_UNKNOWN robot UNKNOWN, or POSTED without a document number
                                 (never shown as success, a person checks MIR4/MIR6) -> exception/sap_error
  2. EXCEPTION       PO series (not 51/61) -> exception/po_series_mismatch ; GRN date after cutoff -> exception/grn_date_exception
  3. OCR_ERROR       extraction failed / duplicate / mandatory data missing (BLOCKED) -> exception/ocr_error
  4. In progress     SAP_IN_PROGRESS, EXTRACTING, QUEUED
  5. Waiting         REVIEW (reconcile - person must fix), READY (matched, waiting for the robot)

A SAP result always outranks an extraction result (the invoice was extracted fine, SAP is what failed now), and an
error always outranks a waiting / in-progress state. Failed or doubtful invoices can therefore never look successful.
"""
from __future__ import annotations

from pathlib import Path

LABELS = {
    "POSTED": "Posted in SAP", "PARKED": "Parked in SAP", "SAP_ERROR": "SAP error",
    "SAP_UNKNOWN": "SAP result unknown - check in SAP", "EXCEPTION": "Exception", "OCR_ERROR": "OCR / extraction error",
    "SAP_IN_PROGRESS": "Posting in SAP", "EXTRACTING": "Extracting", "QUEUED": "Queued",
    "REVIEW": "Needs review", "READY": "Ready for the robot",
}

# where the PDF must be for each final status (None = processing/input, i.e. not finished)
FOLDER_OF = {"POSTED": "output", "PARKED": "output", "SAP_ERROR": "exception/sap_error",
             "SAP_UNKNOWN": "exception/sap_error", "OCR_ERROR": "exception/ocr_error"}


def final_status(job, inv) -> dict:
    """job: models.Job | None, inv: models.Invoice | None  ->  {code, label, reason}"""
    def out(code, reason=""):
        return {"code": code, "label": LABELS.get(code, code), "reason": reason or ""}

    miro = (getattr(inv, "miro_status", None) or "") if inv is not None else ""
    if miro in ("POSTED", "PARKED"):
        if (inv.miro_doc_number or "").strip():
            return out(miro, f"SAP document {inv.miro_doc_number}")
        return out("SAP_UNKNOWN", f"{miro} but no SAP document number was confirmed")
    if miro in ("FAILED", "REVIEW"):
        return out("SAP_ERROR", getattr(inv, "miro_message", "") or "")
    if miro == "UNKNOWN":
        return out("SAP_UNKNOWN", getattr(inv, "miro_message", "") or "")

    jstatus = (getattr(job, "status", "") or "") if job is not None else ""
    folder = Path(getattr(job, "folder_path", "") or "").parent.name if job is not None and job.folder_path else ""
    if jstatus == "EXCEPTION" or folder in ("po_series_mismatch", "grn_date_exception", "currency_exception", "doc_type_exception", "doc_type_pending", "ekbe_reversal_exception"):
        return out("EXCEPTION", getattr(job, "error", "") or folder)
    if jstatus in ("FAILED", "DUPLICATE") or (inv is not None and inv.queue == "BLOCKED"):
        return out("OCR_ERROR", (getattr(job, "error", "") or "") if job is not None else "mandatory data missing")

    if miro == "IN_PROGRESS":
        return out("SAP_IN_PROGRESS")
    if jstatus == "RUNNING":
        return out("EXTRACTING", getattr(job, "stage", "") or "")
    if jstatus == "QUEUED":
        return out("QUEUED")
    if inv is not None and inv.queue == "RECONCILE":
        return out("REVIEW")
    return out("READY")
