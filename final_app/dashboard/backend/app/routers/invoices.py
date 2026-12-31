from __future__ import annotations

import re

import logging
from datetime import datetime, timezone
import mimetypes
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import AuditLog, Invoice, InvoiceLine, Job, QUEUES, User
from ..schemas import InvoiceEdit, ResolveIn  # LineEdit kept in schemas for future typed use
from ..security import current_user, require
from ..config import get_settings
from ..services import doctype, evidence, lens, pdfio, robot
from ..services.vlm import get_vlm
from ..services.sap import get_sap, sap_enrich
from ..services.compare import build_compare
from ..services.final_status import final_status
from ..services.persist import audit, find_duplicate, header_from_invoice
from ..services.pipeline import recheck_invoice
from ..services.policy import is_subcontract_h
from ..services.textutil import is_service_po, is_subcontract_po
from ..services.gst import resolve_tax_code_input
from .common import apply_effective, invoice_row, iso

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/invoices", tags=["invoices"])

# edit field -> (Invoice column, header key)
_EDIT_COL = {"total_tax": "tax"}


def _get(db: Session, invoice_id: int) -> Invoice:
    inv = db.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "Invoice not found")
    return inv


@router.get("")
def list_invoices(queue: str | None = None, q: str | None = None, plant: str | None = None,
                  miro: str | None = None, page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
                  db: Session = Depends(get_db), _: User = Depends(current_user)):
    stmt = select(Invoice)
    if queue:
        if queue.upper() not in QUEUES:
            raise HTTPException(422, "queue must be MATCHED, RECONCILE or BLOCKED")
        stmt = stmt.where(Invoice.queue == queue.upper())
    if plant:
        stmt = stmt.where(Invoice.plant_code == plant)
    if miro:
        stmt = stmt.where(Invoice.miro_status.is_(None) if miro == "NONE" else Invoice.miro_status == miro)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Invoice.invoice_number.ilike(like), Invoice.vendor.ilike(like),
                              Invoice.po_number.ilike(like), Invoice.grn_number.ilike(like)))
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(stmt.order_by(Invoice.id.desc()).offset((page - 1) * size).limit(size)).all()
    items = [invoice_row(i) for i in rows]
    apply_effective(db, list(rows), items)
    return {"total": total, "page": page, "size": size, "items": items}


@router.get("/{invoice_id}")
def detail(invoice_id: int, db: Session = Depends(get_db), _: User = Depends(current_user)):
    inv = _get(db, invoice_id)
    row = invoice_row(inv)
    row.update({
        "gstin": inv.gstin, "currency": inv.currency, "cgst": inv.cgst, "sgst": inv.sgst, "igst": inv.igst,
        "tax": inv.tax, "po_date": inv.po_date, "grn_date": inv.grn_date, "grn_amount": inv.grn_amount,
        "sap_tax_code": inv.sap_tax_code, "hsn_match": inv.hsn_match, "sap_checked": inv.sap_checked,
        "grn_in_sap": inv.grn_in_sap, "po_list": inv.po_list, "red_flag_reason": inv.red_flag_reason,
        "issues": inv.issues or [], "field_sources": inv.field_sources or {},
        "page_count": inv.page_count, "resolution_note": inv.resolution_note, "resolved_by": inv.resolved_by,
        "resolved_at": iso(inv.resolved_at), "confidence": inv.confidence,
        "handwritten_references": inv.handwritten_references, "company_code": inv.company_code,
        "miro_selected_rows": inv.miro_selected_rows,
        "doc_type_options": doctype.options_for(db, inv.plant_code, get_settings().sap_client or None),
        "compare": build_compare(inv),
        "final_status": final_status(db.scalar(select(Job).where(Job.invoice_id == inv.id).order_by(Job.id.desc()).limit(1)), inv),
        "history": [{"action": a.action, "actor": a.actor, "at": iso(a.created_at), "detail": a.detail}
                    for a in db.scalars(select(AuditLog).where(AuditLog.invoice_id == inv.id)
                                        .order_by(AuditLog.id.desc()).limit(50))],
    })
    apply_effective(db, [inv], [row])
    return row


@router.patch("/{invoice_id}")
def edit(invoice_id: int, body: dict, db: Session = Depends(get_db),
         user: User = Depends(require("approver"))):
    inv = _get(db, invoice_id)
    if inv.miro_status in ("POSTED", "PARKED"):
        raise HTTPException(409, f"Invoice already {inv.miro_status} in SAP - it cannot be edited")

    # Separate line edits (key = "line_NNN") from header edits
    line_changes: dict[int, dict] = {}
    header_raw: dict = {}
    for k, v in body.items():
        if k.startswith("line_"):
            try:
                lid = int(k[5:])
                if isinstance(v, dict):
                    line_changes[lid] = v
            except ValueError:
                pass
        else:
            header_raw[k] = v

    # Apply line edits
    line_before: dict = {}
    for lid, vals in line_changes.items():
        line = db.get(InvoiceLine, lid)
        if line is None or line.invoice_id != inv.id:
            raise HTTPException(404, f"Line {lid} not found on this invoice")
        line_before[lid] = {"item": line.item, "quantity": line.quantity, "amount": line.amount, "hsn_sac": line.hsn_sac}
        if "item" in vals:
            line.item = str(vals["item"]).strip()[:255]
        if "quantity" in vals:
            try:
                line.quantity = float(str(vals["quantity"]).replace(",", ""))
            except ValueError:
                pass
        if "amount" in vals:
            try:
                line.amount = float(str(vals["amount"]).replace(",", ""))
            except ValueError:
                pass
        if "hsn_sac" in vals:
            line.hsn_sac = str(vals["hsn_sac"]).strip()[:50] or None
        if "rate" in vals:
            try:
                line.rate = float(str(vals["rate"]).replace(",", ""))
            except ValueError:
                pass

    # Apply header edits via schema validation
    changes: dict = {}
    before: dict = {}
    if header_raw:
        parsed = InvoiceEdit.model_validate(header_raw)
        changes = parsed.model_dump(exclude_unset=True)
        for k, v in changes.items():
            col = _EDIT_COL.get(k, k)
            before[k] = getattr(inv, col)
            if isinstance(v, str):
                v = v.strip()
            if k == "gst_tax_code" and v:                 # a code ('I3') or a rate ('9', '9%', '18%') -> the master's tax code
                nature = inv.gst_nature or ("IGST" if (inv.igst or 0) > 0 and not (inv.cgst or inv.sgst) else "CGST_SGST")
                hit = resolve_tax_code_input(db, v, nature)
                if hit is None:
                    db.rollback()
                    raise HTTPException(422, f"'{v}' is not a GST tax code or a GST rate found in the GST master")
                v, inv.gst_tax_code_desc, pct = hit
                if pct is not None:
                    inv.gst_percent = pct
                changes[k] = v
            setattr(inv, col, v)
            if k == "hsn_sac" and v and not any("hsn_sac" in lv for lv in line_changes.values()):
                for ln in inv.lines:                         # one HSN edit on the header = the same HSN on every line (easy bulk edit)
                    ln.hsn_sac = re.sub(r"[^\d]", "", str(v)) or ln.hsn_sac
            if k == "doc_type":
                inv.doc_type = (v or "").upper() or None

    if not changes and not line_changes:
        raise HTTPException(422, "Nothing to change")

    if changes and find_duplicate(db, header_from_invoice(inv)[0] | {"invoice_number": inv.invoice_number,
                                                          "po_number": inv.po_number}, exclude_id=inv.id):
        db.rollback()
        raise HTTPException(409, "Another invoice with the same invoice number and PO already exists")

    inv.pushed_by = inv.pushed_at = None          # an edited invoice must be pushed again
    recheck_invoice(db, inv, actor=user.username, manual_fields=set(changes), action="EDITED")
    if line_before:
        audit(db, "LINES_EDITED", inv.id, {"before": line_before, "lines": {str(k): v for k, v in line_changes.items()}}, user.username)
    if changes:
        audit(db, "FIELDS_EDITED", inv.id, {"before": before, "after": changes}, user.username)
    return {"queue": inv.queue, "status": inv.status, "gst_tax_code": inv.gst_tax_code, "gst_tax_code_desc": inv.gst_tax_code_desc}


@router.post("/{invoice_id}/recheck")
def recheck(invoice_id: int, db: Session = Depends(get_db), user: User = Depends(require("approver"))):
    inv = _get(db, invoice_id)
    recheck_invoice(db, inv, actor=user.username)
    return {"queue": inv.queue, "status": inv.status}


@router.post("/{invoice_id}/resolve")
def resolve(invoice_id: int, body: ResolveIn, db: Session = Depends(get_db),
            user: User = Depends(require("approver"))):
    inv = _get(db, invoice_id)
    if inv.queue == "BLOCKED":
        raise HTTPException(409, "A blocked invoice has missing data - correct the data first")
    inv.resolution, inv.resolution_note = body.resolution, body.note
    inv.resolved_by, inv.resolved_at = user.username, datetime.now(timezone.utc)
    inv.approved_variance = body.approve_variance
    recheck_invoice(db, inv, actor=user.username, action="RESOLVED")
    audit(db, "RESOLUTION_SAVED", inv.id, {"resolution": body.resolution, "note": body.note,
                                           "approve_variance": body.approve_variance}, user.username)
    return {"queue": inv.queue, "status": inv.status}


@router.post("/{invoice_id}/push")
def push(invoice_id: int, db: Session = Depends(get_db), user: User = Depends(require("approver"))):
    """Hand the invoice to the MIRO robot (it picks status=MATCHED rows that have no miro_status)."""
    inv = _get(db, invoice_id)
    if inv.queue != "MATCHED" or inv.status != "MATCHED":
        raise HTTPException(409, "Only a fully matched invoice can be pushed to SAP MIRO")
    # Block service POs (81/82/83) from SAP posting — must be processed manually
    if is_service_po(inv.po_number or ""):
        raise HTTPException(409,
            f"Service PO {inv.po_number} (prefix {(inv.po_number or '')[:2]}) cannot be posted through ClearMatch. "
            f"Only material (51/61) and subcontract (83) invoices are allowed. Process this invoice manually in SAP.")
    if inv.miro_status in ("POSTED", "PARKED"):
        raise HTTPException(409, f"Invoice is already {inv.miro_status} in SAP — duplicate posting prevented. "
                               f"SAP Journal Entry: {getattr(inv, 'miro_journal_number', None) or inv.miro_doc_number or 'see SAP logs'}")
    if inv.miro_status in ("IN_PROGRESS", "UNKNOWN"):
        raise HTTPException(409, f"Invoice is already {inv.miro_status} in SAP")
    inv.miro_status, inv.miro_message = None, None
    inv.pushed_by, inv.pushed_at = user.username, datetime.now(timezone.utc)
    audit(db, "PUSHED_TO_MIRO", inv.id, {}, user.username)
    r = robot.trigger(user.username, "MANUAL")
    if r["started"]:
        msg = f"Robot started (run {r['run_id']}) - watch progress under Auto Flow SAP Logs"
    elif r["queued"]:
        msg = "Robot is busy with another invoice - this one follows right after"
    else:
        msg = f"Invoice is queued for the robot. Robot not started: {r['reason']}"
    return {"ok": True, "message": msg, "robot": r}


@router.post("/{invoice_id}/sap-lookup")
def sap_lookup(invoice_id: int, body: dict, db: Session = Depends(get_db),
               user: User = Depends(require("approver"))):
    """Re-query SAP for a manually entered PO or GRN and return matched_details.

    Body: {"po_number": "...", "grn_number": "..."}  (at least one required)
    Returns the SAP data found (po_date, grn_date, grn_amount, vendor_code, plant_code,
    sap_tax_code, company_code, po_in_sap, grn_in_sap) plus any notes.
    Only EKKO, EKPO, MSEG are used (EKBE additionally, for 83-series subcontract POs only).
    """
    inv = _get(db, invoice_id)
    gw = get_sap()
    if gw is None:
        raise HTTPException(503, "SAP is not connected - cannot look up data")

    # Build a lightweight header dict for sap_enrich
    h, lines = header_from_invoice(inv)
    # Override with user-supplied values
    if "po_number" in body and body["po_number"]:
        h["po_number"] = str(body["po_number"]).strip()
        if h["po_number"] != (inv.po_number or ""):
            from ..services.policy import resolve_type
            resolve_type(gw, h)                        # a newly typed PO: its document type decides the flow
    if "grn_number" in body and body["grn_number"]:
        h["grn_number"] = str(body["grn_number"]).strip()

    if not h.get("po_number") and not h.get("grn_number"):
        raise HTTPException(422, "Provide at least one of po_number or grn_number")

    # Run SAP enrichment — allow_grn_switch=False since the user typed the GRN explicitly
    notes = sap_enrich(gw, h, lines, allow_grn_switch=not bool(body.get("grn_number")))

    # Return useful matched_details fields
    result = {
        "po_in_sap": h.get("po_in_sap", False),
        "grn_in_sap": h.get("grn_in_sap", False),
        "grn_number": h.get("grn_number", ""),
        "po_number": h.get("po_number", ""),
        "po_date": h.get("po_date", ""),
        "grn_date": h.get("grn_date", ""),
        "grn_amount": h.get("grn_amount"),
        "vendor_code": h.get("vendor_code", ""),
        "sap_vendor_code": h.get("sap_vendor_code", ""),
        "plant_code": h.get("plant_code", ""),
        "sap_tax_code": h.get("sap_tax_code", ""),
        "company_code": h.get("company_code", ""),
        "po_list": h.get("po_list", ""),
        "sap_hsn": h.get("sap_hsn", ""),
        "notes": notes,
        "field_sources": h.get("field_sources", {}),
        "subcontract": is_subcontract_h(h),
        "ekbe": h.get("ekbe_check") if is_subcontract_h(h) else None,
    }
    audit(db, "SAP_MANUAL_LOOKUP", inv.id,
          {"po": body.get("po_number"), "grn": body.get("grn_number"), "found": result["po_in_sap"] or result["grn_in_sap"]},
          user.username)
    return result


@router.get("/{invoice_id}/page/{page}.png")
def page_image(invoice_id: int, page: int, zoom: float = 1.6, db: Session = Depends(get_db),
               _: User = Depends(current_user)):
    inv = _get(db, invoice_id)
    path = pdfio.locate_pdf(inv.filename, inv.source_path)
    if path is None:
        raise HTTPException(404, "Original PDF not found on the server")
    if page < 1 or page > pdfio.page_count(path):
        raise HTTPException(404, "No such page")
    return Response(pdfio.render_page_png(path, page, min(max(zoom, 0.5), 3.0)), media_type="image/png",
                    headers={"Cache-Control": "private, max-age=3600"})


def _pdf_or_404(inv: Invoice, page: int) -> Path:
    path = pdfio.locate_pdf(inv.filename, inv.source_path)
    if path is None:
        raise HTTPException(404, "Original PDF not found on the server")
    if page < 1 or page > pdfio.page_count(path):
        raise HTTPException(404, "No such page")
    return path


@router.get("/{invoice_id}/page/{page}/numbers")
def page_numbers(invoice_id: int, page: int, ai: bool = False, db: Session = Depends(get_db),
                 _: User = Depends(current_user)):
    """Lens: 10-digit GRN / PO numbers on a page with their position (fractions), so the viewer can outline them.
    Printed numbers come from OCR (Tesseract, when installed). ai=true asks the vision model instead - it also finds
    handwriting, but takes a while and its boxes are approximate."""
    inv = _get(db, invoice_id)
    path = _pdf_or_404(inv, page)
    boxes = [] if ai else evidence.find_numbers(path, page)
    if ai:
        import base64
        client = get_vlm()
        if hasattr(client, "find_numbers"):
            png = pdfio.render_page_png(path, page, max(1.0, 1800 / max(pdfio.page_size(path, page))))
            boxes = [dict(b, value=lens._fix(b["value"])) for b in client.find_numbers(base64.b64encode(png).decode())]
            boxes = [b for b in boxes if lens.classify(b["value"]) != "OTHER"]
    for b in boxes:
        b["kind"] = lens.classify(b["value"])
    return {"available": evidence.available(), "ai": bool(ai), "boxes": boxes}


def _thumb(png: bytes, width: int = 720) -> str:
    """The captured area as a small base64 PNG, shown next to the result so the person can compare the digits."""
    if not png:
        return ""
    import base64
    import io
    from PIL import Image
    im = Image.open(io.BytesIO(png)).convert("RGB")
    if im.width > width:
        im = im.resize((width, max(1, round(im.height * width / im.width))))
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode()


@router.post("/{invoice_id}/lens")
def lens_scan(invoice_id: int, body: dict, db: Session = Depends(get_db), _: User = Depends(current_user)):
    """Lens: read the number inside a box drawn on the digital invoice.

    Body: {"page": 1, "x": .., "y": .., "w": .., "h": ..}  (fractions of the page as displayed)  or {"page": 1, "value": "5100002448"}
    (a number the viewer already detected). Returns candidates classified as PO / GRN, each checked against SAP.
    """
    inv = _get(db, invoice_id)
    page = int(body.get("page") or 1)
    path = _pdf_or_404(inv, page)
    ocr_text, ai_numbers, ai_ok, ai_raw, crop_png = "", [], None, "", b""
    target = str(body.get("target") or "").upper()
    target = target if target in ("PO", "GRN") else ""      # the field the person is filling: read ONLY the number in the box
    has_rect = all(k in body for k in ("x", "y", "w", "h"))
    if has_rect:
        try:
            crop_png = pdfio.render_crop_png(path, page, float(body["x"]), float(body["y"]), float(body["w"]), float(body["h"]))
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, f"Invalid selection: {exc}")
    elif not body.get("value"):
        raise HTTPException(422, "Invalid selection: give x, y, w, h or a value")
    if body.get("value"):
        ocr_text = str(body["value"])                      # a number the viewer already outlined
    else:
        if evidence.available():
            ocr_text = "\n".join(evidence._ocr(crop_png, psm) for psm in (7, 6))
        try:
            client = get_vlm()
            if hasattr(client, "read_region"):
                import base64
                b64 = base64.b64encode(crop_png).decode()
                ans = client.read_region(b64, expected_digits=10) if target else client.read_region(b64)
                ai_numbers, ai_ok, ai_raw = ans.get("numbers", []), bool(ans) and not ans.get("error"), ans.get("raw", "")
        except Exception as exc:
            log.exception("lens AI read failed")
            ai_ok, ai_raw = False, f"error: {exc}"[:300]
    cands = lens.build_candidates(ocr_text, ai_numbers)[:6]
    try:
        gw = get_sap()
        h, lines = header_from_invoice(inv)
    except Exception as exc:                               # SAP / header problems must not turn the scan into a 500
        log.warning("lens: SAP context unavailable: %s", exc)
        gw = h = lines = None
    for c in cands:
        if is_subcontract_po(c["value"]) and (target or c["kind"]) in ("PO", "SERVICE_PO"):
            # 83-series PO: no SQL search while scanning - it runs when the user presses Confirm PO
            c["sap"] = {"checked": False, "deferred": True, "note": "Press Confirm PO to check SAP (EKBE)"}
            continue
        try:
            c["sap"] = lens.sap_check(gw, h, lines, c["value"], target or c["kind"], sap_enrich) if gw is not None else {"checked": False, "note": "SAP not available"}
        except Exception as exc:
            log.warning("lens: SAP check failed for %s: %s", c["value"], exc)
            c["sap"] = {"checked": False, "note": f"SAP check failed: {exc}"[:120]}
    return {"target": target, "candidates": cands, "ocr": evidence.available(), "ai": ai_ok, "ai_raw": ai_raw, "crop": _thumb(crop_png)}


@router.get("/{invoice_id}/file")
def original(invoice_id: int, db: Session = Depends(get_db), _: User = Depends(current_user)):
    inv = _get(db, invoice_id)
    path = pdfio.locate_pdf(inv.filename, inv.source_path)
    if path is None:
        raise HTTPException(404, "Original PDF not found on the server")
    return FileResponse(Path(path), media_type=mimetypes.guess_type(str(path))[0] or "application/pdf", filename=inv.filename)
